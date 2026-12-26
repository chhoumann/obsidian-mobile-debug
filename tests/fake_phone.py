"""A fake phone running Obsidian, behind the real device classes.

``FakePhone`` models the facts the commands depend on: which vault path
Obsidian has selected (localStorage), which files and vault dirs exist on
disk, which plugins can load, whether Android's All files access is granted
(without it Obsidian cannot open a selected shared-storage vault and stays on
onboarding), a vault still loading, when no vault is open yet but Obsidian
has not settled either, and the vault menu, which lists the vaults that existed
when the page loaded.

``FakeIOS`` and ``FakeAndroid`` subclass the real ``IOSDevice`` and
``AndroidDevice`` and replace only their transport primitives - the
inspector page, AFC and the inspector lock on iOS; adb and the CDP page on
Android. Vault policy, provisioning, socket discovery and the port forward
run for real against the phone.

The phone answers known snippets without running them, but first checks that both
platforms could.
"""

import contextlib
import functools
import hashlib
import json
import re
import shlex
import shutil
import subprocess
from pathlib import Path

from obsidian_mobile_debug import android, device, ios
from obsidian_mobile_debug import provision as prov

SCRATCH = "quickadd-omd-scratch"
IOS_SCRATCH_DIR = f"/Documents/{SCRATCH}"
ANDROID_ROOT = "/storage/emulated/0/Documents"
ANDROID_SCRATCH_DIR = f"{ANDROID_ROOT}/{SCRATCH}"
FORWARDED_PORT = 45678


class FakePhone:
    def __init__(
        self,
        selected,
        dirs,
        loaded=None,
        all_files_access=True,
        starting=False,
        plugins=("quickadd",),
    ):
        self.selected = selected
        self.dirs = set(dirs)
        self.files: dict[str, bytes] = {}
        # A vault still loaded after its localStorage selection was cleared.
        self.loaded = loaded
        self.all_files_access = all_files_access
        # Settles on the first state read after it was observed starting.
        self.starting = starting
        # Plugins whose code loads; enabling any other id leaves no instance.
        self.plugins = set(plugins)
        self.pid = "4242"
        self.load()

    def load(self):
        self.menu = set(self.dirs)

    @property
    def vault_name(self):
        if self.loaded:
            return self.loaded
        if not self.selected or not self.all_files_access:
            return None
        return self.selected.rstrip("/").rsplit("/", 1)[-1]

    def ev(self, expr):
        assert_runs_on_both_platforms(expr)
        if expr == device.VAULT_STATE_JS:
            if self.starting:
                self.starting = False
                return {"settled": False, "name": None, "path": self.selected}
            return {"settled": True, "name": self.vault_name, "path": self.selected}
        if expr == prov.CLOSE_VAULT_JS:
            self.selected = None
            self.load()
            return None
        if expr == prov.RELOAD_JS:
            self.load()
            self.starting = True
            return None
        if "location.reload" in expr:  # open_vault_js: select the path and reload
            self.selected = _js_const(expr, "p")
            self.load()
            return {"opened": self.selected}
        if "forgot:" in expr:
            return {"forgot": _js_const(expr, "p")}
        if "enablePluginAndSave" in expr:
            # Obsidian resolves enablePluginAndSave even for a missing plugin.
            loaded = _js_const(expr, "id") in self.plugins
            return {"enabled": True, "instantiated": loaded, "version": None}
        if "vaultOpen" in expr:
            return self.runtime(_js_const(expr, "id") if "const id" in expr else None)
        return {"ok": True}

    def runtime(self, plugin=None):
        loaded = plugin in self.plugins
        return {
            "vaultOpen": self.vault_name is not None,
            "vaultName": self.vault_name,
            "plugin": None
            if plugin is None
            else {"id": plugin, "enabled": loaded, "instantiated": loaded},
        }

    # ---------- filesystem ----------
    def add(self, path):
        self.dirs.add(path.split("/.obsidian")[0])

    def exists(self, path):
        return any(
            entry == path or entry.startswith(path + "/")
            for entry in (*self.dirs, *self.files)
        )

    def remove(self, path):
        self.dirs = {d for d in self.dirs if d != path and not d.startswith(path + "/")}
        self.files = {
            f: data for f, data in self.files.items() if not f.startswith(path + "/")
        }


class RecordingSession:
    """Keeps what the iOS eval sends, and answers so that it finishes at once."""

    def __init__(self):
        self.sent = []

    async def runtime_evaluate(self, expression, return_by_value):
        self.sent.append(expression)
        return '{"ok": "null"}'


