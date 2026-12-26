"""The device seam: what each platform transport provides, and the logic shared over it.

``IOSDevice`` (WebKit inspector + AFC over usbmux) and ``AndroidDevice`` (CDP
over an adb forward + adb file transfer) both implement ``Device``. Everything
that is the same on both platforms - waiting out a vault-switch reload,
enabling a plugin, reading runtime state, resolving build files, the
real-vault guard, choosing among attached devices - lives here once and runs
against that interface, so the verify loop and the shared commands are written
once and tests drive them with a fake transport instead of patching globals.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Any, Protocol

from websockets.exceptions import WebSocketException

from . import provision as prov
from .errors import DeviceError, NoPageError, OmdError
from .timeouts import Deadline, waiting

RECONNECT_POLL_SECONDS = 2.0
UNSTICK_HINT = "Unlock the device and open Obsidian. If it is frozen, force-quit it and open it again."

# What a page read raises while Obsidian reloads: retried until the deadline.
# Refusals (a plain OmdError), SystemExit and KeyboardInterrupt are never retried.
TRANSIENT_ERRORS: tuple[type[Exception], ...] = (
    DeviceError,
    TimeoutError,
    RuntimeError,
    OSError,
    WebSocketException,
)

NO_VAULT_MESSAGE = (
    "Obsidian has no vault open (onboarding or vault chooser). "
    "`omd <platform> provision --open` creates and opens a scratch vault."
)

# Obsidian defines the `app` global only once a vault is open. Without it the
# page is either still starting or has settled on onboarding / the vault
# chooser, which are the only states that prove no vault is open. With it,
# Obsidian still loads the enabled plugins and then the workspace; toggling a
# plugin before layoutReady races that startup pass and can leave it unloaded.
VAULT_STATE_JS = f"""(() => {{
    const path = localStorage.getItem({json.dumps(prov.SELECTED_VAULT_KEY)});
    if (window.omdReloading) return {{settled: false, name: null, path}};
    if (window.app) return {{settled: Boolean(window.app.workspace?.layoutReady), name: window.app.vault?.getName?.() ?? null, path}};
    const screen = document.querySelector(".mobile-onboarding-screen, .mobile-vault-chooser-screen");
    return {{settled: Boolean(screen), name: null, path}};
}})()"""


class Page(Protocol):
    """One connection to Obsidian's page."""

    def describe(self) -> dict[str, Any]:
        """What a report says about the page itself, beyond the device."""
        ...

    async def eval(
        self,
        expr: str,
        *,
        eval_timeout: float | None = None,
        await_promise: bool = True,
    ) -> Any:
        """Evaluate one JS expression, awaiting a promise it returns.

        Wrap statements in a function that calls itself: Android would run them
        as they are, but iOS evaluates ``await (<expr>)``. Raises RuntimeError on
        a JS exception, TimeoutError on timeout.
        """
        ...

    async def probe(
        self, expr: str, *, eval_timeout: float | None, console: list[dict[str, Any]]
    ) -> Any:
        """Evaluate JS, appending console events seen meanwhile - even when it raises."""
        ...

    async def capture(self, seconds: float) -> list[dict[str, Any]]:
        """Console events for the next ``seconds``."""
        ...


class Device(Protocol):
    """A phone or emulator running Obsidian."""

    platform: str
    # What helps when Obsidian takes long to answer.
    wait_hint: str

    def connect(self) -> AbstractAsyncContextManager[Any]:
        """Hold the device for one command (iOS: the inspector lock, Android: a
        CDP port forward). Yields the device evidence recorded in reports."""
        ...

    def page(self, *, console: bool = False) -> AbstractAsyncContextManager[Page]:
        """Open the page (inside ``connect``); ``console`` captures console output."""
        ...

    def vault_identity(self, name: str | None, path: str | None) -> dict[str, Any]:
        """Identity of the open vault from its name and recorded localStorage path."""
        ...

    def vault_dir(self, vault_name: str) -> str:
        """On-device directory a scratch vault named ``vault_name`` is written to."""
        ...

    def open_path(self, identity: dict[str, Any], vault_name: str) -> str:
        """Path to select for the scratch vault, given the open vault's identity."""
        ...

    def vault_may_be_open(self, identity: dict[str, Any], vault_name: str) -> bool:
        """Whether ``identity`` may be the scratch vault (fails closed)."""
        ...

    async def grant_vault_access(self) -> dict[str, Any]:
        """Let Obsidian open a provisioned vault; returns what changed."""
        ...

    async def provision_vault(
        self,
        vault_name: str,
        plugin: str | None,
        files: dict[str, str] | None,
        data_seed: bytes | None,
    ) -> dict[str, Any]:
        """Write the vault skeleton and plugin files; report what was written."""
        ...

    async def remove_vault(self, vault_name: str) -> tuple[bool, list[str]]:
        """Delete a scratch vault directory: (existed, paths left undeleted)."""
        ...


