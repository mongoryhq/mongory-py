/**
 * @file py_mongory_value.c
 * @brief PyObject* <-> mongory_value* conversion, lazy dict/sequence wrappers, and key caches.
 */
#include "mongory_ext_internal.h"

static char *py_mongory_value_to_cstr(mongory_value *value, mongory_memory_pool *pool) {
  if (!pool) return NULL;
  if (!value || !value->origin) {
    char *null_str = (char *)MG_ALLOC(pool, 5);
    if (null_str) memcpy(null_str, "null", 5);
    return null_str;
  }
  PyObject *repr_obj = PyObject_Repr((PyObject *)value->origin);
  const char *cstr = repr_obj ? PyUnicode_AsUTF8(repr_obj) : NULL;
  if (!cstr) {
    PyErr_Clear();
    cstr = "<object>";
  }
  size_t len = strlen(cstr);
  char *out = (char *)MG_ALLOC(pool, len + 1);
  if (out) {
    memcpy(out, cstr, len + 1);
  }
  Py_XDECREF(repr_obj);
  return out;
}

static mongory_value *py_wrap_unsupported(mongory_memory_pool *pool, PyObject *obj) {
  mongory_value *mg_val = mongory_value_wrap_u(pool, (void *)obj);
  if (mg_val) {
    mg_val->origin = (void *)obj;
    mg_val->to_str = py_mongory_value_to_cstr;
  }
  return mg_val;
}

static inline Py_ssize_t py_seq_len(PyObject *seq, bool is_tuple) {
  return is_tuple ? PyTuple_GET_SIZE(seq) : PyList_GET_SIZE(seq);
}

static inline PyObject *py_seq_item(PyObject *seq, Py_ssize_t index, bool is_tuple) {
  return is_tuple ? PyTuple_GET_ITEM(seq, index) : PyList_GET_ITEM(seq, index);
}

static PyObject *py_mongory_cache_fetch_key(py_mongory_matcher_t *owner, const char *key) {
  if (!owner || !owner->key_cache) {
    return PyUnicode_FromString(key);
  }
  mongory_value *v = owner->key_cache->get(owner->key_cache, (char *)key);
  if (v && v->origin) {
    PyObject *cached = (PyObject *)v->origin;
    Py_INCREF(cached);
    return cached;
  }
  PyObject *py_str = PyUnicode_FromString(key);
  if (!py_str) {
    return NULL;
  }
  mongory_value *store = mongory_value_wrap_u(&owner->pool->base, NULL);
  if (store && py_track_borrowed_ref(owner->keep_alive_list, py_str)) {
    store->origin = (void *)py_str;
    owner->key_cache->set(owner->key_cache, (char *)key, store);
  }
  return py_str;
}

static mongory_value *py_to_mongory_value_primitive(mongory_memory_pool *pool, PyObject *obj) {
  if (!obj || obj == Py_None) {
    return mongory_value_wrap_n(pool, NULL);
  }
  /* IMPORTANT: PyBool_Check MUST precede PyLong_Check because bool subclasses int in Python */
  if (PyBool_Check(obj)) {
    return mongory_value_wrap_b(pool, obj == Py_True);
  }
  if (PyLong_Check(obj)) {
    int overflow = 0;
    long long val = PyLong_AsLongLongAndOverflow(obj, &overflow);
    if (!PyErr_Occurred() && overflow == 0) {
      return mongory_value_wrap_i(pool, (int64_t)val);
    }
    PyErr_Clear();
    /* Beyond int64: use a double only when it is exact, otherwise distinct ints would compare equal. */
    double d = PyLong_AsDouble(obj);
    if (!PyErr_Occurred()) {
      PyObject *as_float = PyFloat_FromDouble(d);
      int exact = as_float ? PyObject_RichCompareBool(obj, as_float, Py_EQ) : -1;
      Py_XDECREF(as_float);
      if (exact == 1) {
        return mongory_value_wrap_d(pool, d);
      }
    }
    PyErr_Clear();
    return py_wrap_unsupported(pool, obj);
  }
  if (PyFloat_Check(obj)) {
    return mongory_value_wrap_d(pool, PyFloat_AsDouble(obj));
  }
  if (PyUnicode_Check(obj)) {
    Py_ssize_t size = 0;
    const char *cstr = PyUnicode_AsUTF8AndSize(obj, &size);
    /* Core strings are NUL-terminated; embedded NULs would silently truncate comparisons. */
    if (!cstr || strlen(cstr) != (size_t)size) {
      PyErr_Clear();
      return py_wrap_unsupported(pool, obj);
    }
    return mongory_value_wrap_s(pool, (char *)cstr);
  }
  if (py_re_pattern_type && PyObject_IsInstance(obj, py_re_pattern_type) == 1) {
    return mongory_value_wrap_regex(pool, (void *)obj);
  }
  return NULL;
}

