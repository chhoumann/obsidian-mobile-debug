"""Android transport: drive Obsidian's Chromium WebView over Chrome DevTools.

Android's WebView speaks standard CDP (unlike iOS's WIP), so once the app's
``webview_devtools_remote_<pid>`` unix socket is forwarded to a localhost TCP
port, ``Runtime.evaluate`` does everything. This module owns:

- socket auto-discovery (``adb shell cat /proc/net/unix``, falling back to
  ``pidof`` to construct the name),
- automatic ``adb forward`` setup and teardown (configurable local port),
- ONE shared CDP ``ev()`` (awaitPromise) used by every subcommand.

adb is invoked as a subprocess; websockets is imported lazily. Neither is
touched during argument parsing, so ``--help`` works without a device. Broad
``except`` blocks re-raise ``SystemExit`` with a concrete next step on purpose:
adb/CDP errors are opaque and the hint is the value.

Android has no backup/restore path (adb push is not snapshot-verified), so
``deploy`` targets a disposable scratch vault and requires --confirm-real-vault.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import posixpath
import shlex
import subprocess
import sys
import time
from datetime import UTC
from pathlib import Path
from typing import Any

from .provision import SAFE_VAULT_TOKENS, looks_like_test_vault, validate_segment

# Obsidian defines the `app` global only once a vault is open. Without it the
# page is either still starting or has settled on onboarding / the vault
# chooser, which are the only states that prove no vault is open.
VAULT_STATE_JS = """(() => {
    if (window.app) return {settled: true, name: window.app.vault?.getName?.() ?? null};
    const screen = document.querySelector(".mobile-onboarding-screen, .mobile-vault-chooser-screen");
    return {settled: Boolean(screen), name: null};
})()"""
NO_VAULT_MESSAGE = (
    "Obsidian has no vault open (onboarding or vault chooser). "
    "`omd android provision --open` creates and opens a scratch vault."
)
ALL_FILES_ACCESS_OP = "MANAGE_EXTERNAL_STORAGE"
VAULT_SWITCH_TIMEOUT = 90.0
RECONNECT_POLL_SECONDS = 2.0


# ---------- pure helpers (no device, safe to import/unit-test) ----------
def js(value: str) -> str:
    return json.dumps(value)


def adb_bin() -> str:
    if configured := os.environ.get("ADB"):
        return configured
    if sdk_root := os.environ.get("ANDROID_SDK_ROOT"):
        candidate = Path(sdk_root).expanduser() / "platform-tools" / "adb"
        if candidate.is_file():
            return str(candidate)
    cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    candidate = (
        cache / "obsidian-mobile-debug" / "android-sdk" / "platform-tools" / "adb"
    )
    return str(candidate) if candidate.is_file() else "adb"


def forward_command(port: int, socket: str) -> list[str]:
    return ["forward", f"tcp:{port}", f"localabstract:{socket}"]


def forward_remove_command(port: int) -> list[str]:
    return ["forward", "--remove", f"tcp:{port}"]


def normalize_android_path(path: str) -> str:
    normalized = posixpath.normpath(path.strip())
    if not normalized.startswith("/"):
        raise SystemExit(f"Android vault path must be absolute: {path!r}")
    return normalized


def guard_real_vault(vault_name: str, args: argparse.Namespace, operation: str) -> None:
    if getattr(args, "confirm_real_vault", False):
        return
    if looks_like_test_vault(vault_name, getattr(args, "test_vault", None)):
        return
    raise SystemExit(
        f"Refusing to {operation} against vault {vault_name!r}: it does not look like a test "
        f"vault (name contains none of {SAFE_VAULT_TOKENS}). Android deploy has no backup/restore "
        f"path.\nRe-run with --confirm-real-vault to proceed, or --test-vault {vault_name!r} to "
        f"whitelist this name."
    )


# ---------- adb ----------
def run_adb(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            [adb_bin(), *args],
            check=check,
            text=True,
            capture_output=True,
        )
    except FileNotFoundError as exc:
        raise SystemExit(
            f"adb not found ({adb_bin()!r}). Install Android platform-tools and/or set the ADB "
            "environment variable to its path."
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise SystemExit(
            f"adb {' '.join(args)} failed: {exc.stderr.strip() or exc}"
        ) from exc


def adb_out(args: list[str], *, check: bool = True) -> str:
    return run_adb(args, check=check).stdout.strip()


def discover_socket(package: str) -> tuple[str, int]:
    """Find the app WebView's devtools unix socket and its pid.

    Prefer the socket whose pid matches the running app (from /proc/net/unix);
    fall back to constructing the name from ``pidof`` when the socket table is
    unreadable (some devices restrict it).
    """
    pids = adb_out(["shell", "pidof", shlex.quote(package)]).split()
    if not pids:
        raise SystemExit(
            f"{package} is not running on the device. Launch Obsidian, then retry.\n"
            f"(adb shell am start -n {package}/.MainActivity)"
        )

    # Some devices restrict /proc/net/unix; tolerate a non-zero exit and fall
    # back to the pidof-constructed socket name below instead of aborting.
    unix_table = adb_out(["shell", "cat", "/proc/net/unix"], check=False)
    sockets = {word.removeprefix("@") for word in unix_table.split()}
    for pid in pids:
        name = f"webview_devtools_remote_{pid}"
        if name in sockets:
            return name, int(pid)
    if unix_table:
        raise SystemExit(f"No WebView socket for {package} (PID {' '.join(pids)}).")
    # /proc/net/unix unreadable: assume the first app pid owns the socket.
    return f"webview_devtools_remote_{pids[0]}", int(pids[0])


@contextlib.contextmanager
def cdp_forward(port: int, package: str):
    socket, pid = discover_socket(package)
    run_adb(forward_command(port, socket))
    try:
        yield pid
    finally:
        run_adb(forward_remove_command(port), check=False)


def cdp_targets(port: int) -> list[dict[str, Any]]:
    import urllib.request

    # CDP is an adb-forwarded loopback port, never reachable via a proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        return json.load(opener.open(f"http://localhost:{port}/json", timeout=10))
    except Exception as exc:
        raise SystemExit(
            f"Could not read the CDP target list on localhost:{port}: {exc}\n"
            "Is the WebView still alive? Re-run after confirming Obsidian is foregrounded."
        ) from exc


def discover_page_ws(port: int) -> tuple[str, str]:
    targets = cdp_targets(port)
    pages = [target for target in targets if target.get("type") == "page"]
    if not pages:
        raise SystemExit(
            f"No CDP 'page' target found. Targets: {[t.get('type') for t in targets]}"
        )
    return pages[0]["webSocketDebuggerUrl"], pages[0].get("url", "")


# ---------- shared CDP eval ----------
def _cdp_connect(ws_url: str) -> Any:
    from websockets.asyncio.client import connect

    # Same loopback port as cdp_targets: never via a proxy.
    return connect(ws_url, max_size=None, open_timeout=20, proxy=None)


async def ev(
    port: int, expr: str, *, eval_timeout: float = 120.0, await_promise: bool = True
) -> Any:
    ws_url, _url = discover_page_ws(port)
    async with _cdp_connect(ws_url) as ws:
        return await _evaluate(ws, expr, eval_timeout, await_promise)


async def _evaluate(
    ws: Any,
    expr: str,
    eval_timeout: float,
    await_promise: bool,
    events: list[dict[str, Any]] | None = None,
) -> Any:
    try:
        async with asyncio.timeout(eval_timeout):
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
        raise TimeoutError(
            f"eval timed out after {eval_timeout}s: {expr[:120]}"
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
                format_cdp_console_event(response.get("params") or {}, _utc_now_iso())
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


def _utc_now_iso() -> str:
    from datetime import datetime

    return datetime.now(UTC).isoformat(timespec="milliseconds")


async def capture_console_events(port: int, seconds: float) -> list[dict[str, Any]]:
    """Collect Runtime.consoleAPICalled events for a fixed window (omd logs analog)."""
    events: list[dict[str, Any]] = []
    ws_url, _url = discover_page_ws(port)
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
    eval_timeout: float = 120.0,
    drain_seconds: float = 1.0,
    events: list[dict[str, Any]] | None = None,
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
    ws_url, _url = discover_page_ws(port)
    async with _cdp_connect(ws_url) as ws:
        value = await _evaluate(ws, expr, eval_timeout, True, events)
        if drain_seconds:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(drain_seconds):
                    await _receive(ws, None, events)
    return value, events


def _transient_cdp_errors() -> tuple[type[BaseException], ...]:
    """What a CDP read raises while Obsidian reloads; worth retrying."""
    from websockets.exceptions import WebSocketException

    return (
        SystemExit,
        TimeoutError,
        RuntimeError,
        OSError,
        ConnectionError,
        WebSocketException,
    )


async def read_vault_name(port: int) -> str | None:
    """Name of the open vault, or None once Obsidian settles with no vault open."""
    deadline = time.monotonic() + VAULT_SWITCH_TIMEOUT
    last = "no response"
    while time.monotonic() < deadline:
        try:
            state = await ev(port, VAULT_STATE_JS, eval_timeout=10)
            if state["settled"]:
                return state["name"]
            last = "Obsidian is still starting"
        except _transient_cdp_errors() as exc:
            last = str(exc).split("\n")[0]
        await asyncio.sleep(RECONNECT_POLL_SECONDS)
    raise SystemExit(
        f"Obsidian did not finish starting within {VAULT_SWITCH_TIMEOUT:.0f}s ({last})."
    )


async def read_runtime_state(port: int, plugin: str | None) -> dict[str, Any]:
    await read_vault_name(port)
    plugin_expr = (
        "null"
        if not plugin
        else f"""(() => {{
        const id = {js(plugin)};
        const p = app?.plugins?.plugins?.[id];
        return {{
            id,
            manifestKnown: app?.plugins?.manifests?.[id] ?? null,
            enabled: Array.from(app?.plugins?.enabledPlugins ?? []).includes(id),
            instantiated: Boolean(p),
            loadedVersion: p?.manifest?.version ?? null,
        }};
    }})()"""
    )
    return await ev(
        port,
        f"""(() => {{ const app = window.app; return {{
        vaultOpen: Boolean(app),
        vaultName: app?.vault?.getName?.() ?? null,
        vaultBasePath: app?.vault?.adapter?.basePath ?? app?.vault?.adapter?.getBasePath?.() ?? null,
        pluginsEnabled: Boolean(app?.plugins?.isEnabled?.()),
        obsidianApiVersion: window.apiVersion ?? null,
        installedPluginCount: Object.keys(app?.plugins?.plugins ?? {{}}).length,
        enabledPluginCount: Array.from(app?.plugins?.enabledPlugins ?? []).length,
        plugin: {plugin_expr},
    }}; }})()""",
    )


async def read_open_vault(port: int) -> tuple[str | None, str | None]:
    """Name and recorded (localStorage) path of the vault Obsidian has open."""
    from . import provision as prov

    name = await read_vault_name(port)
    return name, await ev(port, prov.CURRENT_SELECTED_VAULT_JS, eval_timeout=10)


async def wait_for_vault(port: int, expected_vault: str | None) -> str | None:
    """Poll (reconnecting each time) until ``expected_vault`` is open; None means no vault."""
    deadline = time.monotonic() + VAULT_SWITCH_TIMEOUT
    attempts: list[str] = []
    while time.monotonic() < deadline:
        try:
            state = await ev(port, VAULT_STATE_JS, eval_timeout=10)
            if state["settled"] and state["name"] == expected_vault:
                return expected_vault
            attempts.append(
                f"open vault is {state['name']!r}"
                if state["settled"]
                else "Obsidian is starting"
            )
        except _transient_cdp_errors() as exc:
            attempts.append(str(exc).split("\n")[0])
        await asyncio.sleep(RECONNECT_POLL_SECONDS)
    target = (
        f"Vault {expected_vault!r} did not open"
        if expected_vault
        else "Obsidian did not close its vault"
    )
    raise SystemExit(
        f"{target} within {VAULT_SWITCH_TIMEOUT:.0f}s.\n"
        f"Attempts: {attempts[-5:]}\n"
        "The app may be showing onboarding or the vault chooser - check the device screen."
    )


def grant_all_files_access(package: str) -> str:
    """Allow Obsidian to open vaults in shared storage, reporting what changed.

    Android 11+ gates /storage/emulated/0 behind All files access. Without it
    Obsidian ignores the selected vault and stays on onboarding or the vault
    chooser. Older Android has no such app-op; that reports "unavailable".
    """
    mode = adb_out(
        ["shell", "appops", "get", "--uid", package, ALL_FILES_ACCESS_OP], check=False
    )
    if f"{ALL_FILES_ACCESS_OP}: allow" in mode:
        return "already-granted"
    granted = run_adb(
        ["shell", "appops", "set", "--uid", package, ALL_FILES_ACCESS_OP, "allow"],
        check=False,
    )
    return "granted" if granted.returncode == 0 else "unavailable"


async def enable_plugin(port: int, plugin: str) -> dict[str, Any]:
    # setEnable(true) first: Restricted Mode adds the id to the list but will not
    # instantiate the plugin until community plugins are enabled.
    result = await ev(
        port,
        f"""(async () => {{
        const id = {js(plugin)};
        try {{
            if (app.plugins.setEnable) await app.plugins.setEnable(true);
            await app.plugins.loadManifests();
            if (app.plugins.plugins[id]) await app.plugins.disablePlugin(id);
            await (app.plugins.enablePluginAndSave
                ? app.plugins.enablePluginAndSave(id)
                : app.plugins.enablePlugin(id));
            return {{
                enabled: Array.from(app.plugins.enabledPlugins ?? []).includes(id),
                instantiated: Boolean(app.plugins.plugins[id]),
                version: app.plugins.plugins[id]?.manifest?.version ?? null,
            }};
        }} catch (e) {{ return {{error: String((e && e.stack) || e)}}; }}
    }})()""",
    )
    # Obsidian can resolve enablePluginAndSave even for a missing plugin.
    result["ok"] = bool(result.get("enabled") and result.get("instantiated"))
    return result


# ---------- commands ----------
async def cmd_pages(args: argparse.Namespace) -> int:
    with cdp_forward(args.port, args.bundle):
        targets = cdp_targets(args.port)
    if args.json:
        print(json.dumps(targets, indent=2, ensure_ascii=False))
    else:
        for target in targets:
            print(target.get("type"), "|", (target.get("url", "") or "")[:70])
    return 0


async def cmd_eval(args: argparse.Namespace) -> int:
    from .probes import load_probe

    expr = load_probe(args.probe) if args.probe else args.expr
    if expr is None:
        if not sys.stdin.isatty():
            expr = sys.stdin.read()
        else:
            raise SystemExit(
                "Provide a JS expression, --probe <file|name>, or JavaScript on stdin."
            )

    with cdp_forward(args.port, args.bundle):
        try:
            result = await ev(
                args.port,
                expr,
                eval_timeout=args.timeout,
                await_promise=not args.no_await,
            )
        except TimeoutError as exc:
            print(exc, file=sys.stderr)
            return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if isinstance(result, dict) and result.get("ok") is False:
        return 2
    return 0


async def cmd_diagnose(args: argparse.Namespace) -> int:
    with cdp_forward(args.port, args.bundle) as pid:
        state = await read_runtime_state(args.port, args.plugin)
    print(
        json.dumps(
            {"pid": pid, "cdpPort": args.port, "runtime": state},
            indent=2,
            ensure_ascii=False,
        )
    )
    if not state.get("vaultOpen"):
        print(NO_VAULT_MESSAGE, file=sys.stderr)
    return 0


async def cmd_reload(args: argparse.Namespace) -> int:
    with cdp_forward(args.port, args.bundle):
        vault_name = await read_vault_name(args.port)
        if vault_name is None:
            raise SystemExit(NO_VAULT_MESSAGE)
        guard_real_vault(vault_name, args, "reload")
        result = await enable_plugin(args.port, args.plugin)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 2 if result.get("ok") is False else 0


async def cmd_deploy(args: argparse.Namespace) -> int:
    from .ios import resolve_plugin_files  # same repo-path resolution as iOS

    validate_segment(args.plugin, "Plugin ID")
    files = resolve_plugin_files(args)
    vault_path = normalize_android_path(args.vault_path)
    vault_name = posixpath.basename(vault_path)
    guard_real_vault(vault_name, args, "deploy")

    with cdp_forward(args.port, args.bundle):
        state_before = await read_runtime_state(args.port, args.plugin)
        open_name = state_before.get("vaultName")
        open_path = state_before.get("vaultBasePath")
        if (
            open_name != vault_name
            or not open_path
            or canonical_vault_path(open_path) != canonical_vault_path(vault_path)
        ):
            raise SystemExit(
                "Refusing to deploy: the open Android vault differs from --vault-path.\n"
                f"--vault-path: {vault_path!r}\nOpen Obsidian vault: {open_name!r} ({open_path!r})\n"
                "Open the target vault in Obsidian Android, then rerun deploy."
            )

        target = f"{vault_path}/.obsidian/plugins/{args.plugin}"
        push_plugin_files(target, files)

        enable = await enable_plugin(args.port, args.plugin)
        runtime_after = await read_runtime_state(args.port, args.plugin)

    report = {"deployTarget": target, "enable": enable, "runtimeAfter": runtime_after}
    print(json.dumps(report, indent=2, ensure_ascii=False))
    instantiated = (runtime_after.get("plugin") or {}).get("instantiated")
    return 0 if instantiated else 2


def canonical_vault_path(path: str) -> str:
    """Resolve device aliases such as /sdcard using the device's filesystem."""
    path = normalize_android_path(path)
    return normalize_android_path(adb_out(["shell", "realpath", shlex.quote(path)]))


