/**
 * @file py_mongory_adapters.c
 * @brief Bridges mongory-core regex, value converter, and custom matcher hooks to Python.
 */
#include "mongory_ext_internal.h"

/* ============================================================================
 * Regex Adapters (Python `re` module)
 * ============================================================================ */

static PyObject *py_mongory_regex_compile(mongory_memory_pool *pool, mongory_value *pattern, long flags,
                                          bool has_flags) {
  if (pattern->type == MONGORY_TYPE_REGEX && pattern->data.regex) {
    return (PyObject *)pattern->data.regex;
  }
  PyObject *pat_str = (PyObject *)pattern->origin;
  PyObject *compiled_re = has_flags
      ? PyObject_CallMethod(py_re_module, "compile", "Ol", pat_str, flags)
      : PyObject_CallMethod(py_re_module, "compile", "O", pat_str);
  if (!compiled_re) {
    py_capture_callback_error_as(py_invalid_condition_error, "Invalid $regex pattern");
    return NULL;
  }
  mongory_memory_pool *pattern_pool = pattern->pool;
  py_mongory_memory_pool_t *py_pattern_pool = (py_mongory_memory_pool_t *)pattern_pool;
  py_mongory_matcher_t *owner = py_pattern_pool ? py_pattern_pool->owner : NULL;
  void *orig_origin = pattern->origin;
  mongory_value *temp_val = mongory_value_wrap_regex(pool, (void *)compiled_re);
  PyObject *track_list = (owner && owner->keep_alive_list)
      ? owner->keep_alive_list
      : (py_pattern_pool ? py_pattern_pool->scratch_refs : NULL);
  if (!temp_val || !py_track_owned_ref(track_list, compiled_re)) {
    if (!temp_val) {
      Py_DECREF(compiled_re);
      pool->error = &MONGORY_ALLOC_ERROR;
    } else {
      py_capture_callback_error();
    }
    return NULL;
  }
  memcpy(pattern, temp_val, sizeof(mongory_value));
  pattern->pool = pattern_pool;
  pattern->origin = orig_origin;
  return compiled_re;
}

static bool py_mongory_regex_match_adapter(mongory_memory_pool *pool, mongory_value *pattern, mongory_value *value) {
  if (!pattern || !value || value->type != MONGORY_TYPE_STRING || !value->origin || py_callback_aborted()) {
    return false;
  }
  PyObject *py_str = (PyObject *)value->origin;
  PyObject *py_re = NULL;

  if (pattern->type == MONGORY_TYPE_REGEX && pattern->data.regex) {
    py_re = (PyObject *)pattern->data.regex;
  } else if (pattern->type == MONGORY_TYPE_STRING && pattern->origin) {
    py_re = py_mongory_regex_compile(pool, pattern, 0, false);
    if (!py_re) return false;
  } else {
    return false;
  }

  PyObject *match_obj = PyObject_CallMethod(py_re, "search", "O", py_str);
  if (!match_obj) {
    py_capture_callback_error();
    return false;
  }
  bool matched = (match_obj != Py_None);
  Py_DECREF(match_obj);
  return matched;
}

static bool py_mongory_regex_options_match_adapter(mongory_memory_pool *pool, mongory_value *pattern,
                                                   const char *options, mongory_value *value) {
  if (!pattern || !value || value->type != MONGORY_TYPE_STRING || py_callback_aborted()) {
    return false;
  }
  if (pattern->type == MONGORY_TYPE_STRING && pattern->origin) {
    long flags = 0;
    for (const char *flag = options; *flag; flag++) {
      if (*flag == 'i') flags |= 2;       /* re.IGNORECASE */
      else if (*flag == 'm') flags |= 8;  /* re.MULTILINE */
      else if (*flag == 's') flags |= 16; /* re.DOTALL */
    }
    if (!py_mongory_regex_compile(pool, pattern, flags, true)) {
      return false;
    }
  }
  return py_mongory_regex_match_adapter(pool, pattern, value);
}

static char *py_mongory_regex_stringify_adapter(mongory_memory_pool *pool, mongory_value *pattern) {
  if (!pool || !pattern || pattern->type != MONGORY_TYPE_REGEX || !pattern->data.regex) {
    return NULL;
  }
  PyObject *py_re = (PyObject *)pattern->data.regex;
  PyObject *pat_attr = PyObject_GetAttrString(py_re, "pattern");
  if (pat_attr && PyUnicode_Check(pat_attr)) {
    const char *cstr = PyUnicode_AsUTF8(pat_attr);
    if (cstr) {
      size_t len = strlen(cstr);
      char *out = (char *)MG_ALLOC(pool, len + 3);
      if (out) {
        out[0] = '"';
        memcpy(out + 1, cstr, len);
        out[len + 1] = '"';
        out[len + 2] = '\0';
      }
      Py_DECREF(pat_attr);
      return out;
    }
  }
  Py_XDECREF(pat_attr);
  PyErr_Clear();

  PyObject *repr_obj = PyObject_Repr(py_re);
  const char *fallback = repr_obj ? PyUnicode_AsUTF8(repr_obj) : NULL;
  if (!fallback) {
    PyErr_Clear();
    fallback = "<regex>";
  }
  size_t len = strlen(fallback);
  char *out = (char *)MG_ALLOC(pool, len + 1);
  if (out) {
    memcpy(out, fallback, len + 1);
  }
  Py_XDECREF(repr_obj);
  return out;
}

/* ============================================================================
 * Custom Matcher Adapters
 * ============================================================================ */

