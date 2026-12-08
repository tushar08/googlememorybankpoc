"""Trajectory capture: the ordered list of tool steps behind one customer turn.

The gateway and the digital assistant open a recording per turn. Agent tool calls are added from ADK events;
servicing-system calls are added by the @step decorator. Nested calls count once, as the outer step.
Outside a recording everything here is a no-op.
"""
from __future__ import annotations

import contextlib
import functools
from contextvars import ContextVar

_steps: ContextVar[list | None] = ContextVar("trajectory_steps", default=None)
_inside: ContextVar[bool] = ContextVar("trajectory_inside", default=False)


def active() -> bool:
    return _steps.get() is not None


@contextlib.contextmanager
def recording():
    """Yield the step list for this turn. A nested recording reuses the outer list."""
    current = _steps.get()
    if current is not None:
        yield current
        return
    token = _steps.set([])
    try:
        yield _steps.get()
    finally:
        _steps.reset(token)


def add(name: str, args: dict | None = None, result=None, kind: str = "tool", at: int | None = None) -> dict:
    entry = {"kind": kind, "name": name, "args": args or {}, "result": result}
    steps = _steps.get()
    if steps is not None:
        steps.insert(len(steps) if at is None else at, entry)
    return entry


def step(name: str, *arg_names: str):
    """Record a synchronous servicing-system method as a tool step."""
    def wrap(fn):
        @functools.wraps(fn)
        def inner(self, *a, **kw):
            if _steps.get() is None or _inside.get():
                return fn(self, *a, **kw)
            token = _inside.set(True)
            entry = add(name, {**dict(zip(arg_names, a)), **kw})
            try:
                entry["result"] = fn(self, *a, **kw)
                return entry["result"]
            except Exception as exc:
                entry["result"] = {"status": "error", "reason": str(exc)}
                raise
            finally:
                _inside.reset(token)
        return inner
    return wrap