def android_vault_dir(root: str, vault_name: str) -> str:
    """Absolute on-device vault path from a parent root and a vault name."""
    validate_segment(vault_name, "Vault name")
    return normalize_android_path(f"{root}/{vault_name}")


def existing_vault_files(vault_path: str) -> set[str]:
    """Relpaths (POSIX, vault-relative) of files already present under the vault.

    ``find`` exits non-zero when the vault does not exist yet; that is the normal
    first-provision case, so tolerate it and report an empty set.
    """
    listing = adb_out(
        ["shell", "find", shlex.quote(vault_path), "-type", "f"], check=False
    )
    relpaths: set[str] = set()
    for line in listing.splitlines():
        line = line.strip()
        if line.startswith(vault_path + "/"):
            relpaths.add(line[len(vault_path) + 1 :])
    return relpaths


def write_device_file(device_path: str, content: bytes) -> None:
    """Write bytes to an on-device path, creating parent dirs, via a temp + adb push."""
    import tempfile

    adb_out(["shell", "mkdir", "-p", shlex.quote(posixpath.dirname(device_path))])
    with tempfile.NamedTemporaryFile() as tmp:
        tmp.write(content)
        tmp.flush()
        run_adb(["push", tmp.name, device_path])


def push_plugin_files(plugin_dir: str, files: dict[str, str]) -> None:
    """adb-push resolved plugin artifacts into an on-device plugin dir."""
    adb_out(["shell", "mkdir", "-p", shlex.quote(plugin_dir)])
    for name, path in files.items():
        run_adb(["push", str(path), f"{plugin_dir}/{name}"])