static PyObject *py_convert_data_via(py_mongory_matcher_t *owner, PyObject *track_list, PyObject *obj,
                                     const char *method_name) {
  if (!owner || !owner->context || owner->context == Py_None || py_callback_aborted()) {
    return NULL;
  }
  PyObject *conv = PyObject_CallMethod(owner->context, method_name, "(O)", obj);
  if (!conv) {
    py_capture_callback_error();
    return NULL;
  }
  if (conv == obj) {
    Py_DECREF(conv);
    return NULL;
  }
  if (!track_list || PyList_Append(track_list, conv) < 0) {
    Py_DECREF(conv);
    py_capture_callback_error();
    return NULL;
  }
  Py_DECREF(conv); /* Borrowed from `track_list` for the remainder of the pool lifetime */
  return conv;
}

static PyObject *py_convert_data_obj(py_mongory_matcher_t *owner, PyObject *track_list, PyObject *obj) {
  return py_convert_data_via(owner, track_list, obj, "convert_data");
}

static int py_object_has_field_resolver(py_mongory_matcher_t *owner, PyObject *obj) {
  if (!owner || !owner->has_field_resolvers || !owner->context || owner->context == Py_None || py_callback_aborted()) {
    return 0;
  }
  PyObject *res = PyObject_CallMethod(owner->context, "has_field_resolver", "(O)", obj);
  if (!res) {
    py_capture_callback_error();
    return -1;
  }
  int truth = PyObject_IsTrue(res);
  Py_DECREF(res);
  if (truth < 0) {
    py_capture_callback_error();
    return -1;
  }
  return truth;
}

static bool py_can_fast_path_before_converter(py_mongory_matcher_t *owner, PyObject *obj) {
  if (!owner || !owner->has_converters) {
    return true;
  }
  uint16_t mask = owner->conv_exact_mask;
  if (obj == Py_None) return (mask & PY_CONV_NONE) == 0;
  if (PyBool_Check(obj)) return (mask & PY_CONV_BOOL) == 0;
  if (PyLong_CheckExact(obj)) return (mask & PY_CONV_INT) == 0;
  if (PyFloat_CheckExact(obj)) return (mask & PY_CONV_FLOAT) == 0;
  if (PyUnicode_CheckExact(obj)) return (mask & PY_CONV_STR) == 0;
  if (PyDict_CheckExact(obj)) return (mask & PY_CONV_DICT) == 0;
  if (PyList_CheckExact(obj)) return (mask & PY_CONV_LIST) == 0;
  if (PyTuple_CheckExact(obj)) return (mask & PY_CONV_TUPLE) == 0;
  if (py_re_pattern_type && (PyObject *)Py_TYPE(obj) == py_re_pattern_type) {
    return (mask & PY_CONV_REGEX) == 0;
  }
  return false;
}

static mongory_value *py_to_mongory_value_shallow_rec(mongory_memory_pool *pool, PyObject *obj, bool converted) {
  py_mongory_memory_pool_t *py_pool = (py_mongory_memory_pool_t *)pool;
  py_mongory_matcher_t *owner = py_pool ? py_pool->owner : NULL;
  PyObject *scratch_refs = py_pool ? py_pool->scratch_refs : NULL;

  if (!converted && obj && !py_can_fast_path_before_converter(owner, obj)) {
    PyObject *conv = py_convert_data_via(owner, scratch_refs, obj, "convert_explicit");
    if (conv) {
      mongory_value *res = py_to_mongory_value_shallow_rec(pool, conv, true);
      if (res) res->origin = (void *)obj;
      return res;
    }
    if (py_callback_aborted()) {
      return py_wrap_unsupported(pool, obj);
    }
  }

  mongory_value *mg_val = py_to_mongory_value_primitive(pool, obj);
  if (mg_val) {
    mg_val->origin = (void *)obj;
    return mg_val;
  }

  bool is_tuple = PyTuple_Check(obj);
  if (is_tuple || PyList_Check(obj)) {
    return py_mongory_array_wrap(pool, obj, is_tuple);
  }
  if (PyDict_Check(obj)) {
    return py_mongory_table_wrap(pool, obj, obj);
  }

  if (owner && owner->has_field_resolvers && obj) {
    int has_resolver = py_object_has_field_resolver(owner, obj);
    if (has_resolver < 0) {
      return py_wrap_unsupported(pool, obj);
    }
    if (has_resolver == 1) {
      return py_mongory_table_wrap(pool, NULL, obj);
    }
  }

  if (!converted) {
    PyObject *conv = py_convert_data_via(owner, scratch_refs, obj, "convert_builtin");
    if (conv) {
      if (PyDict_Check(conv) && owner && owner->fields_dict) {
        return py_mongory_table_wrap(pool, conv, obj);
      }
      mongory_value *res = py_to_mongory_value_shallow_rec(pool, conv, true);
      if (res) res->origin = (void *)obj;
      return res;
    }
    if (py_callback_aborted()) {
      return py_wrap_unsupported(pool, obj);
    }
  }

  if (owner && owner->fields_dict && obj) {
    return py_mongory_table_wrap(pool, NULL, obj);
  }

  mg_val = py_wrap_unsupported(pool, obj);
  return mg_val;
}

