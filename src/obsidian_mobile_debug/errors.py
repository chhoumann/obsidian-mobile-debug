"""Typed failures. ``cli.main`` maps them to an exit code and message once.

Library code raises these instead of ``SystemExit`` so callers - retry loops,
the verify orchestrator, tests - can tell a transport hiccup from a refusal
and never swallow an interpreter exit or Ctrl-C by accident.
"""

from __future__ import annotations


class OmdError(Exception):
    """A failure whose message names the fix. The CLI prints it and exits 1."""


class DeviceError(OmdError):
    """The device transport failed: no device, page, socket, or reply in time.

    Worth retrying while Obsidian reloads (a vault switch tears the page down),
    unlike a refusal such as a safety guard or lock contention.
    """


class NoPageError(DeviceError):
    """The app shows no page at all: it is closed, or between two pages of a reload."""