# ---------- pure helpers ----------
def js(value: str) -> str:
    return json.dumps(value)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def requested_device(args: argparse.Namespace, *env_names: str) -> str | None:
    """--device, else the first set environment variable among ``env_names``."""
    if requested := getattr(args, "device", None):
        return requested
    return next((os.environ[name] for name in env_names if os.environ.get(name)), None)


def choose_device(
    requested: str | None, attached: list[str], *, kind: str, hint: str
) -> str:
    """The one device a command targets; ambiguity is an error, never a guess."""
    listing = ", ".join(attached) or "(none)"
    if requested:
        if requested not in attached:
            raise DeviceError(
                f"{kind} {requested!r} is not available. Available: {listing}\n{hint}"
            )
        return requested
    if not attached:
        raise DeviceError(f"No {kind} found.\n{hint}")
    if len(attached) > 1:
        raise OmdError(
            f"{len(attached)} {kind}s are attached: {listing}\n"
            "Pass --device <id> or set OMD_DEVICE to pick one."
        )
    return attached[0]


def resolve_plugin_files(args: argparse.Namespace) -> dict[str, str]:
    """Map on-device filename -> local path. styles.css is included only if present."""
    if args.main:
        main = args.main
    elif args.repo:
        root = os.path.expanduser(args.repo)
        main = os.path.join(root, "main.js")
        if not os.path.exists(main):
            main = os.path.join(root, "build", "main.js")
    else:
        raise OmdError("Plugin files need --repo or explicit --main/--manifest.")

    manifest = args.manifest or (
        os.path.join(os.path.expanduser(args.repo), "manifest.json")
        if args.repo
        else None
    )
    if not manifest:
        raise OmdError("Plugin files need --manifest (or --repo).")

    files = {"main.js": main, "manifest.json": manifest}
    styles = args.styles or (
        os.path.join(os.path.expanduser(args.repo), "styles.css") if args.repo else None
    )
    if styles and os.path.isfile(styles):
        files["styles.css"] = styles
    for name, path in files.items():
        if not os.path.isfile(path):
            raise OmdError(f"missing build file for {name}: {path}")
    return files


def guard_real_vault(
    vault_name: str,
    args: argparse.Namespace,
    operation: str,
    identity: dict[str, Any] | None = None,
    reason: str = "this touches a real Obsidian vault",
) -> None:
    if getattr(args, "confirm_real_vault", False):
        return
    if prov.looks_like_test_vault(vault_name, getattr(args, "test_vault", None)):
        return
    identity_line = ""
    if identity is not None and identity.get("storageKind"):
        identity_line = f"\nVault identity: {prov.describe_vault_identity(identity)}"
    raise OmdError(
        f"Refusing to {operation} against vault {vault_name!r}: it does not look like a test "
        f"vault (name contains none of {prov.SAFE_VAULT_TOKENS}) and {reason}.{identity_line}\n"
        f"Re-run with --confirm-real-vault to proceed, or --test-vault {vault_name!r} to "
        "whitelist this name."
    )


# ---------- vault state across reloads ----------
async def read_vault_state(
    device: Device, page: Page, *, eval_timeout: float | None = None
) -> dict[str, Any] | None:
    """Identity of the open vault, or None while Obsidian is still starting.

    Once Obsidian settles with no vault open, a leftover selection is one it
    could not open, so the identity records no path.
    """
    state = await page.eval(VAULT_STATE_JS, eval_timeout=eval_timeout) or {}
    if not state.get("settled"):
        return None
    name = state.get("name")
    return device.vault_identity(name, state.get("path") if name else None)


ANY_VAULT = object()


