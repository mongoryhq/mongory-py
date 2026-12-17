/**
 * @file py_mongory_cmatcher.c
 * @brief CMatcher Python type lifecycle, GC hooks, matching, and explain_tree/trace_tree methods.
 */
#include "mongory_ext_internal.h"

static int py_mongory_matcher_release(py_mongory_matcher_t *self) {
  if (self->pool) {
    py_mongory_memory_pool_destroy(self->pool);
    self->pool = NULL;
  }
  while (self->scratch_free_list) {
    py_mongory_memory_pool_t *scratch = self->scratch_free_list;
    self->scratch_free_list = scratch->next_scratch;
    scratch->next_scratch = NULL;
    py_mongory_memory_pool_destroy(scratch);
  }
  self->matcher = NULL;
  self->condition = NULL;
  self->key_cache = NULL;
  Py_CLEAR(self->keep_alive_list);
  Py_CLEAR(self->raw_condition);
  Py_CLEAR(self->context);
  Py_CLEAR(self->fields_dict);
  Py_CLEAR(self->missing_sentinel);
  return 0;
}

static int CMatcher_traverse(py_mongory_matcher_t *self, visitproc visit, void *arg) {
  Py_VISIT(self->keep_alive_list);
  Py_VISIT(self->raw_condition);
  Py_VISIT(self->context);
  Py_VISIT(self->fields_dict);
  Py_VISIT(self->missing_sentinel);
  return 0;
}

static void CMatcher_dealloc(py_mongory_matcher_t *self) {
  PyObject_GC_UnTrack((PyObject *)self);
  py_mongory_matcher_release(self);
  if (self->lock) {
    PyThread_free_lock(self->lock);
    self->lock = NULL;
  }
  Py_TYPE(self)->tp_free((PyObject *)self);
}

static PyObject *CMatcher_new(PyTypeObject *type, PyObject *args, PyObject *kwds) {
  (void)args;
  (void)kwds;
  py_mongory_matcher_t *self = (py_mongory_matcher_t *)type->tp_alloc(type, 0);
  if (!self) return NULL;
  /* tp_alloc zero-fills the remaining fields. */
  self->lock = PyThread_allocate_lock();
  if (!self->lock) {
    Py_DECREF(self);
    return PyErr_NoMemory();
  }
  return (PyObject *)self;
}

/* Recursive acquire; blocks with the GIL released so the holder can finish its Python callbacks. */
static void py_matcher_lock(py_mongory_matcher_t *self) {
  unsigned long tid = PyThread_get_thread_ident();
  if (self->lock_depth > 0 && self->lock_owner == tid) {
    self->lock_depth++;
    return;
  }
  if (!PyThread_acquire_lock(self->lock, NOWAIT_LOCK)) {
    Py_BEGIN_ALLOW_THREADS
    PyThread_acquire_lock(self->lock, WAIT_LOCK);
    Py_END_ALLOW_THREADS
  }
  self->lock_owner = tid;
  self->lock_depth = 1;
}

static void py_matcher_unlock(py_mongory_matcher_t *self) {
  if (--self->lock_depth == 0) {
    self->lock_owner = 0;
    PyThread_release_lock(self->lock);
  }
}

static bool py_read_size_attr(PyObject *obj, const char *name, size_t *out, bool *has_val) {
  *has_val = false;
  if (!obj || obj == Py_None) return true;
  PyObject *val = PyObject_GetAttrString(obj, name);
  if (!val) {
    if (PyErr_ExceptionMatches(PyExc_AttributeError)) {
      PyErr_Clear();
      return true;
    }
    return false;
  }
  if (val == Py_None) {
    Py_DECREF(val);
    return true;
  }
  size_t parsed = PyLong_AsSize_t(val);
  Py_DECREF(val);
  if (parsed == (size_t)-1 && PyErr_Occurred()) {
    return false;
  }
  *out = parsed;
  *has_val = true;
  return true;
}

