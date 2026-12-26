"""Android transport: drive Obsidian's Chromium WebView over Chrome DevTools.

Android's WebView speaks standard CDP (unlike iOS's WIP), so once the app's
``webview_devtools_remote_<pid>`` unix socket is forwarded to a localhost TCP
port, ``Runtime.evaluate`` does everything. ``AndroidDevice`` owns:

- the adb serial every command targets (``--device`` / ``OMD_DEVICE`` /
  ``ANDROID_SERIAL``; several attached devices without one is an error),
- socket auto-discovery (``adb shell cat /proc/net/unix``, falling back to
  ``pidof`` to construct the name),
- an ephemeral ``adb forward tcp:0`` per command, removed on exit, so
  concurrent runs never share or tear down each other's port,
- ONE shared CDP ``ev()`` (awaitPromise) used by every subcommand.

adb is invoked as a subprocess; websockets is
imported lazily. Neither is touched during argument parsing, so ``--help``
works without a device. Broad ``except`` blocks re-raise ``DeviceError`` with
a concrete next step on purpose: adb/CDP errors are opaque and the hint is the
value.

Android has no backup/restore path (deploy never snapshots the plugin), so
``deploy`` targets a disposable scratch vault and requires --confirm-real-vault.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import itertools
import json
import os
import posixpath
import re
import shlex
import shutil
import socket
import struct
import sys
import time
import urllib.parse
import zlib
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import children as subprocess
from . import provision as prov
from .cli import DEFAULT_BUNDLE
from .commands import (
    cmd_eval,
    cmd_provision,
    cmd_reload,
    print_json,
    require_verified,
)
from .device import (
    NO_VAULT_MESSAGE,
    UNSTICK_HINT,
    choose_device,
    guard_real_vault,
    in_vault,
    read_runtime_state,
    reload_plugin,
    requested_device,
    resolve_plugin_files,
    utc_now_iso,
)
from .errors import DeviceError, OmdError
from .paths import user_path
from .provision import validate_segment
from .timeouts import Deadline, timeout_seconds, waiting

ALL_FILES_ACCESS_OP = "MANAGE_EXTERNAL_STORAGE"
DEVICE_HINT = (
    "Start an emulator (`omd android setup`) or connect a device with USB "
    "debugging enabled, then check `adb devices`."
)


# How Android titles its dialogs about an app that hangs or has crashed.
APP_DIALOG = re.compile(r"Application (Not Responding|Error): ([^\s}]+)")
# Everything on screen: a count of layouts, the focus, then the display and owner
# of each app window.
SHOWN_COMMAND = (
    "dumpsys window visible-apps | "
    "grep -E 'mLayoutSeq=|mCurrentFocus=|mSession=|package='"
)
# One screenshot with a look at the screen right before and right after it. All of
# it runs on the device, so that a slow connection does not widen the gap.
FRAME_MARK = b"--frame--\n"
CAPTURE_COMMAND = (
    f"{SHOWN_COMMAND}; echo {FRAME_MARK.decode().strip()}; "
    f"screencap | gzip -1; {SHOWN_COMMAND}"
)
# Names the serial of the throwaway emulator a command runs on.
THROWAWAY_ENV = "OMD_THROWAWAY_DEVICE"


# ---------- pure helpers (no device, safe to import/unit-test) ----------
def adb_bin() -> str:
    if configured := os.environ.get("ADB"):
        return configured
    from .android_sdk import find_sdk
    from .android_setup import default_sdk_root

    candidate = default_sdk_root() / "platform-tools" / "adb"
    if candidate.is_file():
        return str(candidate)
    if on_path := shutil.which("adb"):
        return on_path
    sdk = find_sdk()
    return str(sdk.adb) if sdk and sdk.adb.is_file() else "adb"


def forward_command(port: int, socket: str) -> list[str]:
    return ["forward", f"tcp:{port}", f"localabstract:{socket}"]


def forward_remove_command(port: int) -> list[str]:
    return ["forward", "--remove", f"tcp:{port}"]


def unix_socket_names(table: str) -> set[str]:
    """Socket names in ``/proc/net/unix`` (abstract names lose their ``@``)."""
    return {word.removeprefix("@") for word in table.split()}


def parse_adb_devices(output: str) -> list[str]:
    """Serials `adb devices` reports as usable (state ``device``)."""
    serials = []
    for line in output.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            serials.append(parts[0])
    return serials


def normalize_android_path(path: str) -> str:
    normalized = posixpath.normpath(path.strip())
    if not normalized.startswith("/"):
        raise OmdError(f"Android vault path must be absolute: {path!r}")
    return normalized


def android_vault_dir(root: str, vault_name: str) -> str:
    """Absolute on-device vault path from a parent root and a vault name."""
    validate_segment(vault_name, "Vault name")
    return normalize_android_path(f"{root}/{vault_name}")


# ---------- screen frames ----------
def parse_screencap(data: bytes) -> tuple[int, int, bytes]:
    """(width, height, RGBA pixels) from raw ``screencap`` output.

    The pixels follow a header of width, height and format, plus a color space
    since Android 9.
    """
    if len(data) >= 12:
        width, height, pixel_format = struct.unpack_from("<3I", data)
        header = len(data) - width * height * 4
        if pixel_format == 1 and header in (12, 16):
            return width, height, data[header:]
    raise DeviceError(
        "Android returned no usable screen image. Unlock the device, then retry."
    )


def is_blank_frame(width: int, height: int, pixels: bytes) -> bool:
    """Whether everything between Android's status and navigation bars is one color.

    Obsidian shows such a frame while it swaps pages. Even an empty note has
    Obsidian's own toolbar.
    """
    row = width * 4
    # The bars take up less than a twelfth of the height at either end.
    margin = height // 12
    content = pixels[margin * row : (height - margin) * row]
    return content == content[:4] * (len(content) // 4)


def encode_png(width: int, height: int, rgba: bytes) -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        checksum = zlib.crc32(kind + body)
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", checksum)

    row = width * 4
    # Each scanline starts with its filter type; 0 stores the pixels as they are.
    scanlines = b"".join(
        b"\0" + rgba[start : start + row] for start in range(0, len(rgba), row)
    )
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">2I5B", width, height, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(scanlines))
        + chunk(b"IEND", b"")
    )


# ---------- adb ----------
@contextlib.contextmanager
def _adb_errors(args: list[str]) -> Generator[None]:
    """Name the fix when adb is missing, hangs or refuses a command."""
    command = " ".join(args)
    try:
        with waiting(
            f"`adb {command[:80]}`", "If the device is stuck, try `adb reconnect`."
        ):
            yield
    except FileNotFoundError as exc:
        raise DeviceError(
            f"adb not found ({adb_bin()!r}). `omd android doctor` shows how to install it; "
            "if it is installed, set ADB to its path."
        ) from exc
    except OSError as exc:
        from .android_setup import cannot_run

        raise DeviceError(cannot_run(adb_bin(), exc)) from exc
    except subprocess.TimeoutExpired as exc:
        raise DeviceError(
            f"adb {command} did not finish within {exc.timeout:.0f}s; the device transport "
            "may be wedged (try `adb reconnect`)."
        ) from exc
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr if isinstance(exc.stderr, str) else exc.stderr.decode()
        raise DeviceError(f"adb {command} failed: {stderr.strip() or exc}") from exc


def run_adb(
    args: list[str], *, check: bool = True, timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    timeout = timeout_seconds(timeout)
    with _adb_errors(args):
        return subprocess.run(
            [adb_bin(), *args],
            check=check,
            text=True,
            capture_output=True,
            timeout=timeout,
        )


def is_listening(port: int) -> bool:
    with socket.socket() as sock:
        return sock.connect_ex(("127.0.0.1", port)) == 0


def open_device(args: argparse.Namespace) -> AndroidDevice:
    """The one Android device this command targets."""
    attached = parse_adb_devices(run_adb(["devices"]).stdout)
    serial = choose_device(
        requested_device(args, "OMD_DEVICE", "ANDROID_SERIAL"),
        attached,
        kind="Android device",
        hint=DEVICE_HINT,
    )
    return AndroidDevice(
        serial,
        args.bundle,
        port=getattr(args, "port", None),
        vault_root=getattr(args, "vault_root", prov.ANDROID_DEFAULT_ROOT),
        disposable=os.environ.get(THROWAWAY_ENV) == serial,
    )


@waiting("the list of Obsidian's pages", UNSTICK_HINT)
def cdp_targets(port: int, timeout: float | None = None) -> list[dict[str, Any]]:
    """Every DevTools target of the app.

    The WebView answers from the app's UI thread, so a busy page delays this as
    long as it delays an evaluation, and callers give both the same limit.
    """
    import urllib.request

    # CDP is an adb-forwarded loopback port, never reachable via a proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        return json.load(
            opener.open(
                f"http://localhost:{port}/json", timeout=timeout_seconds(timeout)
            )
        )
    except Exception as exc:
        raise DeviceError(
            f"Could not read the CDP target list on localhost:{port}: {exc}\n"
            "Obsidian may have been closed or killed. Open it and retry; "
            "`adb logcat -d` shows why it stopped."
        ) from exc


def page_metadata(target: dict[str, Any]) -> dict[str, Any]:
    """WebView state (attached, empty, visible, size) from a target's description.

    Android's WebView packs it into ``description`` as a JSON string. Anything
    else there says nothing about the page, so it reads as no metadata.
    """
    try:
        metadata = json.loads(target.get("description") or "{}")
    except (TypeError, ValueError):
        return {}
    return metadata if isinstance(metadata, dict) else {}


def is_live_obsidian_page(target: dict[str, Any]) -> bool:
    """Whether a target is Obsidian's own page, on screen.

    Obsidian serves its app from ``http://localhost/``. Its sidebars can add
    ``about:blank`` pages, and startup can leave a second localhost page that
    never attached to a view.
    """
    url = urllib.parse.urlsplit(target.get("url") or "")
    metadata = page_metadata(target)
    return (
        target.get("type") == "page"
        and url.scheme in {"http", "https"}
        and url.netloc == "localhost"
        and metadata.get("attached") is not False
        and metadata.get("empty") is not True
    )


def describe_target(target: dict[str, Any]) -> str:
    metadata = page_metadata(target)
    parts = [
        str(target.get("type")),
        target.get("url") or "(no url)",
        repr(target.get("title") or ""),
    ]
    if "width" in metadata and "height" in metadata:
        parts.append(f"{metadata['width']}x{metadata['height']}")
    parts += [
        f"{key}={json.dumps(metadata[key])}"
        for key in ("attached", "empty", "visible")
        if key in metadata
    ]
    return " | ".join(parts)


def select_page(targets: list[dict[str, Any]], bundle: str) -> dict[str, Any]:
    """The one live Obsidian page; none or several is an error, never a guess.

    Only Obsidian's own page can be told apart; another app gets its first one.
    """
    if bundle != DEFAULT_BUNDLE:
        if page := next((t for t in targets if t.get("type") == "page"), None):
            return page
        raise DeviceError(f"{bundle} shows no page. Open it, then retry.")
    live = [target for target in targets if is_live_obsidian_page(target)]
    if len(live) == 1:
        return live[0]
    if live:
        problem = f"Found {len(live)} live Obsidian pages, expected one."
        listed, heading = live, "Candidates"
        fix = "Force-stop and reopen Obsidian"
    else:
        problem = "No live Obsidian page among the app's WebViews."
        listed, heading = targets, "CDP targets"
        fix = "Bring Obsidian to the foreground and wait for it to load"
    listing = "\n".join(f"  {describe_target(target)}" for target in listed)
    raise DeviceError(
        f"{problem}\n{heading}:\n{listing or '  (none)'}\n"
        f"{fix}, then check with `omd android pages`."
    )


def discover_page_ws(
    port: int, timeout: float | None = None, bundle: str = DEFAULT_BUNDLE
) -> tuple[str, str]:
    page = select_page(cdp_targets(port, timeout), bundle)
    return page["webSocketDebuggerUrl"], page["url"]


# ---------- shared CDP eval ----------
@contextlib.asynccontextmanager
async def _cdp_connect(ws_url: str, open_timeout: float | None = None):
    from websockets.asyncio.client import connect
    from websockets.exceptions import WebSocketException

    try:
        # Same loopback port as cdp_targets: never via a proxy.
        async with connect(
            ws_url,
            max_size=None,
            open_timeout=timeout_seconds(open_timeout),
            proxy=None,
        ) as ws:
            yield ws
    except WebSocketException as exc:
        raise DeviceError(
            f"Obsidian closed the connection ({exc}). It crashed, was closed or "
            "reloaded; `adb logcat -d` shows which."
        ) from exc


async def ev(
    port: int,
    expr: str,
    *,
    eval_timeout: float | None = None,
    await_promise: bool = True,
    bundle: str = DEFAULT_BUNDLE,
) -> Any:
    deadline = Deadline(eval_timeout)
    ws_url, _url = discover_page_ws(port, deadline.remaining(), bundle)
    async with _cdp_connect(ws_url, deadline.remaining()) as ws:
        return await _evaluate(ws, expr, deadline, await_promise)


async def _evaluate(
    ws: Any,
    expr: str,
    deadline: Deadline,
    await_promise: bool,
    events: list[dict[str, Any]] | None = None,
) -> Any:
    try:
        with waiting("the JavaScript to finish"):
            async with asyncio.timeout(deadline.remaining()):
                if events is not None:
                    await ws.send(json.dumps({"id": 1, "method": "Runtime.enable"}))
                    await _receive(ws, 1, events)
                request_id = 1 if events is None else 2
                await ws.send(
                    json.dumps(
                        {
                            "id": request_id,
                            "method": "Runtime.evaluate",
                            "params": {
                                "expression": expr,
                                "returnByValue": True,
                                "awaitPromise": await_promise,
                                "allowUnsafeEvalBlockedByCSP": True,
                                "userGesture": True,
                            },
                        }
                    )
                )
                result = await _receive(ws, request_id, events)
    except TimeoutError as exc:
        if deadline.seconds is None:
            raise
        raise TimeoutError(
            f"eval timed out after {deadline.seconds}s: {expr[:120]}"
        ) from exc
    if "exceptionDetails" in result:
        exc = result["exceptionDetails"]
        raise RuntimeError(
            exc.get("exception", {}).get("description") or json.dumps(exc)
        )
    return result.get("result", {}).get("value")


async def _receive(
    ws: Any, request_id: int | None, events: list[dict[str, Any]] | None
) -> dict[str, Any]:
    """Collect events until a reply arrives, or until the caller's deadline."""
    while True:
        response = json.loads(await ws.recv())
        if events is not None and response.get("method") == "Runtime.consoleAPICalled":
            events.append(
                format_cdp_console_event(response.get("params") or {}, utc_now_iso())
            )
        if request_id is not None and response.get("id") == request_id:
            if "error" in response:
                raise RuntimeError(f"CDP error: {response['error'].get('message')}")
            return response.get("result", {})
        # Buffered frames can complete recv() synchronously. Let the deadline fire.
        await asyncio.sleep(0)


