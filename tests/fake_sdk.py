"""A scripted Android SDK whose tools really start and stop processes.

The fake emulator and adb server are live processes listening on the ports they
were given, so a test can prove that a throwaway run leaves nothing behind.
Every process appends its pid to ``pids`` in the state directory.
"""

import json
import os
import sys
import time
from pathlib import Path

APK_SIGNER = "bd3bd52f4427b5ab7f8059d071a35e3de943c646546d32313da5f1cac254b7e4"

LISTEN = """
def listen(*ports):
    import socket, threading
    for port in ports:
        sock = socket.create_server(("127.0.0.1", port))
        threading.Thread(target=accept, args=(sock,), daemon=True).start()
    with open(state / "pids", "a") as log:
        print(os.getpid(), file=log)

def accept(sock):
    while True:
        with sock.accept()[0] as client, open(state / "announced", "ab") as log:
            log.write(client.recv(100))
"""

# A run calls these tools dozens of times, so they start without site-packages
# and import the slower modules only where they are used.
HEADER = """#!{python} -IS
import os, pathlib, sys
state = pathlib.Path({state!r})
args = sys.argv[1:]
"""

EMULATOR = """
if args == ["-version"]:
    if (state / "emulator-broken").exists():
        sys.exit("emulator: missing libstdc++")
    print("Android emulator version 37.1.11.0 (build_id 1)")
elif args == ["-accel-check"]:
    print("accel:\\n0\\nKVM (version 12) is installed and usable.\\naccel")
else:
    import json, signal, subprocess
    (state / "emulator.json").write_text(json.dumps({"args": args, "env": dict(os.environ)}))
    if (state / "emulator-dies").exists():
        sys.exit("qemu: could not allocate guest memory")
    port = int(args[args.index("-port") + 1])
    if (state / "emulator-ignores-sigterm").exists():
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    # A helper that outlives the emulator unless its whole group is stopped.
    helper = subprocess.Popen(["sleep", "300"])
    with open(state / "pids", "a") as log:
        print(helper.pid, file=log)
    listen(port, port + 1)
    while True:
        signal.pause()
"""

ADB = """
def server_file():
    return state / f"server-{os.environ['ANDROID_ADB_SERVER_PORT']}"

def device(command):
    match command:
        case ["get-state"] if (state / "transport-lost").exists() and not (
            (state / "announced").exists() and (state / "announced").read_bytes()
        ):
            return "error: device not found"
        case ["get-state"]:
            return "offline" if (state / "emulator-dies").exists() else "device"
        case ["shell", "getprop", "sys.boot_completed"]:
            if (state / "signal-during-boot").exists():
                import signal
                os.kill(os.getppid(), signal.SIGTERM)
                return ""
            return "1"
        case ["shell", "pidof", "system_server"]:
            return "900"
        case ["shell", "pidof", _]:
            return "4242"
        case ["shell", "service", "check", "package"]:
            return "Service package: found"
        case ["shell", "getenforce"]:
            return "Enforcing"
        case ["shell", "cat", "/proc/net/unix"]:
            return "0000: @webview_devtools_remote_4242"
        case ["shell", "cat", "/proc/4242/status"]:
            return "Uid:\\t10209\\t10209"
        case ["shell", "dumpsys", "package", _]:
            return "userId=10209\\nversionName=1.16.2"
        case ["shell", "dumpsys", "webviewupdate"]:
            return "Current WebView package (name, version): (com.google.android.webview, 113.0)"
        case ["shell", "dumpsys", "activity", *_]:
            return (
                "  * ServiceRecord{1 u0 md.obsidian/org.chromium.content.app.SandboxedProcessService0:0}\\n"
                "    app=ProcessRecord{2 3331:webview:sandboxed_process0/u0a209i1}"
            )
        case ["shell", command] if command.startswith("dumpsys window"):
            return (
                "mCurrentFocus=Window{1 u0 md.obsidian/md.obsidian.MainActivity}\\n"
                "mDisplayId=0 rootTaskId=8 mSession=Session{1 2:u0a1}\\n"
                "mOwnerUid=1 showForAllUsers=false package=md.obsidian appop=NONE"
            )
        case ["forward", "tcp:0", _]:
            return os.environ["OMD_FAKE_CDP_PORT"]
        case ["logcat", "-d", *_]:
            return "E AndroidRuntime: FATAL EXCEPTION: main"
        case ["push", local, remote]:
            import shutil
            shutil.copy(local, state / remote.replace("/", "_"))
        case ["shell", "stat", "-c", "%s", remote]:
            return str((state / remote.replace("/", "_")).stat().st_size)
        case ["shell", "sha256sum", remote]:
            import hashlib
            data = (state / remote.replace("/", "_")).read_bytes()
            return f"{hashlib.sha256(data).hexdigest()}  {remote}"
    return ""

with open(state / "adb-calls", "a") as log:
    print(*args, file=log)
if args == ["version"]:
    if (state / "adb-broken").exists():
        sys.exit("adb: cannot execute")
    print("Android Debug Bridge version 1.0.41\\nVersion 37.0.1-1")
elif args[0] == "serve":
    import signal
    listen(int(args[1]))
    signal.pause()
elif "nodaemon" in args:
    import json, signal
    (state / "server.json").write_text(json.dumps({"args": args, "env": dict(os.environ)}))
    (state / "server.pid").write_text(str(os.getpid()))
    reply = int(args[args.index("--reply-fd") + 1])
    listen(int(os.environ["ANDROID_ADB_SERVER_PORT"]))
    os.write(reply, b"OK\\n")
    os.close(reply)
    signal.pause()
elif args[-1] == "start-server":
    import json, subprocess
    (state / "server.json").write_text(json.dumps({"args": args, "env": dict(os.environ)}))
    port = os.environ["ANDROID_ADB_SERVER_PORT"]
    server = subprocess.Popen(
        [sys.executable, __file__, "serve", port],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    server_file().write_text(str(server.pid))
elif args == ["kill-server"]:
    import signal
    os.kill(int(server_file().read_text()), signal.SIGTERM)
elif args[0] == "-s":
    with open(state / "device-commands", "a") as log:
        print(*args[2:], file=log)
    print(device(args[2:]))
"""

