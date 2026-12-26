"""Commands that behave the same on every platform, written once over ``Device``."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from . import provision as prov
from .device import (
    NO_VAULT_MESSAGE,
    Device,
    Page,
    current_vault,
    guard_real_vault,
    in_vault,
    reload_plugin,
    resolve_plugin_files,
)
from .errors import OmdError


def print_json(value: Any) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False))


async def cmd_eval(device: Device, args: argparse.Namespace) -> int:
    from .probes import load_probe

    expr = load_probe(args.probe) if args.probe else args.expr
    if expr is None:
        if sys.stdin.isatty():
            raise OmdError(
                "Provide a JS expression, --probe <file|name>, or JavaScript on stdin."
            )
        expr = sys.stdin.read()

    async with device.connect(), device.page() as page:
        try:
            result = await page.eval(
                expr,
                eval_timeout=args.timeout,
                await_promise=not getattr(args, "no_await", False),
            )
        except RuntimeError as exc:  # the page's own error
            raise OmdError(str(exc)) from exc
    print_json(result)
    return 2 if isinstance(result, dict) and result.get("ok") is False else 0


async def cmd_reload(device: Device, args: argparse.Namespace) -> int:
    async def reload(page: Page, identity: dict[str, Any]) -> dict[str, Any]:
        name = identity["vaultName"]
        if name is None:
            raise OmdError(NO_VAULT_MESSAGE)
        guard_real_vault(name, args, "reload", identity)
        return {**await reload_plugin(page, args.plugin), "vaultIdentity": identity}

    async with device.connect():
        result = await in_vault(device, reload)
    print_json(result)
    return 0 if result["ok"] else 2


async def cmd_provision(device: Device, args: argparse.Namespace) -> int:
    vault_name, vault_name_source = prov.resolve_vault_name(args.vault, args.plugin)
    vault_path = device.vault_dir(vault_name)

    if args.remove:
        prov.guard_remove_vault(vault_name)
        async with device.connect():
            identity = await current_vault(device)
        if device.vault_may_be_open(identity, vault_name):
            prov.refuse_remove_open_vault(vault_name, identity.get("selectedVaultPath"))
        existed, undeleted = await device.remove_vault(vault_name)
        if undeleted:
            raise OmdError(f"Could not fully remove {vault_path}: {undeleted}")
        print_json(
            {
                "action": "remove",
                "vaultPath": vault_path,
                "vaultName": vault_name,
                "vaultNameSource": vault_name_source,
                "removed": existed,
            }
        )
        return 0

    prov.guard_provision_vault(
        vault_name, confirm_real=args.confirm_real_vault, test_vault=args.test_vault
    )
    files = resolve_plugin_files(args) if args.plugin else None
    data_seed = await prov.read_data_seed(args.data)
    provisioned = await device.provision_vault(
        vault_name, args.plugin, files, data_seed
    )

    # A vault with a corrupt plugin is reported, never opened or trusted.
    verified = artifacts_verified(provisioned)
    opened: dict[str, Any] | None = None
    if args.open and verified:

        async def open_vault(page: Page, identity: dict[str, Any]) -> dict[str, Any]:
            open_path = device.open_path(identity, vault_name)
            access = await device.grant_vault_access()
            js = prov.open_vault_js(open_path, trust_plugins=bool(args.plugin))
            return access | await page.eval(js)

        async with device.connect():
            opened = await in_vault(device, open_vault)
            await in_vault(device, _done, expected=vault_name)

    report = {
        "action": "provision",
        "vaultName": vault_name,
        "vaultNameSource": vault_name_source,
        **provisioned,
        "opened": opened,
    }
    if verified:
        report["openVaultHint"] = prov.open_hint(
            args.open, args.plugin, device.platform
        )
    print_json(report)
    if not verified:
        require_verified(provisioned["plugin"]["pushed"])
    return 0


def require_verified(pushed: dict[str, dict[str, Any]]) -> None:
    """Stop when a pushed file is not the same on the device."""
    differing = [
        f"{name} ({entry['bytes']} of {entry['wantBytes']} bytes on the device)"
        for name, entry in pushed.items()
        if not entry["ok"]
    ]
    if differing:
        raise OmdError(
            f"The device's copy differs from your build: {', '.join(differing)}. "
            "omd did not activate it.\n"
            "Check the free storage on the device, then run the command again."
        )


def artifacts_verified(provisioned: dict[str, Any]) -> bool:
    """False when a plugin file differs on the device from the one pushed."""
    pushed = (provisioned.get("plugin") or {}).get("pushed")
    return pushed is None or all(entry.get("ok") for entry in pushed.values())


async def _done(_page: Page, _identity: dict[str, Any]) -> None:
    return None
