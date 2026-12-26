"""iOS transport: drive an Obsidian (or any WKWebView) app on a USB iPhone.

Two USB channels via pymobiledevice3 do everything:

- WebKit Web Inspector -> evaluate JS against the page (the ``app`` API), read
  state, enable/reload plugins, stream console + uncaught errors.
- AFC / house_arrest   -> read and write files in the app's documents container
  (the vault lives at ``/Documents/<vault>/``), used to push a plugin build.

``IOSDevice`` wraps both behind the shared ``Device`` interface. Nothing here
is hardcoded to a specific plugin; pass ``--plugin`` / ``--repo``.

pymobiledevice3 is imported lazily inside the connection helpers so argument
parsing and ``--help`` work without a device connected or the transport
installed. Broad ``except`` blocks that re-raise a ``DeviceError`` with a
concrete next step are intentional: device errors are opaque and the hint is
the value.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import inspect
import json
import logging
import os
import posixpath
import re
import sys
from collections.abc import AsyncIterator, Awaitable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar
from uuid import uuid4

from . import provision as prov
from .commands import cmd_eval, cmd_provision, cmd_reload, print_json
from .device import (
    choose_device,
    guard_real_vault,
    in_vault,
    js,
    read_runtime_state,
    reload_plugin,
    requested_device,
    resolve_plugin_files,
    utc_now_iso,
)
from .errors import DeviceError, NoPageError, OmdError
from .paths import user_path
from .provision import validate_segment
from .timeouts import timeout_seconds, waiting

DEFAULT_BUNDLE = "md.obsidian"
RESULT_TOKEN = "__omd_r"
PAGE_FACTS_JS = (
    "JSON.stringify({opened: Boolean(window.opener), protocol: location.protocol})"
)
CLOSED_PAGE_POLL_SECONDS = 0.1
# Every app announces itself and lists its pages within 0.4s of connecting, except
# a suspended one, which may never answer.
APP_LISTING_SECONDS = 1.0
# How long Obsidian may show no page before it counts as closed: one that is starting
# connects first and lists its page later. v0.3.0 always looked for this long.
NO_PAGE_SECONDS = 3.0
DEVICE_HINT = (
    "Unlock the phone, trust this computer, and confirm it is connected over USB."
)
OPEN_APP_HINT = "Unlock the phone and open the app."
# Counted from the previous session, as pymobiledevice3 documents and an iPhone showed.
CONNECT_HINT = (
    "An iPhone can take about 10 seconds to accept a new connection. "
    "This is taking longer: unlock the phone and open the app."
)

T = TypeVar("T")


# ---------- pure helpers (no device, safe to import/unit-test) ----------
def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def safe_segment(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-") or "unknown"


def backup_root() -> Path:
    return Path(
        os.environ.get(
            "OMD_BACKUP_DIR", Path.home() / ".obsidian-mobile-debug" / "backups"
        )
    ).expanduser()


def backup_dir_for(device_id: str, vault_name: str, plugin: str, stamp: str) -> Path:
    return (
        backup_root()
        / safe_segment(device_id)
        / safe_segment(vault_name)
        / safe_segment(plugin)
        / stamp
    )


def collect_local_file_manifest(local_dir: Path) -> dict[str, dict[str, Any]]:
    files: dict[str, dict[str, Any]] = {}
    for path in sorted(local_dir.rglob("*")):
        if path.is_symlink():
            raise OmdError(f"Unexpected symlink in backup: {path}")
        if not path.is_file():
            continue
        data = path.read_bytes()
        files[path.relative_to(local_dir).as_posix()] = {
            "bytes": len(data),
            "sha256": sha256(data),
        }
    return files


def app_matches_bundle(application: Any, bundle: str) -> bool:
    """Whether an inspectable app is the requested bundle.

    Obsidian does not always report bundle == md.obsidian on iOS,
    so fall back to a name match - but only when targeting the default bundle,
    so an explicit --bundle for another app never silently hits Obsidian.
    """
    if application.bundle == bundle:
        return True
    if bundle != DEFAULT_BUNDLE:
        return False
    name = (application.name or "").lower()
    return "obsidian" in name


def plugin_dir_for(vault_path: str, plugin: str) -> str:
    validate_segment(plugin, "Plugin ID")
    return f"{vault_path}/.obsidian/plugins/{plugin}"


# ---------- bounded usbmux requests ----------
async def bounded(awaitable: Awaitable[T], what: str, hint: str = DEVICE_HINT) -> T:
    timeout = timeout_seconds()
    try:
        with waiting(f"a reply from {what}", hint):
            async with asyncio.timeout(timeout):
                return await awaitable
    except TimeoutError as exc:
        raise DeviceError(
            f"{what} got no reply before the request timed out. {hint}"
        ) from exc


class BoundedAFC:
    """Apply the caller’s optional timeout to each AFC request.

    pymobiledevice3 wraps its AFC methods in decorators, so they are told
    apart by what a call returns: an awaitable, or an async iterator (walk).
    """

    def __init__(self, afc: Any):
        self._afc = afc

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._afc, name)
        if not callable(attr):
            return attr

        def call(*args: Any, **kwargs: Any) -> Any:
            result = attr(*args, **kwargs)
            if inspect.isawaitable(result):
                return bounded(result, f"AFC {name}")
            if hasattr(result, "__anext__"):
                return _bounded_iteration(result, f"AFC {name}")
            return result

        return call


async def _bounded_iteration(items: Any, what: str) -> AsyncIterator[Any]:
    while True:
        try:
            item = await bounded(anext(items), what)
        except StopAsyncIteration:
            return
        yield item


# ---------- lazy device connection ----------
async def open_device(args: argparse.Namespace) -> IOSDevice:
    """Connect to the one iPhone this command targets (--device / OMD_DEVICE)."""
    try:
        from pymobiledevice3.lockdown import create_using_usbmux
        from pymobiledevice3.usbmux import list_devices
    except ImportError as exc:
        raise OmdError(
            "iOS commands require pymobiledevice3. Run `uv run --locked --extra ios omd ios ...`."
        ) from exc
    try:
        devices = await bounded(list_devices(), "usbmuxd")
    except OmdError:
        raise
    except Exception as exc:
        raise DeviceError(f"Could not list iPhones over usbmux: {exc}") from exc
    udid = choose_device(
        requested_device(args, "OMD_DEVICE"),
        sorted({device.serial for device in devices}),
        kind="iPhone",
        hint=DEVICE_HINT,
    )
    try:
        lockdown = await bounded(create_using_usbmux(serial=udid), "lockdownd")
    except OmdError:
        raise
    except Exception as exc:
        raise DeviceError(
            f"Could not connect to iPhone {udid} over usbmux: {exc}\n{DEVICE_HINT}"
        ) from exc
    return IOSDevice(lockdown, args.bundle)


def device_id(lockdown: Any) -> str:
    return str(
        getattr(lockdown, "udid", None)
        or getattr(lockdown, "identifier", None)
        or "usb-device"
    )


def _inspector(lockdown: Any) -> Any:
    from pymobiledevice3.services.webinspector import (
        ApplicationPage,
        WebinspectorService,
    )

    class Inspector(WebinspectorService):
        # get_open_application_pages(timeout) sleeps for the entire argument.
        # Observe what the phone reports instead: wait for the wanted app as long
        # as it takes to answer, and for the others only while they may still.
        listed = False
        changed = asyncio.Event()

        async def _handle_recv(self, plist: dict[str, Any]) -> None:
            await super()._handle_recv(plist)
            if plist["__selector"] == "_rpc_reportConnectedApplicationList:":
                self.listed = True
            self.changed.set()

        async def pages(self, bundle: str) -> list[Any]:
            receiver = self._recv_task
            if receiver is None:
                raise DeviceError("Web Inspector is not connected.")
            receiver.add_done_callback(lambda _: self.changed.set())
            await self._get_connected_applications()
            settling = None
            while True:
                if receiver.done():
                    await receiver
                    raise DeviceError(
                        "Web Inspector disconnected during page discovery."
                    )
                silent = self.connected_application.keys() - self.application_pages
                wanted = {
                    key
                    for key, app in self.connected_application.items()
                    if app_matches_bundle(app, bundle)
                }
                found = any(self.application_pages.get(key) for key in wanted)
                if found and not silent:
                    break
                if not self.listed or wanted & silent:
                    settling = None
                elif settling is None:
                    settling = asyncio.get_running_loop().time()
                self.changed.clear()
                patience = APP_LISTING_SECONDS if found else NO_PAGE_SECONDS
                try:
                    async with asyncio.timeout_at(
                        None if settling is None else settling + patience
                    ):
                        await self.changed.wait()
                except TimeoutError:
                    break
            return [
                ApplicationPage(app, page)
                for key, app in self.connected_application.items()
                for page in self.application_pages.get(key, {}).values()
            ]

        def is_listed(self, target: Any) -> bool:
            listed = self.application_pages.get(target.application.id_, {})
            return any(page.id_ == target.page.id_ for page in listed.values())

    return Inspector(lockdown=lockdown)


@contextlib.asynccontextmanager
async def connected_inspector(lockdown: Any):
    inspector = _inspector(lockdown=lockdown)
    await bounded(inspector.connect(), "Web Inspector", CONNECT_HINT)
    try:
        async with inspector:
            yield inspector
    finally:
        await inspector.close()


@contextlib.asynccontextmanager
async def inspector_session(lockdown: Any, bundle: str):
    """One inspector session on the bundle's page; the caller holds the inspector lock."""
    async with connected_inspector(lockdown) as inspector:
        target, session = await bounded(
            open_session(inspector, bundle), "the app's page", OPEN_APP_HINT
        )
        try:
            yield target, session
        finally:
            await close_session(session)