CDP_LEVELS = {
    "log": "log",
    "info": "info",
    "warning": "warning",
    "error": "error",
    "debug": "debug",
    "assert": "error",
    "trace": "debug",
}


def format_cdp_console_event(
    params: dict[str, Any], received_at: str
) -> dict[str, Any]:
    """One Runtime.consoleAPICalled event in the same shape as iOS console events."""
    from .console_fmt import render_arg_text, render_remote_object

    args = [render_remote_object(arg) for arg in params.get("args") or []]
    event: dict[str, Any] = {
        "event": "console",
        "level": CDP_LEVELS.get(params.get("type"), "log"),
        "source": "console-api",
        "receivedAt": received_at,
        "args": args,
        "text": " ".join(render_arg_text(arg) for arg in args),
    }
    if params.get("timestamp") is not None:
        event["deviceTimestamp"] = params["timestamp"]
    return event


async def capture_console_events(
    port: int, seconds: float, bundle: str = DEFAULT_BUNDLE
) -> list[dict[str, Any]]:
    """Collect Runtime.consoleAPICalled events for a fixed window (omd logs analog)."""
    events: list[dict[str, Any]] = []
    ws_url, _url = discover_page_ws(port, bundle=bundle)
    async with _cdp_connect(ws_url) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Runtime.enable"}))
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                await _receive(ws, 1, events)
                await _receive(ws, None, events)
    return events


