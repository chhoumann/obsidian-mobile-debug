"""Paths as users type them."""

from __future__ import annotations

from pathlib import Path

from .errors import OmdError


def user_path(value: str | Path) -> Path:
    """``value`` with a leading ``~`` or ``~name`` expanded."""
    try:
        return Path(value).expanduser()
    except RuntimeError as exc:
        raise OmdError(
            f"Cannot expand {str(value)!r}: no such user on this machine. "
            "Use a full path."
        ) from exc