static int py_check_converter_mask(PyObject *ctx_obj, bool *has_converters, uint16_t *mask_out) {
  *has_converters = false;
  *mask_out = 0;
  if (!ctx_obj || ctx_obj == Py_None) {
    return 0;
  }
  PyObject *convs = PyObject_GetAttrString(ctx_obj, "converters");
  if (!convs) {
    if (PyErr_ExceptionMatches(PyExc_AttributeError)) {
      PyErr_Clear();
      return 0;
    }
    return -1;
  }
  if (!PyDict_Check(convs) || PyDict_GET_SIZE(convs) == 0) {
    Py_DECREF(convs);
    return 0;
  }

  *has_converters = true;
  uint16_t mask = 0;
  Py_ssize_t pos = 0;
  PyObject *typ = NULL;
  PyObject *fn = NULL;
  while (PyDict_Next(convs, &pos, &typ, &fn)) {
    Py_INCREF(typ);
    int rc;
    if ((rc = PyObject_IsSubclass((PyObject *)Py_TYPE(Py_None), typ)) < 0) goto err;
    if (rc) mask |= PY_CONV_NONE;
    /* Keep CompileContext._apply_converter's `bool != int` rule when typ is exact `int`. */
    if (typ != (PyObject *)&PyLong_Type) {
      if ((rc = PyObject_IsSubclass((PyObject *)&PyBool_Type, typ)) < 0) goto err;
      if (rc) mask |= PY_CONV_BOOL;
    }
    if ((rc = PyObject_IsSubclass((PyObject *)&PyLong_Type, typ)) < 0) goto err;
    if (rc) mask |= PY_CONV_INT;
    if ((rc = PyObject_IsSubclass((PyObject *)&PyFloat_Type, typ)) < 0) goto err;
    if (rc) mask |= PY_CONV_FLOAT;
    if ((rc = PyObject_IsSubclass((PyObject *)&PyUnicode_Type, typ)) < 0) goto err;
    if (rc) mask |= PY_CONV_STR;
    if ((rc = PyObject_IsSubclass((PyObject *)&PyTuple_Type, typ)) < 0) goto err;
    if (rc) mask |= PY_CONV_TUPLE;
    if ((rc = PyObject_IsSubclass((PyObject *)&PyList_Type, typ)) < 0) goto err;
    if (rc) mask |= PY_CONV_LIST;
    if ((rc = PyObject_IsSubclass((PyObject *)&PyDict_Type, typ)) < 0) goto err;
    if (rc) mask |= PY_CONV_DICT;
    if (py_re_pattern_type) {
      if ((rc = PyObject_IsSubclass(py_re_pattern_type, typ)) < 0) goto err;
      if (rc) mask |= PY_CONV_REGEX;
    }
    Py_DECREF(typ);
  }
  Py_DECREF(convs);
  *mask_out = mask;
  return 0;

err:
  Py_DECREF(typ);
  Py_DECREF(convs);
  return -1;
}