@functools.cache
def assert_runs_on_both_platforms(expr):
    """Parse ``expr`` in Node the way each platform sends it, without running it.

    Android evaluates it as a script. The iOS wrapper builds a function around it,
    which takes only a single expression.
    """
    if not shutil.which("node"):
        return
    session = RecordingSession()
    with contextlib.suppress(StopIteration):  # nothing in it waits
        ios._evaluate(session, expr).send(None)
    script = f"""
        const errors = {{}};
        try {{ new (require("vm").Script)({json.dumps(expr)}); }}
        catch (error) {{ errors.android = String(error); }}
        const RealFunction = Function;
        globalThis.window = globalThis;
        globalThis.Function = function (body) {{
            new RealFunction(body);
            return () => null;
        }};
        {session.sent[0]};
        setTimeout(() => {{
            const {{ err }} = window.{ios.RESULT_TOKEN};
            if (err) errors.ios = err.split("\\n")[0];
            console.log(JSON.stringify(errors));
        }});
    """
    errors = json.loads(subprocess.check_output(["node", "-e", script], text=True))
    assert not errors, f"omd sends JavaScript that cannot run: {errors}\n{expr}"


def _js_const(expr, name):
    match = re.search(rf"const {name} = (\"[^\"]*\");", expr)
    assert match, f"no `const {name}` in {expr[:80]}"
    return json.loads(match.group(1))


def outcome(coro):
    import asyncio

    from obsidian_mobile_debug.errors import OmdError

    try:
        return asyncio.run(coro)
    except OmdError as exc:
        return exc


class FakePage:
    def __init__(self, phone):
        self.phone = phone

    def describe(self):
        return {}

    async def eval(self, expr, *, eval_timeout=120.0, await_promise=True):
        return self.phone.ev(expr)

    async def probe(self, expr, *, eval_timeout, console):
        return self.phone.ev(expr)

    async def capture(self, seconds):
        return []


class FakeAFC:
    def __init__(self, phone):
        self.phone = phone

    async def exists(self, path):
        return self.phone.exists(path)

    async def makedirs(self, path):
        self.phone.add(path)

    async def set_file_contents(self, path, data):
        self.phone.add(path)
        self.phone.files[path] = bytes(data)

    async def get_file_contents(self, path):
        return self.phone.files[path]

    async def walk(self, root):
        folders: dict[str, list[str]] = {}
        for path in self.phone.files:
            if path.startswith(root + "/"):
                folder, name = path.rsplit("/", 1)
                folders.setdefault(folder, []).append(name)
        for folder, names in folders.items():
            yield folder, [], names

    async def rm(self, path, force=False):
        self.phone.remove(path)
        return []

    async def close(self):
        pass


class FakeIOS(ios.IOSDevice):
    def __init__(self, phone, bundle="md.obsidian"):
        super().__init__(lockdown=None, bundle=bundle)
        self.phone = phone

    @contextlib.asynccontextmanager
    async def connect(self):
        yield self.id

    @contextlib.asynccontextmanager
    async def page(self, *, console=False):
        yield FakePage(self.phone)

    @contextlib.asynccontextmanager
    async def afc(self):
        yield FakeAFC(self.phone)


class FakeAndroid(android.AndroidDevice):
    def __init__(self, phone, *, vault_root=ANDROID_ROOT, bundle="md.obsidian"):
        super().__init__("emulator-5554", bundle, vault_root=vault_root)
        self.phone = phone
        self.calls: list[list[str]] = []
        self.pushes: list[tuple[str, str]] = []

    def run_adb(self, args, *, check=True):
        self.calls.append(args)
        phone = self.phone
        out = ""
        path = shlex.split(args[-1])[0] if args and args[0] == "shell" else ""
        match args:
            case ["shell", "pidof", _]:
                out = phone.pid
            case ["shell", "cat", "/proc/net/unix"]:
                out = f"0000: @webview_devtools_remote_{phone.pid}"
            case ["forward", "tcp:0", _]:
                out = f"{FORWARDED_PORT}\n"
            case ["shell", "find", quoted, "-type", "f"]:
                root = shlex.split(quoted)[0]
                out = "\n".join(f for f in phone.files if f.startswith(root + "/"))
            case ["shell", "mkdir", "-p", _]:
                phone.add(path)
            case ["push", local, remote]:
                self.pushes.append((local, remote))
                phone.add(remote)
                phone.files[remote] = Path(local).read_bytes()
            case ["shell", "stat", "-c", "%s", _]:
                out = str(len(phone.files[path]))
            case ["shell", "sha256sum", _]:
                digest = hashlib.sha256(phone.files[path]).hexdigest()
                out = f"{digest}  {path}"
            case ["shell", "ls", "-d", _]:
                out = path if phone.exists(path) else ""
            case ["shell", "rm", "-rf", _]:
                phone.remove(path)
            case ["shell", "realpath", _]:
                out = path.replace("/sdcard/", "/storage/emulated/0/")
            case ["shell", "appops", "get", *_]:
                mode = "allow" if phone.all_files_access else "default"
                out = f"Uid mode: {android.ALL_FILES_ACCESS_OP}: {mode}"
            case ["shell", "appops", "set", *_]:
                phone.all_files_access = True
        return subprocess.CompletedProcess(args, 0, out, "")

    @contextlib.asynccontextmanager
    async def page(self, *, console=False):
        assert self.port == FORWARDED_PORT, "page opened outside connect()"
        yield FakePage(self.phone)


def fake_device(platform, phone):
    return FakeIOS(phone) if platform == "ios" else FakeAndroid(phone)