async def ev_with_console(
    port: int,
    expr: str,
    *,
    eval_timeout: float | None = None,
    drain_seconds: float = 1.0,
    events: list[dict[str, Any]] | None = None,
    bundle: str = DEFAULT_BUNDLE,
) -> tuple[Any, list[dict[str, Any]]]:
    """Evaluate JS while capturing console output on the SAME CDP socket.

    Unlike ``ev()``, the websocket stays open with Runtime events enabled, so
    every ``Runtime.consoleAPICalled`` fired during (and briefly after, per
    ``drain_seconds``) the evaluation is collected alongside the result -
    probe execution under log capture without a second contending client.

    Pass ``events`` to keep everything captured up to the point an evaluation
    throws or times out - that failure evidence would otherwise be lost with
    the raised exception.
    """
    events = events if events is not None else []
    deadline = Deadline(eval_timeout)
    ws_url, _url = discover_page_ws(port, deadline.remaining(), bundle)
    async with _cdp_connect(ws_url, deadline.remaining()) as ws:
        value = await _evaluate(ws, expr, deadline, True, events)
        if drain_seconds:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(drain_seconds):
                    await _receive(ws, None, events)
    return value, events


class AndroidPage:
    """The WebView's CDP page behind a forwarded port; every call reconnects."""

    def __init__(self, port: int, bundle: str = DEFAULT_BUNDLE):
        self.port = port
        self.bundle = bundle

    def describe(self) -> dict[str, Any]:
        return {}

    async def eval(
        self,
        expr: str,
        *,
        eval_timeout: float | None = None,
        await_promise: bool = True,
    ) -> Any:
        return await ev(
            self.port,
            expr,
            eval_timeout=eval_timeout,
            await_promise=await_promise,
            bundle=self.bundle,
        )

    async def probe(
        self, expr: str, *, eval_timeout: float | None, console: list[dict[str, Any]]
    ) -> Any:
        value, _events = await ev_with_console(
            self.port,
            expr,
            eval_timeout=eval_timeout,
            events=console,
            bundle=self.bundle,
        )
        return value

    async def capture(self, seconds: float) -> list[dict[str, Any]]:
        return await capture_console_events(self.port, seconds, self.bundle)