TOOL = """
if args == ["--version"]:
    print("12.0")
elif args[:2] == ["create", "avd"] and (state / "avd-fails").exists():
    sys.exit("Error: no space left on device")
elif any(arg.startswith("build-tools") for arg in args):
    import shutil, time
    root = pathlib.Path(args[0].split("=", 1)[1])
    assert (root / "licenses/android-sdk-license").is_file(), "license not accepted"
    target = root / "build-tools/34.0.0/apksigner"
    # Like sdkmanager, two installs at once trip over each other.
    installing = state / "installing"
    installing.touch(exist_ok=False)
    time.sleep(0.5)
    installing.unlink()
    with open(state / "installs", "a") as log:
        print(target, file=log)
    target.parent.mkdir(parents=True)
    shutil.copy(state / "apksigner", target)
"""

APKSIGNER = f"""
print("Verified using v2 scheme (APK Signature Scheme v2): true")
print("Signer #1 certificate SHA-256 digest: {APK_SIGNER}")
"""


def write_tool(path: Path, state: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = HEADER.format(python=sys.executable, state=str(state))
    path.write_text(header + LISTEN + body)
    path.chmod(0o755)


class FakeSdk:
    """A complete SDK at ``root``; delete a file to make it incomplete."""

    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "sdk"
        self.state = tmp_path / "fake-state"
        self.state.mkdir()
        self.image = self.root / "system-images/android-34/google_apis"
        for abi in ("x86_64", "arm64-v8a"):
            (self.image / abi).mkdir(parents=True)
            (self.image / abi / "system.img").touch()
        (self.root / "licenses").mkdir()
        (self.root / "licenses/android-sdk-license").touch()
        self.adb = self.root / "platform-tools/adb"
        self.emulator = self.root / "emulator/emulator"
        self.sdkmanager = self.root / "cmdline-tools/latest/bin/sdkmanager"
        write_tool(self.adb, self.state, ADB)
        write_tool(self.emulator, self.state, EMULATOR)
        write_tool(self.sdkmanager, self.state, TOOL)
        write_tool(self.sdkmanager.with_name("avdmanager"), self.state, TOOL)
        write_tool(self.state / "apksigner", self.state, APKSIGNER)
        self.apk = tmp_path / "obsidian.apk"
        self.apk.write_bytes(b"apk")

    @property
    def flags(self) -> list[str]:
        return ["--sdk", str(self.root), "--apk", str(self.apk)]

    def started(self, name: str) -> dict:
        """Arguments and environment the emulator or adb server started with."""
        return json.loads((self.state / f"{name}.json").read_text())

    def adb_calls(self) -> list[str]:
        calls = self.state / "adb-calls"
        return calls.read_text().splitlines() if calls.exists() else []

    def device_commands(self) -> list[str]:
        return (self.state / "device-commands").read_text().splitlines()

    def running(self) -> list[int]:
        """Started processes that stay alive.

        A stopped process releases its ports a moment before it is gone.
        """
        pids = [int(pid) for pid in (self.state / "pids").read_text().split()]
        deadline = time.monotonic() + 5
        while (left := [pid for pid in pids if alive(pid)]) and (
            time.monotonic() < deadline
        ):
            time.sleep(0.05)
        return left


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie waiting for init to reap it has already exited.
    status = Path(f"/proc/{pid}/stat")
    try:
        return status.read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return not Path("/proc").is_dir()
