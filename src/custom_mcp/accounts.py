"""Per-call active-account context.

The active account is carried in a :class:`contextvars.ContextVar`, never stored
on a plugin instance or in a module global. :func:`account_context` sets it for
one call; the plugin host copies the current context into each worker thread.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

DEFAULT_ACCOUNT = "default"
_active_account: ContextVar[str] = ContextVar("custom_mcp_active_account", default=DEFAULT_ACCOUNT)


def current_account() -> str:
    """Return the account id active in this task/thread."""
    return _active_account.get() or DEFAULT_ACCOUNT


def set_account(account_id: str) -> object:
    return _active_account.set(account_id)


def reset_account(token: object) -> None:
    _active_account.reset(token)  # type: ignore[arg-type]


@contextmanager
def account_context(account_id: str | None) -> Iterator[None]:
    """Bind ``account_id`` (or default when None) for the enclosed call."""
    token = _active_account.set(account_id or DEFAULT_ACCOUNT)
    try:
        yield
    finally:
        _active_account.reset(token)


__all__ = [
    "DEFAULT_ACCOUNT",
    "account_context",
    "current_account",
    "reset_account",
    "set_account",
]