mongory_value *py_to_mongory_value_shallow(mongory_memory_pool *pool, PyObject *obj) {
  return py_to_mongory_value_shallow_rec(pool, obj, false);
}

static mongory_value *py_to_mongory_value_deep_rec(mongory_memory_pool *pool, PyObject *obj, bool converted) {
  py_mongory_memory_pool_t *py_pool = (py_mongory_memory_pool_t *)pool;
  py_mongory_matcher_t *owner = py_pool ? py_pool->owner : NULL;
  PyObject *owner_refs = owner ? owner->keep_alive_list : (py_pool ? py_pool->scratch_refs : NULL);

  mongory_value *mg_val = py_to_mongory_value_primitive(pool, obj);
  if (mg_val) {
    mg_val->origin = (void *)obj;
    if (!py_track_borrowed_ref(owner_refs, obj)) {
      py_capture_callback_error();
      return NULL;
    }
    return mg_val;
  }

  bool is_tuple = PyTuple_Check(obj);
  if (is_tuple || PyList_Check(obj)) {
    if (Py_EnterRecursiveCall(" while converting condition list")) {
      py_capture_callback_error();
      return NULL;
    }
    mongory_array *arr = mongory_array_new(pool);
    if (!arr) {
      Py_LeaveRecursiveCall();
      return NULL;
    }
    Py_ssize_t len = py_seq_len(obj, is_tuple);
    for (Py_ssize_t i = 0; i < len; i++) {
      mongory_value *elem = py_to_mongory_value_deep(pool, py_seq_item(obj, i, is_tuple));
      if (!elem || !arr->push(arr, elem)) {
        Py_LeaveRecursiveCall();
        return NULL;
      }
    }
    Py_LeaveRecursiveCall();
    mg_val = mongory_value_wrap_a(pool, arr);
    if (!mg_val || !py_track_borrowed_ref(owner_refs, obj)) {
      if (mg_val) py_capture_callback_error();
      return NULL;
    }
    mg_val->origin = (void *)obj;
    return mg_val;
  }

  if (PyDict_Check(obj)) {
    if (Py_EnterRecursiveCall(" while converting condition dict")) {
      py_capture_callback_error();
      return NULL;
    }
    mongory_table *table = mongory_table_new(pool);
    if (!table) {
      Py_LeaveRecursiveCall();
      return NULL;
    }
    PyObject *key = NULL;
    PyObject *val = NULL;
    Py_ssize_t pos = 0;
    while (PyDict_Next(obj, &pos, &key, &val)) {
      PyObject *key_str_obj = key;
      if (!PyUnicode_Check(key)) {
        key_str_obj = PyObject_Str(key);
        if (!key_str_obj || !py_track_borrowed_ref(owner_refs, key_str_obj)) {
          Py_XDECREF(key_str_obj);
          py_capture_callback_error();
          Py_LeaveRecursiveCall();
          return NULL;
        }
        Py_DECREF(key_str_obj);
      } else if (!py_track_borrowed_ref(owner_refs, key_str_obj)) {
        py_capture_callback_error();
        Py_LeaveRecursiveCall();
        return NULL;
      }
      const char *key_cstr = PyUnicode_AsUTF8(key_str_obj);
      if (!key_cstr) {
        py_capture_callback_error_as(py_invalid_condition_error, "Condition key must be valid UTF-8");
        Py_LeaveRecursiveCall();
        return NULL;
      }
      if (owner && owner->key_cache) {
        mongory_value *store = mongory_value_wrap_u(pool, NULL);
        if (store) {
          store->origin = (void *)key_str_obj;
          owner->key_cache->set(owner->key_cache, (char *)key_cstr, store);
        }
      }
      mongory_value *cval = py_to_mongory_value_deep(pool, val);
      if (!cval || !table->set(table, (char *)key_cstr, cval)) {
        Py_LeaveRecursiveCall();
        return NULL;
      }
    }
    Py_LeaveRecursiveCall();
    mg_val = mongory_value_wrap_t(pool, table);
    if (!mg_val || !py_track_borrowed_ref(owner_refs, obj)) {
      if (mg_val) py_capture_callback_error();
      return NULL;
    }
    mg_val->origin = (void *)obj;
    return mg_val;
  }

  if (!converted) {
    PyObject *conv = py_convert_data_obj(owner, owner_refs, obj);
    if (conv) {
      if (Py_EnterRecursiveCall(" while converting custom condition value")) {
        py_capture_callback_error();
        return NULL;
      }
      mongory_value *res = py_to_mongory_value_deep_rec(pool, conv, true);
      Py_LeaveRecursiveCall();
      if (!res || !py_track_borrowed_ref(owner_refs, obj)) {
        if (res) py_capture_callback_error();
        return NULL;
      }
      res->origin = (void *)obj;
      return res;
    }
  }

  mg_val = py_wrap_unsupported(pool, obj);
  if (!mg_val || !py_track_borrowed_ref(owner_refs, obj)) {
    if (mg_val) py_capture_callback_error();
    return NULL;
  }
  return mg_val;
}