static bool py_mongory_custom_matcher_lookup(const char *key, void *extern_ctx) {
  PyObject *context = (PyObject *)extern_ctx;
  if (!context || context == Py_None || py_callback_aborted()) {
    return false;
  }
  PyObject *res = PyObject_CallMethod(context, "has_operator", "s", key);
  if (!res) {
    py_capture_callback_error();
    return false;
  }
  int truth = PyObject_IsTrue(res);
  Py_DECREF(res);
  if (truth < 0) {
    py_capture_callback_error();
    return false;
  }
  return truth == 1;
}

static mongory_matcher_custom_context *py_mongory_custom_matcher_build(const char *key, mongory_value *condition, void *ctx) {
  if (!condition || !condition->pool || !ctx) {
    return NULL;
  }
  mongory_memory_pool *pool = condition->pool;
  py_mongory_memory_pool_t *py_pool = (py_mongory_memory_pool_t *)pool;
  py_mongory_matcher_t *owner = py_pool ? py_pool->owner : NULL;
  PyObject *py_ctx = (PyObject *)ctx;
  PyObject *cond_obj = condition->origin ? (PyObject *)condition->origin : Py_None;

  if (py_callback_aborted()) {
    py_set_pool_error(pool, "Custom operator failed to compile");
    return NULL;
  }
  PyObject *built = PyObject_CallMethod(py_ctx, "build_operator", "sO", key, cond_obj);
  if (!built) {
    if (!PyErr_ExceptionMatches(PyExc_Exception)) {
      /* KeyboardInterrupt / SystemExit etc. propagate unchanged. */
      py_capture_callback_error();
      py_set_pool_error(pool, "Custom operator failed to compile");
      return NULL;
    }
    PyObject *cause = py_fetch_exception();
    const char *msg = "Custom operator failed to compile";
    PyObject *s = cause ? PyObject_Str(cause) : NULL;
    if (s) {
      const char *utf8 = PyUnicode_AsUTF8(s);
      if (utf8) {
        size_t len = strlen(utf8);
        char *buf = (char *)MG_ALLOC(pool, len + 1);
        if (buf) {
          memcpy(buf, utf8, len + 1);
          msg = buf;
        }
      }
      Py_DECREF(s);
    }
    PyErr_Clear();
    py_call_frame *frame = py_current_frame();
    if (frame && !frame->build_cause) {
      frame->build_cause = cause;
    } else {
      Py_XDECREF(cause);
    }
    py_set_pool_error(pool, msg);
    return NULL;
  }

  /* `built` is a tuple `(name_str, predicate_callable)` */
  const char *name_cstr = NULL;
  if (PyTuple_Check(built) && PyTuple_GET_SIZE(built) == 2 && PyCallable_Check(PyTuple_GET_ITEM(built, 1))) {
    name_cstr = PyUnicode_AsUTF8(PyTuple_GET_ITEM(built, 0));
  }
  if (!name_cstr) {
    PyErr_Clear();
    Py_DECREF(built);
    py_set_pool_error(pool, "Custom operator build_operator() must return (name: str, predicate: callable)");
    return NULL;
  }
  PyObject *pred_obj = PyTuple_GET_ITEM(built, 1);
  size_t name_len = strlen(name_cstr);
  char *copied_name = (char *)MG_ALLOC(pool, name_len + 1);
  if (copied_name) {
    memcpy(copied_name, name_cstr, name_len + 1);
  }

  Py_INCREF(pred_obj);
  if (!py_track_owned_ref(owner ? owner->keep_alive_list : NULL, pred_obj)) {
    Py_DECREF(built);
    py_capture_callback_error();
    py_set_pool_error(pool, "Failed to track custom operator predicate");
    return NULL;
  }
  Py_DECREF(built);

  mongory_matcher_custom_context *ret = MG_ALLOC_PTR(pool, mongory_matcher_custom_context);
  if (!ret) return NULL;
  ret->name = copied_name ? copied_name : key;
  ret->external_matcher = (void *)pred_obj;
  return ret;
}

static bool py_mongory_custom_matcher_match(void *external_matcher, mongory_value *value) {
  if (!external_matcher || py_callback_aborted()) return false;
  PyObject *pred = (PyObject *)external_matcher;
  PyObject *arg = NULL;
  if (value != NULL) {
    arg = py_mongory_value_to_py(value);
    if (!arg) {
      py_capture_callback_error();
      return false;
    }
  } else {
    Py_INCREF(Py_None);
    arg = Py_None;
  }
  PyObject *exists_arg = (value != NULL) ? Py_True : Py_False;
  PyObject *res = PyObject_CallFunctionObjArgs(pred, arg, exists_arg, NULL);
  Py_DECREF(arg);
  if (!res) {
    py_capture_callback_error();
    return false;
  }
  int truth = PyObject_IsTrue(res);
  Py_DECREF(res);
  if (truth < 0) {
    py_capture_callback_error();
    return false;
  }
  return truth == 1;
}

void py_mongory_register_adapters(void) {
  mongory_regex_func_set(py_mongory_regex_match_adapter);
  mongory_regex_options_func_set(py_mongory_regex_options_match_adapter);
  mongory_regex_stringify_func_set(py_mongory_regex_stringify_adapter);

  mongory_custom_matcher_lookup_func_set(py_mongory_custom_matcher_lookup);
  mongory_custom_matcher_build_func_set(py_mongory_custom_matcher_build);
  mongory_custom_matcher_match_func_set(py_mongory_custom_matcher_match);
}
