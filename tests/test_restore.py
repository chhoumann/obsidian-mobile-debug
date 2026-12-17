"""Run the restore command against a local directory standing in for AFC."""

import contextlib
import json
import os
import shutil
from pathlib import Path

import pytest
from fake_phone import outcome

from obsidian_mobile_debug import ios
from obsidian_mobile_debug.cli import build_parser
from obsidian_mobile_debug.errors import OmdError

REMOTE = "/Documents/Notes/.obsidian/plugins/demo"


class LocalAFC:
    def __init__(self, root):
        self.root = root
        self.live = self.path(REMOTE)
        self.live.mkdir(parents=True)
        (self.live / "data.json").write_bytes(b"live")
        self.mutations = []
        self.fault = None

    def path(self, remote):
        return self.root / remote.lstrip("/")

    async def listdir(self, path):
        return os.listdir(self.path(path))

    async def exists(self, path):
        return self.path(path).exists()

    async def walk(self, path):
        for folder, dirs, files in os.walk(self.path(path)):
            yield "/" + str(Path(folder).relative_to(self.root)), dirs, files

    async def get_file_contents(self, path):
        return self.path(path).read_bytes()

    async def makedirs(self, path):
        self.mutations.append(path)
        self.path(path).mkdir(parents=True)

    async def push(self, local, parent, progress_bar=True):
        self.mutations.append(parent)
        if self.fault == "transfer":
            raise OSError("transfer failed")
        if self.fault == "changed":
            (Path(local) / "main.js").write_bytes(b"changed after preflight")
        shutil.copytree(local, self.path(parent) / Path(local).name)

    async def rename(self, source, target):
        self.mutations.append(target)
        if self.fault == "rename" and target == REMOTE:
            self.fault = None
            raise OSError("rename failed")
        self.path(source).rename(self.path(target))

    async def rm(self, path, force=False):
        self.mutations.append(path)
        shutil.rmtree(self.path(path))
        return []

    async def close(self):
        pass


class LocalDevice(ios.IOSDevice):
    def __init__(self, afc):
        super().__init__(lockdown=None, bundle="md.obsidian")
        self.local_afc = afc

    @contextlib.asynccontextmanager
    async def afc(self):
        yield self.local_afc


@pytest.fixture
def restore(tmp_path):
    afc = LocalAFC(tmp_path / "device")
    local = tmp_path / "demo"
    local.mkdir()
    (local / "main.js").write_bytes(b"backup")
    manifest = {
        "pluginId": "demo",
        "vaultName": "Notes",
        "remotePluginDir": REMOTE,
        "remotePluginDirExisted": True,
        "fileManifest": ios.collect_local_file_manifest(local),
    }
    args = build_parser().parse_args(
        ["ios", "restore", "--backup", str(tmp_path), "--no-reload"]
    )

    def run():
        (tmp_path / "backup-manifest.json").write_text(json.dumps(manifest))
        return outcome(ios.cmd_restore(LocalDevice(afc), args))

    return afc, local, manifest, run


@pytest.mark.parametrize(
    "damage",
    ["missing", "corrupt", "missing_flag", "missing_hashes", "inconsistent", "symlink"],
)
def test_bad_backup_never_mutates_device(restore, damage):
    afc, local, manifest, run = restore
    if damage == "missing":
        shutil.rmtree(local)
    elif damage == "corrupt":
        (local / "main.js").write_bytes(b"broken")
    elif damage == "missing_flag":
        del manifest["remotePluginDirExisted"]
    elif damage == "missing_hashes":
        del manifest["fileManifest"]
    elif damage == "inconsistent":
        manifest["remotePluginDirExisted"] = False
    else:
        external = local.rename(local.with_name("external"))
        local.symlink_to(external, target_is_directory=True)
    result = run()
    assert afc.mutations == [], "invalid backup changed device files"
    assert isinstance(result, OmdError)


@pytest.mark.parametrize("fault", ["transfer", "changed", "rename"])
def test_failed_restore_preserves_live_files(restore, fault):
    afc, _, _, run = restore
    afc.fault = fault
    try:
        result = run()
    except OSError as exc:
        result = exc
    assert (afc.live / "data.json").exists(), "failed restore lost live plugin data"
    assert (afc.live / "data.json").read_bytes() == b"live"
    assert isinstance(result, (OSError, OmdError))
    assert list(afc.live.parent.iterdir()) == [afc.live]


def test_restore_swaps_verified_folder(restore):
    afc, _, _, run = restore
    assert run() == 0
    assert afc.mutations[0] != REMOTE, "restore removed the live plugin before staging"
    assert (afc.live / "main.js").read_bytes() == b"backup"
    assert not (afc.live / "data.json").exists()
    assert list(afc.live.parent.iterdir()) == [afc.live]


def test_restore_explicitly_absent_plugin(restore):
    afc, local, manifest, run = restore
    shutil.rmtree(local)
    manifest.update(remotePluginDirExisted=False, fileManifest={})
    assert run() == 0
    assert not afc.live.exists()


def test_manifest_cannot_target_parent_folder(restore):
    afc, local, manifest, run = restore
    shutil.rmtree(local)
    manifest.update(
        pluginId="../plugins/demo",
        remotePluginDir=REMOTE.replace("/demo", "/../plugins/demo"),
        remotePluginDirExisted=False,
        fileManifest={},
    )
    result = run()
    assert afc.mutations == [], "parent segment in plugin ID authorized a delete"
    assert isinstance(result, OmdError)