static int py_init_field_hooks(py_mongory_matcher_t *self, PyObject *ctx_obj) {
  self->has_field_resolvers = false;
  self->fields_dict = NULL;
  self->missing_sentinel = NULL;
  if (!ctx_obj || ctx_obj == Py_None) {
    return 0;
  }

  PyObject *fields = PyObject_GetAttrString(ctx_obj, "fields");
  if (fields) {
    if (PyDict_Check(fields) && PyDict_GET_SIZE(fields) > 0) {
      self->fields_dict = fields; /* steals reference */
    } else {
      Py_DECREF(fields);
    }
  } else if (PyErr_ExceptionMatches(PyExc_AttributeError)) {
    PyErr_Clear();
  } else {
    return -1;
  }

  PyObject *resolvers = PyObject_GetAttrString(ctx_obj, "field_resolvers");
  if (resolvers) {
    if (PyDict_Check(resolvers) && PyDict_GET_SIZE(resolvers) > 0) {
      self->has_field_resolvers = true;
    }
    Py_DECREF(resolvers);
  } else if (PyErr_ExceptionMatches(PyExc_AttributeError)) {
    PyErr_Clear();
  } else {
    return -1;
  }

  if (!self->has_field_resolvers) {
    PyObject *attr_access = PyObject_GetAttrString(ctx_obj, "attr_access");
    if (attr_access) {
      int truth = PyObject_IsTrue(attr_access);
      Py_DECREF(attr_access);
      if (truth < 0) return -1;
      if (truth == 1) self->has_field_resolvers = true;
    } else if (PyErr_ExceptionMatches(PyExc_AttributeError)) {
      PyErr_Clear();
    } else {
      return -1;
    }
  }

  if (self->fields_dict || self->has_field_resolvers) {
    PyObject *missing = PyObject_GetAttrString(ctx_obj, "missing");
    if (!missing) {
      if (PyErr_ExceptionMatches(PyExc_AttributeError)) {
        PyErr_Clear();
      } else {
        return -1;
      }
    } else {
      self->missing_sentinel = missing; /* steals reference */
    }
  }
  return 0;
}

static int CMatcher_init(py_mongory_matcher_t *self, PyObject *args, PyObject *kwds) {
  static char *kwlist[] = {"condition", "context", NULL};
  PyObject *cond_obj = NULL;
  PyObject *ctx_obj = Py_None;
  if (!PyArg_ParseTupleAndKeywords(args, kwds, "O|O", kwlist, &cond_obj, &ctx_obj)) {
    return -1;
  }
  /* Re-initializing would free pools that an in-flight match may still use. */
  if (self->pool) {
    PyErr_SetString(PyExc_TypeError, "CMatcher is already initialized");
    return -1;
  }
  if (!PyDict_Check(cond_obj)) {
    PyErr_SetString(py_invalid_condition_error, "Normalized condition must be a dict");
    return -1;
  }

  size_t ctx_depth = 0;
  size_t ctx_nodes = 0;
  bool has_depth = false;
  bool has_nodes = false;
  if (!py_read_size_attr(ctx_obj, "max_depth", &ctx_depth, &has_depth) ||
      !py_read_size_attr(ctx_obj, "max_nodes", &ctx_nodes, &has_nodes)) {
    return -1;
  }
  if (py_check_converter_mask(ctx_obj, &self->has_converters, &self->conv_exact_mask) < 0) {
    return -1;
  }
  if (py_init_field_hooks(self, ctx_obj) < 0) {
    py_mongory_matcher_release(self);
    return -1;
  }

  self->keep_alive_list = PyList_New(0);
  self->pool = py_mongory_memory_pool_new(self);
  self->scratch_free_list = py_mongory_memory_pool_new(self);
  if (!self->keep_alive_list || !self->pool || !self->scratch_free_list) {
    py_mongory_matcher_release(self);
    PyErr_NoMemory();
    return -1;
  }

  Py_INCREF(cond_obj);
  self->raw_condition = cond_obj;
  Py_INCREF(ctx_obj);
  self->context = ctx_obj;

  mongory_matcher_options opts = mongory_matcher_options_default();
  if (has_depth) opts.max_depth = ctx_depth;
  if (has_nodes) opts.max_nodes = ctx_nodes;
  mongory_memory_pool *pool_base = &self->pool->base;
  py_call_frame frame;
  py_frame_enter(&frame);
  self->key_cache = mongory_table_new(pool_base);
  self->condition = py_to_mongory_value_deep(pool_base, cond_obj);
  self->matcher = mongory_matcher_new_with_options(pool_base, self->condition, (void *)ctx_obj,
                                                   (has_depth || has_nodes) ? &opts : NULL);
  py_frame_exit(&frame);

  if (py_frame_finish(&frame, pool_base, py_invalid_condition_error, "Failed to compile condition",
                      !self->matcher || !self->key_cache || !self->condition)) {
    py_mongory_matcher_release(self);
    return -1;
  }
  return 0;
}