mongory_value *py_to_mongory_value_deep(mongory_memory_pool *pool, PyObject *obj) {
  return py_to_mongory_value_deep_rec(pool, obj, false);
}

static mongory_value *py_mongory_table_get(mongory_table *self, const char *key) {
  py_mongory_table_t *table = (py_mongory_table_t *)self;
  py_mongory_matcher_t *owner = table->owner;
  PyObject *py_key = py_mongory_cache_fetch_key(owner, key);
  if (!py_key) {
    PyErr_Clear();
    return NULL;
  }

  if (owner && owner->fields_dict && table->raw_obj && !py_callback_aborted()) {
    PyObject *getter = PyDict_GetItemWithError(owner->fields_dict, py_key);
    if (getter) {
      PyObject *val = PyObject_CallOneArg(getter, table->raw_obj);
      Py_DECREF(py_key);
      if (!val) {
        py_capture_callback_error();
        return NULL;
      }
      if (val == owner->missing_sentinel) {
        Py_DECREF(val);
        return NULL;
      }
      py_mongory_memory_pool_t *py_pool = (py_mongory_memory_pool_t *)table->base.pool;
      if (!py_pool || !py_pool->scratch_refs || PyList_Append(py_pool->scratch_refs, val) < 0) {
        Py_DECREF(val);
        py_capture_callback_error();
        return NULL;
      }
      Py_DECREF(val); /* Borrowed from scratch_refs for the remainder of this call */
      return py_to_mongory_value_shallow(table->base.pool, val);
    }
    if (PyErr_Occurred()) {
      py_capture_callback_error();
      Py_DECREF(py_key);
      return NULL;
    }
  }

  if (owner && owner->has_field_resolvers && table->raw_obj && !py_callback_aborted()) {
    PyObject *val = PyObject_CallMethod(owner->context, "resolve_field", "(OO)", table->raw_obj, py_key);
    if (!val) {
      py_capture_callback_error();
      Py_DECREF(py_key);
      return NULL;
    }
    if (val != owner->missing_sentinel) {
      Py_DECREF(py_key);
      py_mongory_memory_pool_t *py_pool = (py_mongory_memory_pool_t *)table->base.pool;
      if (!py_pool || !py_pool->scratch_refs || PyList_Append(py_pool->scratch_refs, val) < 0) {
        Py_DECREF(val);
        py_capture_callback_error();
        return NULL;
      }
      Py_DECREF(val);
      return py_to_mongory_value_shallow(table->base.pool, val);
    }
    Py_DECREF(val);
  }

  if (!table->py_dict) {
    Py_DECREF(py_key);
    return NULL;
  }
  PyObject *val = PyDict_GetItemWithError(table->py_dict, py_key);
  Py_DECREF(py_key);
  if (!val) {
    if (PyErr_Occurred()) PyErr_Clear();
    return NULL;
  }
  return py_to_mongory_value_shallow(table->base.pool, val);
}

