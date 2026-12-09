"""Block undeclared model use in deterministic MCP executors.

This is a server permission boundary, not an agent loop. A context-local guard
also rejects operations which catch the original denial and try to report success.
"""
from contextlib import contextmanager
from contextvars import ContextVar


class ModelCallDenied(RuntimeError):
    pass


_guard = ContextVar("psadmin_no_model_calls", default=None)


def require_model_calls_allowed():
    state = _guard.get()
    if state is not None:
        state[0] = True
        raise ModelCallDenied("Undeclared model call blocked")


@contextmanager
def forbid_model_calls():
    if _guard.get() is not None:
        yield
        return
    state = [False]
    token = _guard.set(state)
    try:
        yield
        if state[0]:
            raise ModelCallDenied("Undeclared model call blocked")
    finally:
        _guard.reset(token)