async def cmd_provision(args: argparse.Namespace) -> int:
    from . import provision as prov

    requested_name, vault_name_source = prov.resolve_vault_name(
        args.vault, getattr(args, "plugin", None)
    )
    vault_path = android_vault_dir(args.vault_root, requested_name)
    vault_name = posixpath.basename(vault_path)

    if args.remove:
        prov.guard_remove_vault(vault_name)
        with cdp_forward(args.port, args.bundle):
            open_name, open_path = await read_open_vault(args.port)
        if prov.android_vault_matches(open_name, open_path, vault_name, vault_path):
            prov.refuse_remove_open_vault(vault_name, open_path)
        existed = bool(
            adb_out(["shell", "ls", "-d", shlex.quote(vault_path)], check=False)
        )
        if existed:
            run_adb(["shell", "rm", "-rf", shlex.quote(vault_path)])
        print(
            json.dumps(
                {
                    "action": "remove",
                    "vaultPath": vault_path,
                    "vaultName": vault_name,
                    "vaultNameSource": vault_name_source,
                    "removed": existed,
                },
                indent=2,
            )
        )
        return 0

    prov.guard_provision_vault(
        vault_name, confirm_real=args.confirm_real_vault, test_vault=args.test_vault
    )
    files = resolve_plugin_files_for_provision(args)
    data_seed = await prov.read_data_seed(args.data)

    skeleton = prov.vault_skeleton(args.plugin, data_seed)
    existing = existing_vault_files(vault_path)
    to_write = prov.plan_writes(skeleton, existing)
    for entry in to_write:
        write_device_file(f"{vault_path}/{entry.relpath}", entry.content)

    plugin_report: dict[str, Any] | None = None
    if files:
        plugin_dir = f"{vault_path}/.obsidian/plugins/{args.plugin}"
        push_plugin_files(plugin_dir, files)
        plugin_report = {"pluginDir": plugin_dir, "files": sorted(files)}

    opened: dict[str, Any] | None = None
    if args.open:
        with cdp_forward(args.port, args.bundle):
            opened = {"allFilesAccess": grant_all_files_access(args.bundle)}
            opened |= await ev(
                args.port,
                prov.open_vault_js(vault_path, trust_plugins=bool(args.plugin)),
            )
            await wait_for_vault(args.port, vault_name)

    report = {
        "action": "provision",
        "vaultPath": vault_path,
        "vaultName": vault_name,
        "vaultNameSource": vault_name_source,
        "wrote": [entry.relpath for entry in to_write],
        "skipped": sorted(existing - {entry.relpath for entry in to_write}),
        "plugin": plugin_report,
        "opened": opened,
        "openVaultHint": prov.open_hint(args.open, args.plugin, "android"),
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


def resolve_plugin_files_for_provision(
    args: argparse.Namespace,
) -> dict[str, str] | None:
    """Resolve plugin artifacts only when --plugin was passed; None otherwise."""
    if not args.plugin:
        return None
    from .ios import resolve_plugin_files

    return resolve_plugin_files(args)


async def cmd_logs(args: argparse.Namespace) -> int:
    run_adb(["logcat", "-c"], check=False)
    if not args.json:
        print(
            f"-- streaming Android logcat (Obsidian/WebView/crash lines) for {args.seconds}s --"
        )
    process = await asyncio.create_subprocess_exec(
        adb_bin(),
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


async def cmd_verify(args: argparse.Namespace) -> int:
    from .verify import cmd_verify_android

    return await cmd_verify_android(args)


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
}


def dispatch(args: argparse.Namespace) -> int:
    if args.cmd == "setup":
        from .android_setup import setup_from_args

        # Setup owns blocking subprocesses and its own short CDP event loops.
        # Running it directly also lets KeyboardInterrupt reach its emulator
        # cleanup path instead of marooning work in an executor thread.
        return setup_from_args(args)
    return asyncio.run(_COMMANDS[args.cmd](args))