@contextlib.contextmanager
def _writing(path: Path) -> Generator[None]:
    try:
        yield
    except OSError as exc:
        raise OmdError(
            f"Cannot write {path}: {exc.strerror}. Choose another path."
        ) from exc


@dataclass(frozen=True)
class Shown:
    """What Android has on screen; equal to another only if nothing moved between."""

    focus: str
    packages: frozenset[str]
    # Goes up each time Android lays out windows.
    layouts: tuple[str, ...]


def parse_shown(output: str) -> Shown:
    """Read the output of ``SHOWN_COMMAND``."""
    lines = output.splitlines()
    focus = [line.strip() for line in lines if "mCurrentFocus=" in line]
    packages, display = set(), None
    for line in lines:
        if on := re.search(r"mDisplayId=(\d+) .*mSession=", line):
            display = on[1]
        # screencap captures display 0; others may show anything.
        elif display == "0" and (owner := re.search(r"\bpackage=(\S+)", line)):
            packages.add(owner[1])
    return Shown(
        # An unused display reports no focus.
        focus="\n".join(line for line in focus if not line.endswith("=null")),
        packages=frozenset(packages),
        layouts=tuple(re.findall(r"mLayoutSeq=(\d+)", output)),
    )


def parse_capture(output: bytes) -> tuple[Shown, tuple[int, int, bytes], Shown]:
    """Read the output of ``CAPTURE_COMMAND``: before, the frame, after."""
    before, _, rest = output.partition(FRAME_MARK)
    unzip = zlib.decompressobj(wbits=31)  # gzip
    try:
        frame = parse_screencap(unzip.decompress(rest))
    except zlib.error:
        frame = parse_screencap(b"")
    after = unzip.unused_data
    return parse_shown(before.decode()), frame, parse_shown(after.decode())


