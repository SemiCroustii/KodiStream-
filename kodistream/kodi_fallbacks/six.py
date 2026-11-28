"""Minimal Python 3 fallback for `six` when not installed via pip or script.module.six."""

from __future__ import annotations

import html.parser as _html_parser
import http.cookiejar as _http_cookiejar
import io as _io
import sys as _sys
import types
import urllib.error as _urllib_error
import urllib.parse as _urllib_parse
import urllib.request as _urllib_request

__path__ = []

PY2 = False
PY3 = True

string_types = (str,)
integer_types = (int,)
class_types = (type,)
text_type = str
binary_type = bytes

StringIO = _io.StringIO
BytesIO = _io.BytesIO


def ensure_str(s, encoding="utf-8", errors="strict"):
    if isinstance(s, bytes):
        return s.decode(encoding, errors)
    if isinstance(s, str):
        return s
    raise TypeError(f"not expecting type '{type(s)}'")


def ensure_binary(s, encoding="utf-8", errors="strict"):
    if isinstance(s, bytes):
        return s
    if isinstance(s, str):
        return s.encode(encoding, errors)
    raise TypeError(f"not expecting type '{type(s)}'")


def ensure_text(s, encoding="utf-8", errors="strict"):
    return ensure_str(s, encoding=encoding, errors=errors)


def u(s):
    return s


def b(s):
    return s.encode("latin-1")


def iteritems(d, **kw):
    return iter(d.items(**kw))


def iterkeys(d, **kw):
    return iter(d.keys(**kw))


def itervalues(d, **kw):
    return iter(d.values(**kw))


def add_metaclass(metaclass):
    def wrapper(cls):
        orig_vars = cls.__dict__.copy()
        slots = orig_vars.get("__slots__")
        if slots is not None:
            if isinstance(slots, str):
                slots = [slots]
            for slots_var in slots:
                orig_vars.pop(slots_var)
        orig_vars.pop("__dict__", None)
        orig_vars.pop("__weakref__", None)
        return metaclass(cls.__name__, cls.__bases__, orig_vars)

    return wrapper


moves = types.ModuleType("six.moves")
moves.__path__ = []
moves.urllib_parse = _urllib_parse
moves.urllib_request = _urllib_request
moves.urllib_error = _urllib_error
moves.http_cookiejar = _http_cookiejar
moves.html_parser = _html_parser
moves.range = range
moves.queue = __import__("queue")
moves.urllib = types.ModuleType("six.moves.urllib")
moves.urllib.__path__ = []
moves.urllib.parse = _urllib_parse
moves.urllib.request = _urllib_request
moves.urllib.error = _urllib_error

_sys.modules[__name__ + ".moves"] = moves
_sys.modules[__name__ + ".moves.urllib"] = moves.urllib
_sys.modules[__name__ + ".moves.urllib.parse"] = _urllib_parse
_sys.modules[__name__ + ".moves.urllib.request"] = _urllib_request
_sys.modules[__name__ + ".moves.urllib.error"] = _urllib_error
_sys.modules[__name__ + ".moves.urllib_parse"] = _urllib_parse
_sys.modules[__name__ + ".moves.urllib_request"] = _urllib_request
_sys.modules[__name__ + ".moves.urllib_error"] = _urllib_error
_sys.modules[__name__ + ".moves.http_cookiejar"] = _http_cookiejar
_sys.modules[__name__ + ".moves.html_parser"] = _html_parser
_sys.modules[__name__ + ".moves.queue"] = moves.queue
