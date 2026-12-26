"""``omd <platform> verify``: the complete mobile plugin verification loop.

One command that composes the existing primitives - diagnose, provision,
vault switch, reload, probes, console capture, restore, cleanup - into the
standard proof run. It is written once against ``Device`` and holds the
device for the whole run (``device.connect()``: the inspector lock on iOS,
one CDP forward on Android), so log capture and probe execution never contend.

Flow:

1. diagnose the runtime and record the original vault identity;
2. provision a namespaced scratch vault (plugin artifacts hash-verified);
3. switch Obsidian into the scratch vault and wait for the reload;
4. enable the plugin and assert it is enabled + instantiated;
5. run each probe while capturing its console output;
6. optionally keep capturing logs for --logs-seconds;
7. restore the original vault (default; --keep-vault skips) and, with
   --cleanup, remove the scratch vault after a successful restore;
8. print ONE structured JSON summary.

Exit codes: 0 = every assertion passed; 2 = an assertion failed (probe
returned ok:false or threw, plugin not instantiated, artifact verification
failed); 1 = transport/tool failure (an OmdError, mapped by the CLI). On a
transport failure after the vault switch, a best-effort restore still runs and
the partial summary is printed before exiting.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from websockets.exceptions import WebSocketException

from . import provision as prov
from .commands import artifacts_verified
from .device import (
    Device,
    Page,
    current_vault,
    in_vault,
    read_runtime_state,
    reload_plugin,
    resolve_plugin_files,
)
from .errors import OmdError

DEFAULT_PROBES = ["core_smoke"]


def resolve_probes(args: argparse.Namespace) -> list[tuple[str, str]]:
    """[(reference, JS source)] for every requested probe, defaulting to core_smoke."""
    from .probes import load_probe

    refs = args.probe or list(DEFAULT_PROBES)
    return [(ref, load_probe(ref)) for ref in refs]


def probe_passed(value: Any) -> bool:
    """A probe fails only by returning {ok: false} (same contract as eval)."""
    return not (isinstance(value, dict) and value.get("ok") is False)


def summarize_assertions(summary: dict[str, Any], failures: list[str]) -> None:
    passed = not failures and "error" not in summary
    summary["assertions"] = {"passed": passed, "failures": failures}


@contextlib.contextmanager
def verification_report(summary: dict[str, Any], failures: list[str]):
    """Emit the completed phases even when restore or cleanup loses the transport."""
    try:
        yield
    except BaseException as exc:
        summary["error"] = (
            "transport or tool failure - see stderr"
            if isinstance(exc, Exception)
            else "interrupted"
        )
        raise
    finally:
        summarize_assertions(summary, failures)
        print(json.dumps(summary, indent=2, ensure_ascii=False))


class _AbortAssertions(Exception):
    """Stop the verification early on a failed assertion (not a tool error)."""


# Saves the screen under a label and describes the file it wrote.
Screenshot = Callable[[str], dict[str, Any]]


async def run_verify(
    device: Device,
    args: argparse.Namespace,
    *,
    screenshot: Screenshot | None = None,
    evidence: dict[str, Any] | None = None,
) -> int:
    """Run the loop and print its report.

    ``evidence`` is what the report says about the device until it connects, so
    a run that never gets that far still explains itself.
    """
    probes = resolve_probes(args)
    files = resolve_plugin_files(args)
    data_seed = await prov.read_data_seed(args.data)
    vault_name, vault_name_source = prov.resolve_vault_name(args.vault, args.plugin)
    prov.guard_provision_vault(
        vault_name, confirm_real=args.confirm_real_vault, test_vault=args.test_vault
    )
    if args.cleanup and args.keep_vault:
        raise OmdError("--cleanup and --keep-vault contradict each other; pick one.")
    if args.cleanup:
        prov.guard_remove_vault(vault_name)

    summary: dict[str, Any] = {
        "action": "verify",
        "platform": device.platform,
        "plugin": args.plugin,
        "vault": {
            "name": vault_name,
            "source": vault_name_source,
            "path": device.vault_dir(vault_name),
        },
    }
    if evidence is not None:
        summary["device"] = evidence
    failures: list[str] = []

    def capture(label: str) -> None:
        if screenshot:
            summary.setdefault("screenshots", []).append(screenshot(label))

    switched = False
    original: dict[str, Any] | None = None

    with verification_report(summary, failures):
        async with device.connect() as connected:
            summary["device"] = connected
            try:
                # 1. diagnose + derive the scratch vault's openable path up front,
                # so an iCloud/external original vault fails BEFORE any mutation.
                diagnosis = await in_vault(device, _diagnose(args.plugin))
                summary["diagnose"] = diagnosis
                original = diagnosis["originalVault"]
                capture("start")
                if args.cleanup and device.vault_may_be_open(original, vault_name):
                    raise OmdError(
                        f"Refusing --cleanup: Obsidian is already in the scratch vault "
                        f"{vault_name!r} ({original.get('selectedVaultPath')}), so restoring "
                        "would return to it and cleanup would delete the vault the run "
                        "started in. Open another vault in Obsidian first, or rerun with "
                        "--keep-vault."
                    )
                scratch_open_path = device.open_path(original, vault_name)

                # 2. provision (skeleton + plugin artifacts).
                provisioned = await device.provision_vault(
                    vault_name, args.plugin, files, data_seed
                )
                summary["provision"] = provisioned
                if not artifacts_verified(provisioned):
                    failures.append("plugin artifact byte/hash verification failed")
                    raise _AbortAssertions

                # 3. switch into the scratch vault. trust_plugins pre-clears the
                # Restricted Mode prompt so the run is hands-off; restore below
                # deliberately never sets it.
                opened = await device.grant_vault_access()
                async with device.page() as page:
                    opened |= await page.eval(
                        prov.open_vault_js(scratch_open_path, trust_plugins=True)
                    )
                summary["open"] = opened
                switched = True

                # 4-6. enable, probe and capture on one page in the scratch vault.
                summary.update(
                    await in_vault(
                        device,
                        _runtime_phase(args, probes, capture),
                        expected=vault_name,
                        console=True,
                    )
                )
                plugin_state = (summary.get("runtime") or {}).get("plugin") or {}
                if not plugin_state.get("enabled") or not plugin_state.get(
                    "instantiated"
                ):
                    failures.append(
                        f"plugin {args.plugin!r} is not enabled+instantiated in the scratch vault"
                    )
                failures.extend(
                    f"probe {report['probe']!r} failed"
                    for report in summary.get("probes", [])
                    if not report.get("ok")
                )
            except _AbortAssertions:
                pass
            except Exception:
                # Transport/tool failure: restore best-effort, print the partial
                # summary, then let the error propagate (exit 1).
                await restore_and_cleanup(
                    device, args, summary, failures, switched, original, cleanup=False
                )
                raise

            await restore_and_cleanup(
                device,
                args,
                summary,
                failures,
                switched,
                original,
                cleanup=args.cleanup,
            )

    return 0 if not failures else 2


def _diagnose(plugin: str):
    async def body(page: Page, identity: dict[str, Any]):
        return {
            **page.describe(),
            "originalVault": identity,
            "runtime": await read_runtime_state(page, plugin),
        }

    return body


def _runtime_phase(
    args: argparse.Namespace,
    probes: list[tuple[str, str]],
    capture: Callable[[str], None],
):
    async def body(page: Page, identity: dict[str, Any]) -> dict[str, Any]:
        phase: dict[str, Any] = {"vaultIdentity": identity}
        phase["enable"] = await reload_plugin(page, args.plugin)
        phase["runtime"] = await read_runtime_state(page, args.plugin)
        capture("plugin-loaded")

        probe_reports: list[dict[str, Any]] = []
        for ref, source in probes:
            started = time.monotonic()
            report: dict[str, Any] = {"probe": ref}
            # Filled as the probe runs, so a probe that throws or times out
            # still surrenders the console evidence captured before the error.
            console: list[dict[str, Any]] = []
            try:
                value = await page.probe(
                    source, eval_timeout=args.probe_timeout, console=console
                )
                report["ok"] = probe_passed(value)
                report["result"] = value
            except (RuntimeError, TimeoutError) as exc:
                report["ok"] = False
                report["error"] = str(exc)
            report["durationMs"] = round((time.monotonic() - started) * 1000)
            report["console"] = console
            probe_reports.append(report)
            capture(f"probe-{Path(ref).stem}")
        phase["probes"] = probe_reports

        if args.logs_seconds:
            phase["logs"] = {
                "seconds": args.logs_seconds,
                "console": await page.capture(args.logs_seconds),
            }
        return phase

    return body


async def restore_and_cleanup(
    device: Device,
    args: argparse.Namespace,
    summary: dict[str, Any],
    failures: list[str],
    switched: bool,
    original: dict[str, Any] | None,
    *,
    cleanup: bool,
) -> None:
    """Restore the original vault, then (optionally) remove the scratch vault.

    Ordering is deliberate: the scratch vault can only be deleted after
    Obsidian has verifiably left it. Any incomplete step is reported in the
    summary instead of silently swallowed.
    """
    original_name = (original or {}).get("vaultName")
    original_path = (original or {}).get("selectedVaultPath")
    if not switched:
        summary["restore"] = {
            "attempted": False,
            "reason": "never left the original vault",
        }
    elif args.keep_vault:
        summary["restore"] = {"attempted": False, "reason": "--keep-vault"}
    elif original_name and not original_path:
        summary["restore"] = {
            "attempted": False,
            "reason": "no original vault path recorded",
        }
        failures.append("original vault was not restored")
    else:
        try:
            # No original vault (a fresh Android install on onboarding):
            # return to the no-vault screen.
            js = (
                prov.open_vault_js(original_path)
                if original_path
                else prov.CLOSE_VAULT_JS
            )
            async with device.page() as page:
                await page.eval(js)
            restored = await in_vault(device, _identity, expected=original_name)
            if restored != original:
                raise RuntimeError("Restored vault identity differs from the original")
            summary["restore"] = {
                "attempted": True,
                "ok": True,
                "vaultIdentity": restored,
            }
        except (OmdError, RuntimeError, OSError, WebSocketException) as exc:
            summary["restore"] = {"attempted": True, "ok": False, "error": str(exc)}
            failures.append("original vault was not restored")

    if not cleanup:
        summary.setdefault(
            "cleanup", {"attempted": False, "reason": "--cleanup not requested"}
        )
        return

    vault_name = summary["vault"]["name"]
    prov.guard_remove_vault(vault_name)
    if not summary["restore"].get("ok"):
        # Never delete a vault Obsidian may still have open.
        summary["cleanup"] = {"attempted": False, "reason": "restore did not complete"}
        failures.append("scratch vault cleanup skipped: restore did not complete")
        return
    # Check again immediately before deletion, after reconnecting.
    current = await current_vault(device)
    if current != original or device.vault_may_be_open(current, vault_name):
        summary["cleanup"] = {
            "attempted": False,
            "reason": "original vault is no longer selected",
            "currentVaultPath": current.get("selectedVaultPath"),
        }
        failures.append(
            "scratch vault cleanup skipped: original vault is no longer selected"
        )
        return
    _existed, undeleted = await device.remove_vault(vault_name)
    result: dict[str, Any] = {
        "attempted": True,
        "ok": not undeleted,
        "vaultPath": summary["vault"]["path"],
    }
    summary["cleanup"] = result
    if undeleted:
        result["undeleted"] = undeleted
        failures.append("scratch vault cleanup incomplete")
        return
    # Deregister the removed vault (vault lists + its own keys).
    scratch_open_path = (summary.get("open") or {}).get("opened")
    if scratch_open_path:
        async with device.page() as page:
            result["forgot"] = await page.eval(prov.forget_vault_js(scratch_open_path))
            # The vault menu and chooser list the vaults known at page load.
            await page.eval(prov.RELOAD_JS)
        await in_vault(device, _identity, expected=current["vaultName"])


async def _identity(_page: Page, identity: dict[str, Any]) -> dict[str, Any]:
    return identity