static py_mongory_memory_pool_t *py_scratch_acquire(py_mongory_matcher_t *self) {
  py_mongory_memory_pool_t *scratch = self->scratch_free_list;
  if (scratch) {
    self->scratch_free_list = scratch->next_scratch;
    scratch->next_scratch = NULL;
    scratch->base.error = NULL;
    return scratch;
  }
  return py_mongory_memory_pool_new(self);
}

#define PY_MONGORY_SCRATCH_MAX_RETAIN_BYTES (1024u * 1024u)

static void py_scratch_release(py_mongory_matcher_t *self, py_mongory_memory_pool_t *scratch) {
  if (!scratch) return;
  if (mongory_memory_pool_total_bytes(&scratch->base) > PY_MONGORY_SCRATCH_MAX_RETAIN_BYTES) {
    // Drop oversized outlier scratch pools rather than pinning megabytes on a long-lived CMatcher.
    py_mongory_memory_pool_destroy(scratch);
    return;
  }
  py_mongory_memory_pool_reset(scratch);
  scratch->next_scratch = self->scratch_free_list;
  self->scratch_free_list = scratch;
}

static bool py_matcher_check_ready(py_mongory_matcher_t *self) {
  if (!self->matcher || !self->pool) {
    PyErr_SetString(py_mongory_error, "Matcher is not initialized");
    return false;
  }
  return true;
}

static PyObject *CMatcher_match(py_mongory_matcher_t *self, PyObject *record) {
  if (!py_matcher_check_ready(self)) return NULL;
  py_matcher_lock(self);
  if (self->tracing) {
    py_matcher_unlock(self);
    PyErr_SetString(py_mongory_error, "Cannot call match() re-entrantly while trace_tree() is active on the same Matcher");
    return NULL;
  }
  py_mongory_memory_pool_t *scratch = py_scratch_acquire(self);
  if (!scratch) {
    py_matcher_unlock(self);
    return PyErr_NoMemory();
  }
  mongory_memory_pool *scratch_base = &scratch->base;

  py_call_frame frame;
  py_frame_enter(&frame);
  mongory_value *data_val = py_to_mongory_value_shallow(scratch_base, record);
  bool matched = mongory_matcher_match(self->matcher, data_val);
  py_frame_exit(&frame);

  bool failed = py_frame_finish(&frame, scratch_base, py_invalid_condition_error, "Match evaluation failed", false);
  py_scratch_release(self, scratch);
  py_matcher_unlock(self);
  if (failed) return NULL;
  return PyBool_FromLong(matched);
}

static bool py_dict_set_owned(PyObject *dict, const char *key, PyObject *val) {
  if (!val) return false;
  int rc = PyDict_SetItemString(dict, key, val);
  Py_DECREF(val);
  return rc == 0;
}

static bool py_dict_set_cstr(PyObject *dict, const char *key, const char *s) {
  return py_dict_set_owned(dict, key, PyUnicode_FromString(s));
}

typedef struct {
  PyObject *dict;
  mongory_memory_pool *pool;
  bool ok;
} py_tree_table_ctx_t;

static PyObject *py_tree_value_to_py(mongory_value *val, mongory_memory_pool *pool);

static bool py_tree_table_entry_cb(const char *key, mongory_value *val, void *acc) {
  py_tree_table_ctx_t *ctx = (py_tree_table_ctx_t *)acc;
  PyObject *py_val = py_tree_value_to_py(val, ctx->pool);
  if (!py_val) {
    ctx->ok = false;
    return false;
  }
  if (PyDict_SetItemString(ctx->dict, key ? key : "", py_val) < 0) {
    Py_DECREF(py_val);
    ctx->ok = false;
    return false;
  }
  Py_DECREF(py_val);
  return true;
}