static bool py_mongory_table_each(mongory_table *self, void *acc, mongory_table_each_pair_callback_func callback) {
  py_mongory_table_t *table = (py_mongory_table_t *)self;
  if (!table->py_dict) {
    return true;
  }
  Py_ssize_t pos = 0;
  PyObject *key = NULL;
  PyObject *val = NULL;
  while (PyDict_Next(table->py_dict, &pos, &key, &val)) {
    Py_INCREF(key);
    Py_INCREF(val);
    const char *key_cstr = NULL;
    PyObject *tmp_str = NULL;
    if (PyUnicode_Check(key)) {
      key_cstr = PyUnicode_AsUTF8(key);
    } else {
      tmp_str = PyObject_Str(key);
      if (tmp_str) {
        key_cstr = PyUnicode_AsUTF8(tmp_str);
      }
    }
    if (!key_cstr) {
      py_capture_callback_error();
      Py_XDECREF(tmp_str);
      Py_DECREF(val);
      Py_DECREF(key);
      return false;
    }
    mongory_value *mg_val = py_to_mongory_value_shallow(self->pool, val);
    bool cont = mg_val && callback(key_cstr, mg_val, acc);
    Py_XDECREF(tmp_str);
    Py_DECREF(val);
    Py_DECREF(key);
    if (!cont) {
      return false;
    }
  }
  return true;
}

mongory_value *py_mongory_table_wrap(mongory_memory_pool *pool, PyObject *dict_obj, PyObject *raw_obj) {
  py_mongory_table_t *table = MG_ALLOC_PTR(pool, py_mongory_table_t);
  if (!table) return NULL;
  py_mongory_memory_pool_t *py_pool = (py_mongory_memory_pool_t *)pool;
  table->base.pool = pool;
  table->base.get = py_mongory_table_get;
  table->base.set = NULL;
  table->base.del = NULL;
  table->base.each = py_mongory_table_each;
  table->py_dict = dict_obj;
  table->raw_obj = raw_obj ? raw_obj : dict_obj;
  table->base.count = dict_obj ? (size_t)PyDict_Size(dict_obj) : SIZE_MAX;
  table->owner = py_pool ? py_pool->owner : NULL;
  mongory_value *mg_val = mongory_value_wrap_t(pool, &table->base);
  if (mg_val) {
    mg_val->origin = (void *)(raw_obj ? raw_obj : dict_obj);
    mg_val->to_str = py_mongory_value_to_cstr;
  }
  return mg_val;
}

static mongory_value *py_mongory_array_get(mongory_array *self, size_t index) {
  py_mongory_array_t *arr = (py_mongory_array_t *)self;
  Py_ssize_t len = py_seq_len(arr->py_seq, arr->is_tuple);
  if (index >= (size_t)len) {
    return NULL;
  }
  PyObject *item = py_seq_item(arr->py_seq, (Py_ssize_t)index, arr->is_tuple);
  return py_to_mongory_value_shallow(self->pool, item);
}

static bool py_mongory_array_each(mongory_array *self, void *acc, mongory_array_callback_func callback) {
  py_mongory_array_t *arr = (py_mongory_array_t *)self;
  for (Py_ssize_t i = 0; i < py_seq_len(arr->py_seq, arr->is_tuple); i++) {
    PyObject *item = py_seq_item(arr->py_seq, i, arr->is_tuple);
    Py_INCREF(item);
    mongory_value *mg_val = py_to_mongory_value_shallow(self->pool, item);
    bool cont = mg_val && callback(mg_val, acc);
    Py_DECREF(item);
    if (!cont) {
      return false;
    }
  }
  return true;
}

mongory_value *py_mongory_array_wrap(mongory_memory_pool *pool, PyObject *seq_obj, bool is_tuple) {
  py_mongory_array_t *arr = MG_ALLOC_PTR(pool, py_mongory_array_t);
  if (!arr) return NULL;
  arr->base.pool = pool;
  arr->base.get = py_mongory_array_get;
  arr->base.set = NULL;
  arr->base.push = NULL;
  arr->base.each = py_mongory_array_each;
  arr->py_seq = seq_obj;
  arr->is_tuple = is_tuple;
  arr->base.count = (size_t)py_seq_len(seq_obj, is_tuple);
  mongory_value *mg_val = mongory_value_wrap_a(pool, &arr->base);
  if (mg_val) {
    mg_val->origin = (void *)seq_obj;
    mg_val->to_str = py_mongory_value_to_cstr;
  }
  return mg_val;
}

PyObject *py_mongory_value_to_py(mongory_value *val) {
  if (!val) {
    Py_RETURN_NONE;
  }
  if (val->origin != NULL) {
    PyObject *orig = (PyObject *)val->origin;
    Py_INCREF(orig);
    return orig;
  }
  /* Core-synthesized integer values (e.g., `$size` passing array length to a nested matcher). */
  if (val->type == MONGORY_TYPE_INT) {
    return PyLong_FromLongLong((long long)val->data.i);
  }
  Py_RETURN_NONE;
}