# ---------- the device ----------
class AndroidDevice:
    """One adb serial: CDP for the page, adb shell/push for vault files."""

    platform = "android"
    wait_hint = UNSTICK_HINT

    def __init__(
        self,
        serial: str,
        bundle: str,
        *,
        port: int | None = None,
        vault_root: str = prov.ANDROID_DEFAULT_ROOT,
        disposable: bool = False,
    ):
        self.serial = serial
        # omd created this device and will erase it, so it may tap the screen.
        self.disposable = disposable
        self.bundle = bundle
        self.requested_port = port
        self.vault_root = vault_root
        self.port: int | None = None
        self.pid: int | None = None
        self.socket = ""

    def run_adb(
        self, args: list[str], *, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        return run_adb(["-s", self.serial, *args], check=check)

    def adb_bytes(self, command: list[str]) -> bytes:
        """Raw stdout of ``adb exec-out``, which never rewrites line endings."""
        args = ["-s", self.serial, "exec-out", *command]
        timeout = timeout_seconds()
        with _adb_errors(args):
            return subprocess.run(
                [adb_bin(), *args], check=True, capture_output=True, timeout=timeout
            ).stdout

    def adb_out(self, args: list[str], *, check: bool = True) -> str:
        return self.run_adb(args, check=check).stdout.strip()

    def _app_pids(self) -> list[str]:
        pidof = self.run_adb(["shell", "pidof", shlex.quote(self.bundle)], check=False)
        problem = pidof.stderr.strip()
        # Only a plain exit 1 is pidof's own "no match". When the device drops out
        # meanwhile, adb exits 255, often without a word.
        if pidof.returncode and (pidof.returncode != 1 or problem):
            # A phone may come back; an emulator whose own port closed cannot.
            emulator = re.fullmatch(r"emulator-(\d+)", self.serial)
            gone = emulator and not is_listening(int(emulator[1]))
            raise (OmdError if gone else DeviceError)(
                f"Could not check on {self.serial} whether {self.bundle} is running: "
                f"{problem or f'adb stopped with exit code {pidof.returncode}'}"
            )
        return pidof.stdout.split()

    def discover_socket(self) -> tuple[str, int]:
        """Find the app WebView's devtools unix socket and its pid.

        Prefer the socket whose pid matches the running app (from /proc/net/unix);
        fall back to constructing the name from ``pidof`` when the socket table is
        unreadable (some devices restrict it).
        """
        pids = self._app_pids()
        if not pids:
            raise DeviceError(
                f"{self.bundle} is not running on {self.serial}. Launch Obsidian, then retry.\n"
                f"(adb -s {self.serial} shell am start -n {self.bundle}/.MainActivity)"
            )

        # Some devices restrict /proc/net/unix; tolerate a non-zero exit and fall
        # back to the pidof-constructed socket name below instead of aborting.
        unix_table = self.adb_out(["shell", "cat", "/proc/net/unix"], check=False)
        sockets = unix_socket_names(unix_table)
        for pid in pids:
            name = f"webview_devtools_remote_{pid}"
            if name in sockets:
                return name, int(pid)
        if unix_table:
            raise DeviceError(
                f"No WebView socket for {self.bundle} (PID {' '.join(pids)}). "
                "Obsidian may still be opening; retry in a few seconds."
            )
        # /proc/net/unix unreadable: assume the first app pid owns the socket.
        return f"webview_devtools_remote_{pids[0]}", int(pids[0])

    @contextlib.asynccontextmanager
    async def connect(self):
        """Forward the WebView socket to a local port (ephemeral unless --port)."""
        socket, pid = self.discover_socket()
        output = self.adb_out(forward_command(self.requested_port or 0, socket))
        try:
            port = self.requested_port or int(output.splitlines()[-1])
        except (ValueError, IndexError) as exc:
            raise DeviceError(
                f"adb did not report the forwarded CDP port: {output!r}"
            ) from exc
        self.port, self.pid, self.socket = port, pid, socket
        try:
            yield {"serial": self.serial, "pid": pid, "cdpPort": port}
        finally:
            self.port = self.pid = None
            self.run_adb(forward_remove_command(port), check=False)

    def _check_connection(self) -> None:
        """Refuse an Obsidian that is gone, and repair a forward that is."""
        assert self.port is not None
        # The forward leads to this process only, so once it is gone no wait helps.
        if str(self.pid) not in self._app_pids():
            raise OmdError(
                f"Obsidian stopped running on {self.serial}. If a plugin crashed it, "
                + (
                    # The emulator is erased by the time anyone reads this.
                    "Android's log shows why; omd saves it when a run fails."
                    if self.disposable
                    else f"Android's log shows why:\n  adb -s {self.serial} logcat -d"
                )
            )
        # adb drops the forward when the device reconnects. Repeating it is harmless.
        self.run_adb(forward_command(self.port, self.socket))

    @contextlib.asynccontextmanager
    async def page(self, *, console: bool = False):
        self._check_connection()
        # Each CDP call carries its own Runtime events, so `console` needs no setup.
        assert self.port is not None, "AndroidDevice.page() needs an active connect()"
        yield AndroidPage(self.port, self.bundle)

    def vault_identity(self, name: str | None, path: str | None) -> dict[str, Any]:
        return {"vaultName": name, "selectedVaultPath": path}

    def vault_dir(self, vault_name: str) -> str:
        return android_vault_dir(self.vault_root, vault_name)

    def open_path(self, identity: dict[str, Any], vault_name: str) -> str:
        return self.vault_dir(vault_name)

    def vault_may_be_open(self, identity: dict[str, Any], vault_name: str) -> bool:
        return prov.android_vault_matches(
            identity.get("vaultName"),
            identity.get("selectedVaultPath"),
            vault_name,
            self.vault_dir(vault_name),
        )

    async def grant_vault_access(self) -> dict[str, Any]:
        """Allow Obsidian to open vaults in shared storage, reporting what changed.

        Android 11+ gates /storage/emulated/0 behind All files access. Without it
        Obsidian ignores the selected vault and stays on onboarding or the vault
        chooser. Older Android has no such app-op; that reports "unavailable".
        """
        mode = self.adb_out(
            ["shell", "appops", "get", "--uid", self.bundle, ALL_FILES_ACCESS_OP],
            check=False,
        )
        if f"{ALL_FILES_ACCESS_OP}: allow" in mode:
            return {"allFilesAccess": "already-granted"}
        granted = self.run_adb(
            [
                "shell",
                "appops",
                "set",
                "--uid",
                self.bundle,
                ALL_FILES_ACCESS_OP,
                "allow",
            ],
            check=False,
        )
        return {
            "allFilesAccess": "granted" if granted.returncode == 0 else "unavailable"
        }

    def canonical_vault_path(self, path: str) -> str:
        """Resolve device aliases such as /sdcard using the device's filesystem."""
        path = normalize_android_path(path)
        return normalize_android_path(
            self.adb_out(["shell", "realpath", shlex.quote(path)])
        )

    def existing_vault_files(self, vault_path: str) -> set[str]:
        """Relpaths (POSIX, vault-relative) of files already present under the vault.

        ``find`` exits non-zero when the vault does not exist yet; that is the normal
        first-provision case, so tolerate it and report an empty set.
        """
        listing = self.adb_out(
            ["shell", "find", shlex.quote(vault_path), "-type", "f"], check=False
        )
        relpaths: set[str] = set()
        for line in listing.splitlines():
            line = line.strip()
            if line.startswith(vault_path + "/"):
                relpaths.add(line[len(vault_path) + 1 :])
        return relpaths

    def write_device_file(self, device_path: str, content: bytes) -> None:
        """Write bytes to an on-device path, creating parent dirs, via a temp + adb push."""
        import tempfile

        self.adb_out(
            ["shell", "mkdir", "-p", shlex.quote(posixpath.dirname(device_path))]
        )
        with tempfile.NamedTemporaryFile() as tmp:
            tmp.write(content)
            tmp.flush()
            self.run_adb(["push", tmp.name, device_path])

    def push_plugin_files(
        self, plugin_dir: str, files: dict[str, str]
    ) -> dict[str, dict[str, Any]]:
        """Push plugin artifacts, then compare size and hash on the device."""
        self.adb_out(["shell", "mkdir", "-p", shlex.quote(plugin_dir)])
        pushed = {}
        for name, path in files.items():
            remote = f"{plugin_dir}/{name}"
            local = Path(path).read_bytes()
            self.run_adb(["push", str(path), remote])
            size = int(self.adb_out(["shell", "stat", "-c", "%s", shlex.quote(remote)]))
            digest = self.adb_out(["shell", "sha256sum", shlex.quote(remote)])
            sha256, want = digest.split()[0], hashlib.sha256(local).hexdigest()
            pushed[name] = {
                "bytes": size,
                "wantBytes": len(local),
                "sha256": sha256,
                "wantSha256": want,
                "ok": size == len(local) and sha256 == want,
            }
        return pushed

    # ---------- the screen ----------
    def _shown(self) -> Shown:
        return parse_shown(self.adb_out(["shell", SHOWN_COMMAND], check=False))

    def _dialog_about_another_app(self, focus: str) -> re.Match[str] | None:
        """Android's crash or hang dialog, unless it is about Obsidian: a finding."""
        dialog = APP_DIALOG.search(focus)
        about = dialog[2].split(":")[0] if dialog else self.bundle
        return dialog if about != self.bundle else None

    def _close_dialog(self, dialog: re.Match[str]) -> None:
        """Tap Wait for an app that hangs, or Close app for one that crashed.

        A busy machine can make Android's own apps do either after a cold boot.
        Only for a disposable device: omd never taps on a person's own.
        """
        layout = self.adb_out(
            ["exec-out", "uiautomator", "dump", "/dev/tty"], check=False
        )
        name = "aerr_wait" if dialog[1] == "Not Responding" else "aerr_close"
        button = re.search(
            rf'resource-id="android:id/{name}"[^>]*'
            r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
            layout,
        )
        # The dialog can close by itself; never tap whatever is behind it.
        if button and dialog[0] in self._shown().focus:
            left, top, right, bottom = map(int, button.groups())
            x, y = (left + right) // 2, (top + bottom) // 2
            self.run_adb(["shell", "input", "tap", str(x), str(y)])

    def _in_the_way(self, shown: Shown) -> str | None:
        """None when Obsidian is the only app on screen, else what is in the way.

        The focus alone is not enough: it moves to Obsidian when a switch starts,
        while the app before it is still sliding away.
        """
        if dialog := self._dialog_about_another_app(shown.focus):
            if self.disposable:
                self._close_dialog(dialog)
                return shown.focus
            return f'the dialog "{dialog[0]}" (answer it on the device)'
        windows = shown.focus.splitlines()
        if not windows or any(f" {self.bundle}/" not in line for line in windows):
            return shown.focus or "no focused window"
        if shown.packages != {self.bundle}:
            others = ", ".join(sorted(shown.packages - {self.bundle})) or "no app"
            return f"{others} next to Obsidian"
        return None

    def wait_until_on_screen(self) -> None:
        self._until(lambda: self._in_the_way(self._shown()))

    def screenshot(self, path: Path) -> dict[str, Any]:
        """Save the screen as a PNG while Obsidian is the only app on it.

        Android captures the whole display, so its bars, the keyboard and
        notifications are in the picture too.
        """
        with _writing(path):
            path.parent.mkdir(parents=True, exist_ok=True)
        width, height, pixels = self._until(self._rendered_frame)
        with _writing(path):
            path.write_bytes(encode_png(width, height, pixels))
        return {"path": str(path), "width": width, "height": height}

    def _rendered_frame(self) -> tuple[int, int, bytes] | str:
        """A frame worth keeping, or what is wrong with the one captured."""
        before, frame, after = parse_capture(self.adb_bytes([CAPTURE_COMMAND]))
        # Another app's pixels go no further than this. A switch away and back can
        # fit inside one capture, and then only the layout count gives it away.
        if problem := self._in_the_way(before) or self._in_the_way(after):
            return problem
        if before != after:
            return "windows that keep changing"
        return "a blank frame" if is_blank_frame(*frame) else frame

    def _until(self, attempt: Callable[[], Any]) -> Any:
        """The first result of ``attempt`` that is not a reason to try again."""
        deadline = Deadline()
        result: Any = "nothing yet"
        with waiting(
            lambda: f"Obsidian to be alone on screen (it has {result})", UNSTICK_HINT
        ):
            while isinstance(result := attempt(), str):
                if deadline.expired():
                    raise DeviceError(
                        f"Obsidian was not alone on screen on {self.serial} within "
                        f"{deadline.seconds}s; the screen has {result}.\n"
                        + (
                            "The machine may be overloaded; retry when it is less busy."
                            if self.disposable
                            else "Unlock the device and open Obsidian, then retry:\n"
                            f"  adb -s {self.serial} shell am start "
                            f"-n {self.bundle}/.MainActivity"
                        )
                    )
                time.sleep(deadline.delay(0.5))
        return result

    async def provision_vault(
        self,
        vault_name: str,
        plugin: str | None,
        files: dict[str, str] | None,
        data_seed: bytes | None,
    ) -> dict[str, Any]:
        """Skeleton + plugin artifacts over adb; the artifacts are hash-verified."""
        vault_path = self.vault_dir(vault_name)
        skeleton = prov.vault_skeleton(plugin, data_seed)
        existing = self.existing_vault_files(vault_path)
        to_write = prov.plan_writes(skeleton, existing)
        for entry in to_write:
            self.write_device_file(f"{vault_path}/{entry.relpath}", entry.content)

        plugin_report: dict[str, Any] | None = None
        if files and plugin is not None:
            plugin_dir = f"{vault_path}/.obsidian/plugins/{plugin}"
            plugin_report = {
                "pluginDir": plugin_dir,
                "files": sorted(files),
                "pushed": self.push_plugin_files(plugin_dir, files),
            }
        return {
            "vaultPath": vault_path,
            "wrote": [entry.relpath for entry in to_write],
            "skipped": sorted(existing - {entry.relpath for entry in to_write}),
            "plugin": plugin_report,
        }

    async def remove_vault(self, vault_name: str) -> tuple[bool, list[str]]:
        vault_path = shlex.quote(self.vault_dir(vault_name))
        if not self.adb_out(["shell", "ls", "-d", vault_path], check=False):
            return False, []
        self.run_adb(["shell", "rm", "-rf", vault_path])
        return True, []


# ---------- commands ----------
async def cmd_pages(device: AndroidDevice, args: argparse.Namespace) -> int:
    async with device.connect() as evidence:
        targets = cdp_targets(evidence["cdpPort"])
    selected = None
    try:
        selected = select_page(targets, device.bundle)
    except DeviceError as exc:
        # The full listing follows; every other command would stop here.
        print(str(exc).splitlines()[0], file=sys.stderr)
    if args.json:
        print_json([{**target, "selected": target is selected} for target in targets])
    else:
        for target in targets:
            print("*" if target is selected else " ", describe_target(target))
    return 0


async def cmd_diagnose(device: AndroidDevice, args: argparse.Namespace) -> int:
    async def runtime(page: Any, _identity: dict[str, Any]) -> dict[str, Any]:
        return await read_runtime_state(page, args.plugin)

    async with device.connect() as evidence:
        state = await in_vault(device, runtime)
        page = select_page(cdp_targets(evidence["cdpPort"]), device.bundle)
    selected = {"url": page["url"], "title": page.get("title"), **page_metadata(page)}
    print_json({**evidence, "page": selected, "runtime": state})
    if not state.get("vaultOpen"):
        print(NO_VAULT_MESSAGE, file=sys.stderr)
    return 0


async def cmd_deploy(device: AndroidDevice, args: argparse.Namespace) -> int:
    validate_segment(args.plugin, "Plugin ID")
    files = resolve_plugin_files(args)
    vault_path = normalize_android_path(args.vault_path)
    vault_name = posixpath.basename(vault_path)
    guard_real_vault(
        vault_name, args, "deploy", reason="Android deploy has no backup/restore path"
    )

    async def deploy(page: Any, identity: dict[str, Any]) -> dict[str, Any]:
        state_before = await read_runtime_state(page, args.plugin)
        open_name = identity["vaultName"]
        open_path = state_before.get("vaultBasePath")
        if (
            open_name != vault_name
            or not open_path
            or device.canonical_vault_path(open_path)
            != device.canonical_vault_path(vault_path)
        ):
            raise OmdError(
                "Refusing to deploy: the open Android vault differs from --vault-path.\n"
                f"--vault-path: {vault_path!r}\nOpen Obsidian vault: {open_name!r} ({open_path!r})\n"
                "Open the target vault in Obsidian Android, then rerun deploy."
            )
        target = f"{vault_path}/.obsidian/plugins/{args.plugin}"
        pushed = device.push_plugin_files(target, files)
        require_verified(pushed)
        return {
            "deployTarget": target,
            "pushed": pushed,
            "enable": await reload_plugin(page, args.plugin),
            "runtimeAfter": await read_runtime_state(page, args.plugin),
        }

    async with device.connect():
        report = await in_vault(device, deploy)
    print_json(report)
    instantiated = (report["runtimeAfter"].get("plugin") or {}).get("instantiated")
    return 0 if instantiated else 2


async def cmd_logs(device: AndroidDevice, args: argparse.Namespace) -> int:
    device.run_adb(["logcat", "-c"], check=False)
    if not args.json:
        print(
            f"-- streaming Android logcat (Obsidian/WebView/crash lines) for {args.seconds}s --"
        )
    process = await asyncio.create_subprocess_exec(
        adb_bin(),
        "-s",
        device.serial,
        "logcat",
        "-v",
        "time",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    assert process.stdout is not None  # stdout=PIPE
    tokens = ("obsidian", "webview", "chromium", "fatal", "crash")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + args.seconds
    try:
        while (remaining := deadline - loop.time()) > 0:
            try:
                raw = await asyncio.wait_for(process.stdout.readline(), remaining)
            except TimeoutError:
                break
            if not raw:
                break
            line = raw.decode(errors="replace").rstrip("\r\n")
            if any(token in line.lower() for token in tokens):
                if args.json:
                    line = json.dumps(
                        {"event": "logcat", "line": line}, ensure_ascii=False
                    )
                print(line, flush=True)
    finally:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 5)
            except TimeoutError:
                process.kill()
    return 0


async def cmd_screenshot(device: AndroidDevice, args: argparse.Namespace) -> int:
    print_json(device.screenshot(user_path(args.file)))
    return 0


async def cmd_verify(
    device: AndroidDevice,
    args: argparse.Namespace,
    evidence: dict[str, Any] | None = None,
) -> int:
    from .verify import run_verify

    if not args.screenshot_dir:
        return await run_verify(device, args, evidence=evidence)
    directory = user_path(args.screenshot_dir)
    with _writing(directory):
        directory.mkdir(parents=True, exist_ok=True)
    # Numbered so the files sort in the order they were taken.
    count = itertools.count(1)
    return await run_verify(
        device,
        args,
        evidence=evidence,
        screenshot=lambda label: device.screenshot(
            directory / f"{next(count):02}-{label}.png"
        ),
    )


# ---------- dispatch ----------
_COMMANDS = {
    "pages": cmd_pages,
    "eval": cmd_eval,
    "diagnose": cmd_diagnose,
    "reload": cmd_reload,
    "deploy": cmd_deploy,
    "provision": cmd_provision,
    "verify": cmd_verify,
    "logs": cmd_logs,
    "screenshot": cmd_screenshot,
}


def _check_ephemeral_flags(args: argparse.Namespace) -> None:
    if args.ephemeral:
        clash = [
            flag
            for flag, given in (
                ("--device", args.device),
                ("--keep-vault", args.keep_vault),
                ("--cleanup", args.cleanup),
            )
            if given
        ]
        if clash:
            raise OmdError(
                f"--ephemeral boots its own emulator and erases it afterwards, so "
                f"{' and '.join(clash)} cannot apply. Drop one or the other."
            )
        # The whole device goes away; there is no vault to return to.
        args.keep_vault = True
    elif args.sdk or args.apk:
        raise OmdError("--sdk and --apk only apply together with --ephemeral.")


def dispatch(args: argparse.Namespace) -> int:
    if args.cmd == "setup":
        from .android_setup import setup_from_args

        # Setup owns blocking subprocesses and its own short CDP event loops.
        # Running it directly also lets KeyboardInterrupt reach its emulator
        # cleanup path instead of marooning work in an executor thread.
        return setup_from_args(args)
    if args.cmd == "doctor":
        from .android_sdk import doctor

        return doctor(args)
    if args.cmd == "emulator":
        from .android_emulator import cmd_emulator

        return cmd_emulator(args)
    if args.cmd == "verify":
        _check_ephemeral_flags(args)
        if args.ephemeral:
            from .android_emulator import ThrowawayAndroid

            device = ThrowawayAndroid(args)
            evidence = {"emulator": device.report}
            return asyncio.run(cmd_verify(device, args, evidence))
    device = open_device(args)
    return asyncio.run(_COMMANDS[args.cmd](device, args))