static PyObject *py_tree_value_to_py(mongory_value *val, mongory_memory_pool *pool) {
  if (!val) {
    Py_RETURN_NONE;
  }
  if (val->type == MONGORY_TYPE_REGEX && val->to_str) {
    char *s = val->to_str(val, pool);
    if (!s) {
      if (pool && pool->error) {
        if (pool->error->type == MONGORY_ERROR_MEMORY) {
          return PyErr_NoMemory();
        }
        PyErr_SetString(py_mongory_error, pool->error->message ? pool->error->message : "Regex stringify failed");
        return NULL;
      }
      Py_RETURN_NONE;
    }
    return PyUnicode_FromString(s);
  }
  if (val->origin != NULL) {
    PyObject *orig = (PyObject *)val->origin;
    Py_INCREF(orig);
    return orig;
  }
  switch (val->type) {
    case MONGORY_TYPE_NULL:
      Py_RETURN_NONE;
    case MONGORY_TYPE_BOOL:
      if (val->data.b) Py_RETURN_TRUE;
      Py_RETURN_FALSE;
    case MONGORY_TYPE_INT:
      return PyLong_FromLongLong((long long)val->data.i);
    case MONGORY_TYPE_DOUBLE:
      return PyFloat_FromDouble(val->data.d);
    case MONGORY_TYPE_STRING:
      return PyUnicode_FromString(val->data.s ? val->data.s : "");
    case MONGORY_TYPE_ARRAY: {
      mongory_array *arr = val->data.a;
      size_t count = arr ? arr->count : 0;
      PyObject *list = PyList_New((Py_ssize_t)count);
      if (!list) return NULL;
      for (size_t i = 0; i < count; i++) {
        PyObject *item = py_tree_value_to_py(arr->get(arr, i), pool);
        if (!item) {
          Py_DECREF(list);
          return NULL;
        }
        PyList_SET_ITEM(list, (Py_ssize_t)i, item);
      }
      return list;
    }
    case MONGORY_TYPE_TABLE: {
      PyObject *dict = PyDict_New();
      if (!dict) return NULL;
      if (val->data.t && val->data.t->each) {
        py_tree_table_ctx_t ctx = {dict, pool, true};
        val->data.t->each(val->data.t, &ctx, py_tree_table_entry_cb);
        if (!ctx.ok) {
          Py_DECREF(dict);
          return NULL;
        }
      }
      return dict;
    }
    default:
      Py_RETURN_NONE;
  }
}