async def in_vault(
    device: Device,
    body: Callable[[Page, dict[str, Any]], Awaitable[Any]],
    *,
    expected: object = ANY_VAULT,
    console: bool = False,
) -> Any:
    """Run ``body(page, identity)`` once Obsidian has settled with ``expected`` open.

    ``expected`` is a vault name, None for "no vault open", or ANY_VAULT for
    whatever Obsidian settles on. A vault switch is a page reload: the page
    dies and a new one appears seconds later, so pages are reopened and
    transport errors retried until the expected vault reports open. Without a
    switch to wait out (ANY_VAULT), an app that shows no page is closed, which
    only the user can change. Errors raised by ``body`` itself propagate - only
    pre-match failures are retried.
    The caller must hold ``device.connect()``.
    """
    if expected is ANY_VAULT:
        goal, gave_up = (
            "Obsidian to finish starting",
            "Obsidian did not finish starting",
        )
    elif expected is None:
        goal, gave_up = (
            "Obsidian to close its vault",
            "Obsidian did not close its vault",
        )
    else:
        goal = f"vault {expected!r} to open"
        gave_up = f"Vault {expected!r} did not open"
    deadline = Deadline()
    last_attempt = "Obsidian has not answered"
    with contextlib.ExitStack() as notice:
        notice.enter_context(
            waiting(
                lambda: f"{goal} ({last_attempt.splitlines()[0].rstrip('.')})",
                device.wait_hint,
            )
        )
        while True:
            matched = False
            try:
                async with device.page(console=console) as page:
                    identity = await read_vault_state(
                        device, page, eval_timeout=deadline.remaining()
                    )
                    if identity is None:
                        last_attempt = "Obsidian is starting"
                    elif expected is ANY_VAULT or identity["vaultName"] == expected:
                        matched = True
                        notice.close()  # what follows is the body's own time
                        return await body(page, identity)
                    else:
                        last_attempt = f"open vault is {identity['vaultName']!r}"
            except TRANSIENT_ERRORS as exc:
                if matched or (expected is ANY_VAULT and isinstance(exc, NoPageError)):
                    raise
                last_attempt = str(exc) or type(exc).__name__
            if deadline.expired():
                raise DeviceError(
                    f"{gave_up} within {deadline.seconds}s.\n"
                    f"Last attempt: {last_attempt}\n"
                    "The app may be showing onboarding or the vault chooser - check the device screen."
                )
            await asyncio.sleep(deadline.delay(RECONNECT_POLL_SECONDS))


async def _identity(_page: Page, identity: dict[str, Any]) -> dict[str, Any]:
    return identity


async def current_vault(device: Device) -> dict[str, Any]:
    """Identity of the vault Obsidian has settled on (vaultName None: no vault)."""
    return await in_vault(device, _identity)


# ---------- runtime state / plugin lifecycle ----------
async def read_runtime_state(page: Page, plugin: str | None) -> dict[str, Any]:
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
    return await page.eval(
        f"""(() => {{ const app = window.app; return {{
        vaultOpen: Boolean(app),
        vaultName: app?.vault?.getName?.() ?? null,
        vaultBasePath: app?.vault?.adapter?.basePath ?? app?.vault?.adapter?.getBasePath?.() ?? null,
        configDir: app?.vault?.configDir ?? null,
        platform: app ? (app.isMobile ? "mobile" : "desktop") : null,
        pluginsEnabled: Boolean(app?.plugins?.isEnabled?.()),
        obsidianApiVersion: (typeof apiVersion !== "undefined" ? apiVersion : (window.apiVersion ?? null)),
        installedPluginCount: Object.keys(app?.plugins?.plugins ?? {{}}).length,
        enabledPluginCount: Array.from(app?.plugins?.enabledPlugins ?? []).length,
        plugin: {plugin_expr},
    }}; }})()"""
    )


async def reload_plugin(page: Page, plugin: str) -> dict[str, Any]:
    """Disable + enable ``plugin``; ``ok`` only when it is enabled AND instantiated."""
    # setEnable(true) first: Restricted Mode adds the id to the list but will not
    # instantiate the plugin until community plugins are enabled.
    result = await page.eval(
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
    }})()"""
    )
    result = result if isinstance(result, dict) else {"error": repr(result)}
    # Obsidian resolves enablePluginAndSave even for a plugin it cannot load.
    return {
        "ok": bool(result.get("enabled") and result.get("instantiated")),
        **result,
    }