async def close_session(session: Any) -> None:
    # pymobiledevice3 never cancels the session's busy-polling receive
    # task; verify opens several sessions per run, so leaked tasks would
    # keep polling for the rest of the process.
    receive_task = getattr(session, "_receive_task", None)
    if receive_task is not None:
        receive_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await receive_task


async def open_session(inspector: Any, bundle: str) -> tuple[Any, Any]:
    pages = await inspector.pages(bundle)
    matching = [page for page in pages if app_matches_bundle(page.application, bundle)]
    if not matching:
        raise NoPageError(
            f"No inspectable page for bundle {bundle!r}. Unlock the phone, open the app, and "
            "enable Settings > Apps > Safari > Advanced > Web Inspector.\n"
            f"Pages seen: {[str(page) for page in pages]}"
        )
    if bundle == DEFAULT_BUNDLE:
        return await open_obsidian_session(inspector, matching)
    # Only Obsidian's own page can be told apart; another app gets its first one.
    target = matching[0]
    session = await inspector.inspector_session(target.application, target.page)
    await session.runtime_enable()
    return target, session


async def open_obsidian_session(inspector: Any, pages: list[Any]) -> tuple[Any, Any]:
    """Attach to the one page that runs Obsidian; none or several is an error.

    Obsidian opens each sidebar as a window of its own, and those can report the
    app's URL in the listing. Only the pages themselves can tell: a sidebar has
    an opener, the app's page does not, not even while it is still loading.
    """

    async def attach(target: Any) -> tuple[Any, dict[str, Any]]:
        session = await inspector.inspector_session(target.application, target.page)
        try:
            await session.runtime_enable()
            facts = await session.runtime_evaluate(PAGE_FACTS_JS, return_by_value=True)
            return session, json.loads(facts)
        except BaseException:
            await close_session(session)
            raise

    probes = {asyncio.create_task(attach(page)): page for page in pages}
    selected = None
    try:
        # A page that closes meanwhile never answers; it only leaves the listing.
        while pending := [
            probe
            for probe, page in probes.items()
            if not probe.done() and inspector.is_listed(page)
        ]:
            await asyncio.wait(
                pending,
                timeout=CLOSED_PAGE_POLL_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
        roles = {probe: _page_role(probe) for probe in probes}
        apps = [probe for probe, role in roles.items() if role == "Obsidian"]
        if len(apps) != 1:
            listing = "\n".join(
                f"  {page} | {roles[probe]}" for probe, page in probes.items()
            )
            raise DeviceError(
                f"Found {len(apps)} pages running Obsidian, expected one.\n"
                f"Pages:\n{listing}\n"
                "Bring Obsidian to the foreground and wait for it to load, "
                "then check with `omd ios pages`."
            )
        selected = apps[0]
        return probes[selected], selected.result()[0]
    finally:
        rejected = [probe for probe in probes if probe is not selected]
        for probe in rejected:
            probe.cancel()
        for result in await asyncio.gather(*rejected, return_exceptions=True):
            if not isinstance(result, BaseException):
                await close_session(result[0])


def _page_role(probe: asyncio.Task[tuple[Any, dict[str, Any]]]) -> str:
    if not probe.done():
        return "closed"
    if error := probe.exception():
        return f"could not be read: {error!r}"
    _session, facts = probe.result()
    if facts["opened"]:
        return "opened by another page"
    if facts["protocol"] != "capacitor:":
        return "not an app page"
    return "Obsidian"


# ---------- robust async-aware eval (stash-and-poll) ----------
async def ev(session: Any, expr: str, eval_timeout: float | None = None) -> Any:
    """Evaluate JS against the page, awaiting promises and surviving WebKit quirks.

    The bundled pymobiledevice3 throws ``KeyError: 'preview'`` on a JS ``null``
    and does not reliably await promises, so the expression is wrapped
    in an async runner, and the JSON-stringified result is
    stashed on ``window.__omd_r`` and polled. ``expr`` must be one expression,
    because the runner is ``return await (<expr>)``.
    """
    eval_timeout = timeout_seconds(eval_timeout)
    try:
        with waiting("the JavaScript to finish"):
            async with asyncio.timeout(eval_timeout):
                return await _evaluate(session, expr)
    except TimeoutError as exc:
        if eval_timeout is None:
            raise
        raise TimeoutError(
            f"eval timed out after {eval_timeout}s: {expr[:120]}"
        ) from exc


async def _evaluate(session: Any, expr: str) -> Any:
    async def evaluate(expression: str) -> Any:
        return await session.runtime_evaluate(expression, return_by_value=True)

    kickoff = (
        f"(()=>{{const __source={js(expr)};"
        f"window.{RESULT_TOKEN}=undefined;"
        f"const __fmt=e=>String(e&&e.message?e.message+'\\n'+(e.stack||''):(e&&e.stack)||e);"
        f"(async()=>{{try{{const __runner=new Function('return (async()=>{{return await ('+__source+');}})()');"
        f"window.{RESULT_TOKEN}={{ok:JSON.stringify(await __runner())}}}}"
        f"catch(e){{window.{RESULT_TOKEN}={{err:__fmt(e)}}}}}})();return 0}})()"
    )
    await evaluate(kickoff)

    poll = (
        f"JSON.stringify(window.{RESULT_TOKEN}===undefined?null:window.{RESULT_TOKEN})"
    )
    while True:
        result = await evaluate(poll)
        if result and result != "null":
            obj = json.loads(result)
            if "err" in obj:
                raise RuntimeError(obj["err"])
            value = obj.get("ok")
            if value is None:
                return None
            try:
                return json.loads(value)
            except (TypeError, json.JSONDecodeError):
                return value
        await asyncio.sleep(0.1)


# ---------- console capture ----------
ERROR_HOOK_JS = """((w) => {
    if (w.__omdHooked) return "already";
    w.__omdHooked = true;
    w.addEventListener("error", (e) => console.error("[onerror]", e.message,
        (e.filename || "") + ":" + (e.lineno || ""), e.error && e.error.stack || ""));
    w.addEventListener("unhandledrejection", (e) => console.error("[unhandledrejection]",
        e.reason && (e.reason.stack || e.reason) || e.reason));
    return "hooked";
})(window)"""


def install_console_capture(session: Any, emit: Any) -> None:
    """Route Console.messageAdded events to ``emit(message_dict)``.

    Replaces pymobiledevice3's default console handlers on this session: they
    log only ``message.text`` (the first console argument) and drop the
    ``parameters`` array holding the rest. Install before ``console_enable()``
    so the replay of buffered messages already goes through ``emit``. A repeat
    notification re-emits the previous message with its updated count.
    """
    last_message: dict[str, Any] | None = None

    def on_added(response: dict[str, Any]) -> None:
        nonlocal last_message
        last_message = response["params"]["message"]
        emit(last_message)

    def on_repeat(response: dict[str, Any]) -> None:
        if last_message is None:
            return
        repeated = dict(last_message)
        count = response.get("params", {}).get("count")
        if count:
            repeated["repeatCount"] = count
        emit(repeated)

    session.response_methods["Console.messageAdded"] = on_added
    session.response_methods["Console.messageRepeatCountUpdated"] = on_repeat


class IOSPage:
    """An inspector session; with console capture, events accumulate in ``events``."""

    def __init__(self, session: Any, target: Any):
        self.session = session
        self.target = target
        self.events: list[dict[str, Any]] = []

    def describe(self) -> dict[str, Any]:
        return {"inspectorTarget": str(self.target)}

    async def eval(
        self,
        expr: str,
        *,
        eval_timeout: float | None = None,
        await_promise: bool = True,
    ) -> Any:
        return await ev(self.session, expr, eval_timeout=eval_timeout)

    async def probe(
        self, expr: str, *, eval_timeout: float | None, console: list[dict[str, Any]]
    ) -> Any:
        first = len(self.events)
        try:
            return await self.eval(expr, eval_timeout=eval_timeout)
        finally:
            console.extend(self.events[first:])

    async def capture(self, seconds: float) -> list[dict[str, Any]]:
        first = len(self.events)
        await asyncio.sleep(seconds)
        return self.events[first:]


# ---------- the device ----------
class IOSDevice:
    """An iPhone over usbmux: Web Inspector for the page, AFC for vault files."""

    platform = "ios"
    wait_hint = CONNECT_HINT

    def __init__(self, lockdown: Any, bundle: str):
        self.lockdown = lockdown
        self.bundle = bundle
        self.id = device_id(lockdown)

    @contextlib.asynccontextmanager
    async def connect(self):
        from .lock import inspector_lock

        # Acquired before WebinspectorService.connect(): a second OMD process would
        # otherwise hang on the shared inspector session until the first exits.
        with inspector_lock(self.id, self.bundle):
            yield self.id

    @contextlib.asynccontextmanager
    async def page(self, *, console: bool = False):
        from .console_fmt import format_console_event

        async with inspector_session(self.lockdown, self.bundle) as (target, session):
            page = IOSPage(session, target)
            if console:
                install_console_capture(
                    session,
                    lambda message: page.events.append(
                        format_console_event(message, utc_now_iso())
                    ),
                )
                await session.console_enable()
                await page.eval(ERROR_HOOK_JS)
            yield page

    @contextlib.asynccontextmanager
    async def afc(self):
        """The app's documents container (house_arrest, documents only)."""
        from pymobiledevice3.services.house_arrest import HouseArrestService

        afc = BoundedAFC(
            await bounded(
                HouseArrestService.create(
                    self.lockdown, self.bundle, documents_only=True
                ),
                "house_arrest",
            )
        )
        try:
            yield afc
        finally:
            await afc.close()

    def vault_identity(self, name: str | None, path: str | None) -> dict[str, Any]:
        return prov.vault_identity(name, path)

    def vault_dir(self, vault_name: str) -> str:
        validate_segment(vault_name, "Vault name")
        return f"{prov.IOS_DOCUMENTS_ROOT}/{vault_name}"

    def open_path(self, identity: dict[str, Any], vault_name: str) -> str:
        # AFC's /Documents view does not expose the sandbox-absolute path, so
        # derive it from the vault Obsidian has open.
        return prov.derive_sibling_vault_path(
            identity.get("selectedVaultPath"), vault_name
        )

    def vault_may_be_open(self, identity: dict[str, Any], vault_name: str) -> bool:
        return prov.ios_vault_may_be_open(identity, vault_name)

    async def grant_vault_access(self) -> dict[str, Any]:
        # The app container is always readable by the app itself.
        return {}

    async def provision_vault(
        self,
        vault_name: str,
        plugin: str | None,
        files: dict[str, str] | None,
        data_seed: bytes | None,
    ) -> dict[str, Any]:
        async with self.afc() as afc:
            provisioned = await provision_scratch_vault(
                afc, self.vault_dir(vault_name), plugin, files, data_seed
            )
        # AFC house_arrest can only write inside the app's own sandbox, so a
        # provisioned vault is app-container-backed by construction. A
        # same-name vault Obsidian may have open could still be iCloud or
        # external - `diagnose` reports which one is actually selected.
        return {**provisioned, "storageKind": "app-container"}

    async def remove_vault(self, vault_name: str) -> tuple[bool, list[str]]:
        vault_path = self.vault_dir(vault_name)
        async with self.afc() as afc:
            if not await afc.exists(vault_path):
                return False, []
            return True, [str(item) for item in await afc.rm(vault_path, force=True)]


# ---------- AFC (house_arrest documents container) ----------
async def afc_find_vault(afc: Any, prefer: str | None) -> tuple[str, list[str]]:
    candidates: list[str] = []
    for name in await afc.listdir("/Documents"):
        if name in (".", "..", ""):
            continue
        with contextlib.suppress(Exception):
            if await afc.exists(f"/Documents/{name}/.obsidian"):
                candidates.append(name)

    if prefer and prefer != "auto":
        if prefer in candidates:
            return f"/Documents/{prefer}", candidates
        raise OmdError(
            f"Vault {prefer!r} was not found under /Documents. "
            f"Vaults with .obsidian: {candidates or '(none)'}"
        )
    if len(candidates) == 1:
        return f"/Documents/{candidates[0]}", candidates
    if not candidates:
        raise OmdError(
            "No Obsidian vault (.obsidian) found under the app's Documents container."
        )
    raise OmdError(f"Multiple vaults found; pass --vault one of: {candidates}")


async def afc_put_verified(afc: Any, remote_path: str, data: bytes) -> dict[str, Any]:
    await afc.set_file_contents(remote_path, data)
    remote = bytes(await afc.get_file_contents(remote_path))
    return {
        "bytes": len(remote),
        "wantBytes": len(data),
        "sha256": sha256(remote),
        "wantSha256": sha256(data),
        "ok": len(remote) == len(data) and sha256(remote) == sha256(data),
    }


async def collect_remote_file_manifest(
    afc: Any, remote_dir: str
) -> dict[str, dict[str, Any]]:
    files: dict[str, dict[str, Any]] = {}
    async for dirpath, _dirnames, filenames in afc.walk(remote_dir):
        for filename in filenames:
            remote_path = posixpath.join(dirpath, filename)
            relpath = posixpath.relpath(remote_path, remote_dir)
            data = bytes(await afc.get_file_contents(remote_path))
            files[relpath] = {"bytes": len(data), "sha256": sha256(data)}
    return files


async def backup_existing_plugin(
    afc: Any,
    remote_plugin_dir: str,
    dev_id: str,
    vault_name: str,
    plugin: str,
    state: Any,
) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = backup_dir_for(dev_id, vault_name, plugin, stamp)
    target.mkdir(parents=True, exist_ok=False)

    exists = await afc.exists(remote_plugin_dir)
    file_manifest: dict[str, dict[str, Any]] = {}
    if exists:
        file_manifest = await collect_remote_file_manifest(afc, remote_plugin_dir)
        await afc.pull(remote_plugin_dir, str(target), progress_bar=False)
        local_plugin_dir = target / posixpath.basename(remote_plugin_dir)
        if collect_local_file_manifest(local_plugin_dir) != file_manifest:
            raise OmdError(
                f"Pre-deploy backup verification failed; refusing to write to the phone. Backup: {target}"
            )

    manifest = {
        "createdAt": stamp,
        "deviceId": dev_id,
        "pluginId": plugin,
        "vaultName": vault_name,
        "remotePluginDir": remote_plugin_dir,
        "remotePluginDirExisted": exists,
        "fileManifest": file_manifest,
        "stateBeforeDeploy": state,
        "note": "Created by obsidian-mobile-debug (omd) before writing to an Obsidian iOS vault.",
    }
    (target / "backup-manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return target


def iter_backups() -> list[Path]:
    root = backup_root()
    if not root.exists():
        return []
    manifests = root.glob("*/*/*/*/backup-manifest.json")
    return sorted((m.parent for m in manifests), key=lambda p: p.stat().st_mtime)


def latest_backup() -> Path:
    backups = iter_backups()
    if not backups:
        raise OmdError(f"No backups found below {backup_root()}")
    return backups[-1]


async def existing_vault_files_afc(afc: Any, vault_path: str) -> set[str]:
    """Relpaths (vault-relative, POSIX) already present under an AFC vault dir."""
    if not await afc.exists(vault_path):
        return set()
    manifest = await collect_remote_file_manifest(afc, vault_path)
    return set(manifest)


async def provision_scratch_vault(
    afc: Any,
    vault_path: str,
    plugin: str | None,
    files: dict[str, str] | None,
    data_seed: bytes | None,
) -> dict[str, Any]:
    """Write the vault skeleton (and plugin artifacts, hash-verified) over AFC.

    Idempotency lives in ``prov.plan_writes``; every plugin file push is
    byte/hash verified.
    """
    skeleton = prov.vault_skeleton(plugin, data_seed)
    existing = await existing_vault_files_afc(afc, vault_path)
    to_write = prov.plan_writes(skeleton, existing)
    for entry in to_write:
        full = f"{vault_path}/{entry.relpath}"
        await afc.makedirs(posixpath.dirname(full))
        await afc.set_file_contents(full, entry.content)

    plugin_report: dict[str, Any] | None = None
    if files and plugin is not None:
        pdir = plugin_dir_for(vault_path, plugin)
        await afc.makedirs(pdir)
        pushed = {
            name: await afc_put_verified(
                afc, f"{pdir}/{name}", await asyncio.to_thread(Path(path).read_bytes)
            )
            for name, path in files.items()
        }
        plugin_report = {"pluginDir": pdir, "pushed": pushed}

    return {
        "vaultPath": vault_path,
        "wrote": [entry.relpath for entry in to_write],
        "skipped": sorted(existing - {entry.relpath for entry in to_write}),
        "plugin": plugin_report,
    }


# ---------- commands ----------
async def cmd_pages(device: IOSDevice, args: argparse.Namespace) -> int:
    async with (
        device.connect(),
        connected_inspector(device.lockdown) as inspector,
    ):
        pages = await bounded(
            inspector.pages(device.bundle), "the app's page list", OPEN_APP_HINT
        )
        if args.json:
            print_json([str(page) for page in pages])
            return 0
        # Printed first: a suspended app still lists its pages but never answers.
        for page in pages:
            print(f"{page.page.id_}: {page}", flush=True)
        try:
            target, session = await bounded(
                open_session(inspector, device.bundle), "the app's page", OPEN_APP_HINT
            )
        except DeviceError as exc:
            print(exc, file=sys.stderr)
            return 0
        await close_session(session)
        print(f"omd uses page {target.page.id_}")
    return 0


async def cmd_command(device: IOSDevice, args: argparse.Namespace) -> int:
    async with device.connect(), device.page() as page:
        result = await page.eval(
            f"(() => ({{executed: app.commands.executeCommandById({js(args.command_id)})}}))()"
        )
    print_json(result)
    return 0


async def cmd_diagnose(device: IOSDevice, args: argparse.Namespace) -> int:
    async def diagnose(page: Any, identity: dict[str, Any]) -> dict[str, Any]:
        return {
            **page.describe(),
            "vaultIdentity": identity,
            "runtime": await read_runtime_state(page, args.plugin),
        }

    async with device.connect():
        report = await in_vault(device, diagnose)

    if args.plugin:
        async with device.afc() as afc:
            vault_path, vaults = await afc_find_vault(afc, args.vault)
            pdir = plugin_dir_for(vault_path, args.plugin)
            exists = await afc.exists(pdir)
            report["afc"] = {
                "vaultPath": vault_path,
                "vaults": vaults,
                # Whether this AFC candidate is the vault Obsidian actually has
                # open: same-name vaults on different storage make the name
                # alone misleading.
                "correspondsToRuntimeVault": prov.afc_vault_corresponds(
                    report["vaultIdentity"].get("selectedVaultPath"),
                    vault_path.rsplit("/", 1)[-1],
                ),
                "pluginDir": pdir,
                "pluginDirExists": exists,
                "pluginFiles": await afc.listdir(pdir) if exists else [],
            }
    print_json(report)
    return 0


async def cmd_deploy(device: IOSDevice, args: argparse.Namespace) -> int:
    files = resolve_plugin_files(args)

    async def deploy(page: Any, identity: dict[str, Any]) -> dict[str, Any]:
        state_before = await read_runtime_state(page, args.plugin)
        async with device.afc() as afc:
            vault_path, _vaults = await afc_find_vault(afc, args.vault)
            vault_name = vault_path.rsplit("/", 1)[-1]
            guard_real_vault(vault_name, args, "deploy", identity)

            # Name equality alone is not identity: a same-name iCloud/external
            # vault would pass it while AFC writes to the app-container twin
            # Obsidian is not running. Require the open vault to be the
            # app-container vault this AFC path actually backs.
            if not prov.afc_vault_corresponds(
                identity.get("selectedVaultPath"), vault_name
            ):
                raise OmdError(
                    "Refusing to deploy: the AFC target vault is not the vault open in Obsidian.\n"
                    f"AFC target vault: {vault_name!r} (app-container, {vault_path})\n"
                    f"Open Obsidian vault: {prov.describe_vault_identity(identity)}\n"
                    "Open the app-container target vault on the phone, then rerun deploy."
                )

            pdir = plugin_dir_for(vault_path, args.plugin)
            report: dict[str, Any] = {"deployTarget": pdir, "vaultIdentity": identity}

            if not args.no_backup:
                report["backup"] = str(
                    await backup_existing_plugin(
                        afc, pdir, device.id, vault_name, args.plugin, state_before
                    )
                )

            with contextlib.suppress(Exception):
                await afc.makedirs(pdir)

            pushed: dict[str, Any] = {}
            for name, path in files.items():
                pushed[name] = await afc_put_verified(
                    afc,
                    f"{pdir}/{name}",
                    await asyncio.to_thread(Path(path).read_bytes),
                )
            pushed[".hotreload"] = await afc_put_verified(
                afc, f"{pdir}/.hotreload", b""
            )
            report["pushed"] = pushed
            if not all(entry.get("ok") for entry in pushed.values()):
                print_json(report)
                raise OmdError("At least one pushed file failed byte verification.")

        report["enable"] = await reload_plugin(page, args.plugin)
        report["runtimeAfter"] = await read_runtime_state(page, args.plugin)
        return report

    async with device.connect():
        report = await in_vault(device, deploy)
    print_json(report)
    instantiated = (report["runtimeAfter"].get("plugin") or {}).get("instantiated")
    return 0 if instantiated else 2


async def _stage_and_swap(
    afc: Any, local: Path, remote: str, expected: dict[str, Any]
) -> None:
    """Verify on the same filesystem before moving the live plugin aside."""
    stage = f"{posixpath.dirname(remote)}/.omd-restore-{uuid4().hex}"
    staged = f"{stage}/{local.name}"
    # Keep the rollback copy outside the staging dir even if rollback fails.
    previous = f"{stage}-previous"
    await afc.makedirs(stage)
    try:
        await afc.push(str(local), stage, progress_bar=False)
        if await collect_remote_file_manifest(afc, staged) != expected:
            raise OmdError(
                "Restore verification failed: staged files differ from the backup manifest."
            )
        replacing = await afc.exists(remote)
        if replacing:
            await afc.rename(remote, previous)
        try:
            await afc.rename(staged, remote)
        except BaseException:
            if replacing:
                await afc.rename(previous, remote)
            raise
        if replacing:
            await afc.rm(previous)
    finally:
        await afc.rm(stage)


def _load_backup(backup: str | None) -> tuple[Path, dict[str, Any]]:
    source = user_path(backup) if backup else latest_backup()
    manifest_path = source / "backup-manifest.json"
    if not manifest_path.is_file():
        raise OmdError(f"Backup manifest not found: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    plugin = manifest["pluginId"]
    vault_name = manifest.get("vaultName")
    validate_segment(plugin, "Plugin ID")
    validate_segment(vault_name, "Vault name")
    local_plugin_dir = source / plugin
    existed = manifest.get("remotePluginDirExisted")
    expected = manifest.get("fileManifest")
    if not isinstance(existed, bool) or not isinstance(expected, dict):
        raise OmdError(
            "Invalid backup manifest: expected remotePluginDirExisted and fileManifest."
        )
    if existed:
        if not local_plugin_dir.is_dir() or local_plugin_dir.is_symlink():
            raise OmdError(
                f"Backup plugin folder not found or unsafe: {local_plugin_dir}"
            )
        if collect_local_file_manifest(local_plugin_dir) != expected:
            raise OmdError("Backup files do not match the recorded file manifest.")
    elif expected or local_plugin_dir.exists():
        raise OmdError(
            "Backup contains plugin files but records no original plugin directory."
        )

    return local_plugin_dir, manifest


async def cmd_restore(device: IOSDevice, args: argparse.Namespace) -> int:
    local_plugin_dir, manifest = await asyncio.to_thread(_load_backup, args.backup)
    plugin = manifest["pluginId"]
    vault_name = manifest["vaultName"]
    remote_plugin_dir = manifest["remotePluginDir"]
    expected_device = manifest.get("deviceId")
    if expected_device and expected_device != device.id and not args.force:
        raise OmdError(
            "Refusing to restore a backup from a different device without --force.\n"
            f"Backup device: {expected_device}\nConnected device: {device.id}"
        )

    async with device.afc() as afc:
        vault_path, _vaults = await afc_find_vault(afc, vault_name)
        expected_dir = plugin_dir_for(vault_path, plugin)
        if remote_plugin_dir != expected_dir:
            raise OmdError(
                "Backup plugin path does not match the connected device's current vault path.\n"
                f"backup={remote_plugin_dir} current={expected_dir}"
            )
        if manifest["remotePluginDirExisted"]:
            await _stage_and_swap(
                afc, local_plugin_dir, remote_plugin_dir, manifest["fileManifest"]
            )
            print(f"Restored {local_plugin_dir} -> {remote_plugin_dir}")
        else:
            if await afc.exists(remote_plugin_dir):
                undeleted = await afc.rm(remote_plugin_dir, force=True)
                if undeleted:
                    raise OmdError(
                        f"Could not remove current remote plugin dir: {undeleted}"
                    )
            print(
                f"Removed {remote_plugin_dir}; backup recorded no plugin dir existed before deploy."
            )
            return 0

    if args.no_reload:
        return 0
    async with device.connect(), device.page() as page:
        result = await reload_plugin(page, plugin)
    print_json({"reload": result})
    return 0 if result["ok"] else 2


async def cmd_logs(device: IOSDevice, args: argparse.Namespace) -> int:
    from .console_fmt import format_console_event, format_console_line

    async with device.connect(), device.page() as page:
        await page.eval(ERROR_HOOK_JS)

        def emit(message: dict[str, Any]) -> None:
            event = format_console_event(message, utc_now_iso())
            print(
                json.dumps(event, ensure_ascii=False)
                if args.json
                else format_console_line(event),
                flush=True,
            )

        install_console_capture(page.session, emit)
        if not args.json:
            print(f"-- streaming console + uncaught errors for {args.seconds}s --")
        await page.session.console_enable()
        await asyncio.sleep(args.seconds)
    return 0


def cmd_backups(args: argparse.Namespace) -> int:
    root = backup_root()
    entries = []
    for backup in iter_backups():
        data = json.loads((backup / "backup-manifest.json").read_text(encoding="utf-8"))
        entries.append(
            {
                "path": str(backup),
                "createdAt": data.get("createdAt"),
                "pluginId": data.get("pluginId"),
                "vaultName": data.get("vaultName"),
                "remotePluginDirExisted": data.get("remotePluginDirExisted"),
            }
        )
    print_json({"backupRoot": str(root), "backups": entries})
    return 0


async def cmd_verify(device: IOSDevice, args: argparse.Namespace) -> int:
    from .verify import run_verify

    return await run_verify(device, args)


# ---------- dispatch ----------
_COMMANDS = {
    "pages": cmd_pages,
    "eval": cmd_eval,
    "command": cmd_command,
    "diagnose": cmd_diagnose,
    "reload": cmd_reload,
    "deploy": cmd_deploy,
    "provision": cmd_provision,
    "restore": cmd_restore,
    "verify": cmd_verify,
    "logs": cmd_logs,
}


def dispatch(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s"
    )
    if args.cmd == "backups":
        return cmd_backups(args)

    async def run() -> int:
        return await _COMMANDS[args.cmd](await open_device(args), args)

    return asyncio.run(run())