static PyObject *py_tree_node_to_dict(mongory_value *node_val, mongory_memory_pool *pool) {
  if (!node_val || node_val->type != MONGORY_TYPE_TABLE || !node_val->data.t) {
    Py_RETURN_NONE;
  }
  mongory_table *node = node_val->data.t;
  PyObject *dict = PyDict_New();
  if (!dict) return NULL;

  mongory_value *kind_val = node->get(node, "kind");
  if (kind_val && kind_val->type == MONGORY_TYPE_STRING) {
    if (!py_dict_set_cstr(dict, "kind", kind_val->data.s ? kind_val->data.s : "")) goto error;
  }

  mongory_value *label_val = node->get(node, "label");
  if (label_val && label_val->type == MONGORY_TYPE_STRING) {
    if (!py_dict_set_cstr(dict, "label", label_val->data.s ? label_val->data.s : "")) goto error;
  }

  mongory_value *prio_val = node->get(node, "priority");
  if (prio_val && prio_val->type == MONGORY_TYPE_DOUBLE) {
    if (!py_dict_set_owned(dict, "priority", PyFloat_FromDouble(prio_val->data.d))) goto error;
  }

  mongory_value *order_val = node->get(node, "order");
  if (order_val && order_val->type == MONGORY_TYPE_INT) {
    if (!py_dict_set_owned(dict, "order", PyLong_FromLongLong((long long)order_val->data.i))) goto error;
  }

  mongory_value *op_val = node->get(node, "operator");
  if (op_val && op_val->type == MONGORY_TYPE_STRING && op_val->data.s) {
    if (!py_dict_set_cstr(dict, "operator", op_val->data.s)) goto error;
  }

  mongory_value *field_val = node->get(node, "field");
  if (field_val && field_val->type == MONGORY_TYPE_STRING && field_val->data.s) {
    if (!py_dict_set_cstr(dict, "field", field_val->data.s)) goto error;
  }

  mongory_value *status_val = node->get(node, "status");
  if (status_val && status_val->type == MONGORY_TYPE_STRING && status_val->data.s) {
    if (!py_dict_set_cstr(dict, "status", status_val->data.s)) goto error;
  }

  mongory_value *exists_val = node->get(node, "exists");
  if (exists_val && exists_val->type == MONGORY_TYPE_BOOL) {
    PyObject *py_exists = exists_val->data.b ? Py_True : Py_False;
    Py_INCREF(py_exists);
    if (!py_dict_set_owned(dict, "exists", py_exists)) goto error;
  }

  mongory_value *val = node->get(node, "value");
  if (val) {
    if (!py_dict_set_owned(dict, "value", py_tree_value_to_py(val, pool))) goto error;
  }

  mongory_value *vtxt_val = node->get(node, "value_text");
  if (vtxt_val && vtxt_val->type == MONGORY_TYPE_STRING && vtxt_val->data.s) {
    if (!py_dict_set_cstr(dict, "value_text", vtxt_val->data.s)) goto error;
  }

  mongory_value *detail_val = node->get(node, "detail");
  if (detail_val && detail_val->type == MONGORY_TYPE_STRING && detail_val->data.s) {
    if (!py_dict_set_cstr(dict, "detail", detail_val->data.s)) goto error;
  }

  mongory_value *children_val = node->get(node, "children");
  PyObject *children_list = PyList_New(0);
  if (!children_list) goto error;
  if (children_val && children_val->type == MONGORY_TYPE_ARRAY && children_val->data.a) {
    mongory_array *arr = children_val->data.a;
    for (size_t i = 0; i < arr->count; i++) {
      PyObject *child = py_tree_node_to_dict(arr->get(arr, i), pool);
      if (!child) {
        Py_DECREF(children_list);
        goto error;
      }
      int rc = PyList_Append(children_list, child);
      Py_DECREF(child);
      if (rc < 0) {
        Py_DECREF(children_list);
        goto error;
      }
    }
  }
  if (!py_dict_set_owned(dict, "children", children_list)) goto error;

  return dict;

error:
  Py_DECREF(dict);
  return NULL;
}

static PyObject *CMatcher_explain_tree(py_mongory_matcher_t *self, PyObject *Py_UNUSED(ignored)) {
  if (!py_matcher_check_ready(self)) return NULL;
  py_matcher_lock(self);
  py_mongory_memory_pool_t *scratch = py_scratch_acquire(self);
  if (!scratch) {
    py_matcher_unlock(self);
    return PyErr_NoMemory();
  }
  mongory_memory_pool *scratch_base = &scratch->base;

  py_call_frame frame;
  py_frame_enter(&frame);
  mongory_value *tree = mongory_matcher_explain_tree(self->matcher, scratch_base);
  py_frame_exit(&frame);

  PyObject *py_tree = NULL;
  if (!py_frame_finish(&frame, scratch_base, py_mongory_error, "Explain failed", !tree)) {
    py_tree = py_tree_node_to_dict(tree, scratch_base);
  }
  py_scratch_release(self, scratch);
  py_matcher_unlock(self);
  return py_tree;
}

static PyObject *CMatcher_trace_tree(py_mongory_matcher_t *self, PyObject *record) {
  if (!py_matcher_check_ready(self)) return NULL;
  py_matcher_lock(self);
  if (self->tracing) {
    py_matcher_unlock(self);
    PyErr_SetString(py_mongory_error, "Cannot call trace_tree() re-entrantly on the same Matcher");
    return NULL;
  }
  py_mongory_memory_pool_t *trace_pool = py_mongory_memory_pool_new(self);
  if (!trace_pool) {
    py_matcher_unlock(self);
    return PyErr_NoMemory();
  }
  mongory_memory_pool *trace_base = &trace_pool->base;

  py_call_frame frame;
  py_frame_enter(&frame);
  mongory_value *data_val = py_to_mongory_value_shallow(trace_base, record);
  mongory_value *tree = NULL;
  if (data_val && !trace_base->error && !frame.exc) {
    self->tracing = true;
    tree = mongory_matcher_trace_tree(self->matcher, data_val);
    self->tracing = false;
  }
  py_frame_exit(&frame);

  PyObject *py_tree = NULL;
  if (!py_frame_finish(&frame, trace_base, py_invalid_condition_error, "Trace evaluation failed", !tree)) {
    py_tree = py_tree_node_to_dict(tree, trace_base);
  }
  py_mongory_memory_pool_destroy(trace_pool);
  py_matcher_unlock(self);
  return py_tree;
}

static PyObject *CMatcher_condition(py_mongory_matcher_t *self, void *Py_UNUSED(closure)) {
  if (!self->raw_condition) Py_RETURN_NONE;
  Py_INCREF(self->raw_condition);
  return self->raw_condition;
}

static PyObject *CMatcher_sizeof(py_mongory_matcher_t *self, PyObject *Py_UNUSED(ignored)) {
  size_t total = sizeof(py_mongory_matcher_t);
  if (self->lock) {
    py_matcher_lock(self);
  }
  if (self->pool) {
    total += sizeof(py_mongory_memory_pool_t) + mongory_memory_pool_total_bytes(&self->pool->base);
  }
  for (py_mongory_memory_pool_t *s = self->scratch_free_list; s != NULL; s = s->next_scratch) {
    total += sizeof(py_mongory_memory_pool_t) + mongory_memory_pool_total_bytes(&s->base);
  }
  if (self->lock) {
    py_matcher_unlock(self);
  }
  return PyLong_FromSize_t(total);
}

static PyMethodDef CMatcher_methods[] = {
  {"match", (PyCFunction)CMatcher_match, METH_O, "Evaluate record against compiled matcher."},
  {"explain_tree", (PyCFunction)CMatcher_explain_tree, METH_NOARGS, "Return structured explain tree dict."},
  {"trace_tree", (PyCFunction)CMatcher_trace_tree, METH_O, "Evaluate record and return structured trace tree dict."},
  {"__sizeof__", (PyCFunction)CMatcher_sizeof, METH_NOARGS,
   "Return size of CMatcher including native C pools in bytes."},
  {NULL, NULL, 0, NULL}
};

static PyGetSetDef CMatcher_getset[] = {
  {"condition", (getter)CMatcher_condition, NULL, "Normalized condition dict.", NULL},
  {NULL, NULL, NULL, NULL, NULL}
};

PyTypeObject CMatcherType = {
  PyVarObject_HEAD_INIT(NULL, 0)
  .tp_name = "mongory._mongory_ext.CMatcher",
  .tp_doc = "C99 mongory-core backed compiled matcher.",
  .tp_basicsize = sizeof(py_mongory_matcher_t),
  .tp_itemsize = 0,
  .tp_flags = Py_TPFLAGS_DEFAULT | Py_TPFLAGS_HAVE_GC,
  .tp_new = CMatcher_new,
  .tp_init = (initproc)CMatcher_init,
  .tp_dealloc = (destructor)CMatcher_dealloc,
  .tp_traverse = (traverseproc)CMatcher_traverse,
  .tp_clear = (inquiry)py_mongory_matcher_release,
  .tp_methods = CMatcher_methods,
  .tp_getset = CMatcher_getset,
};
