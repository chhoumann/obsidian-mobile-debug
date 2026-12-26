"""Black-box Android fakes: a scripted ``adb`` executable and a CDP page server.

Together they let a test run the real ``omd android ...`` CLI path - adb
subprocesses, the port forward, HTTP target discovery and the CDP websocket -
with only the device itself simulated.
"""

import contextlib
import json
import shlex
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus

ADB_SCRIPT = """#!/bin/sh
printf '%s\\n' "$*" >> "$OMD_FAKE_ADB_LOG"
if [ "$1" = "devices" ]; then
  printf 'List of devices attached\\n%b' "$OMD_FAKE_ADB_DEVICES"
  exit 0
fi
[ "$1" = "-s" ] && shift 2
case "$1 $2" in
  "shell pidof")
    failure="$OMD_FAKE_ADB_LOG.pidof$(grep -c 'shell pidof' "$OMD_FAKE_ADB_LOG")"
    [ -e "$failure" ] && . "$failure"
    [ -e "$OMD_FAKE_ADB_LOG.crashed" ] && exit 1; echo 4242 ;;
  "shell cat") echo "0000: @webview_devtools_remote_4242" ;;
  "forward tcp:0") echo "$OMD_FAKE_CDP_PORT" ;;
  "logcat -v")
    echo '12-15 22:48:57.877 I/Obsidian( 5032): "loaded"'
    echo 'unrelated' ;;
esac
"""


class FakeAdb:
    def __init__(self, tmp_path, monkeypatch, devices=("emulator-5554",)):
        self.path = tmp_path / "adb"
        self.path.write_text(ADB_SCRIPT)
        self.path.chmod(0o755)
        self.log = tmp_path / "adb.log"
        self.log.touch()
        monkeypatch.setenv("ADB", str(self.path))
        monkeypatch.setenv("OMD_FAKE_ADB_LOG", str(self.log))
        monkeypatch.setenv("OMD_FAKE_CDP_PORT", "1")
        for name in ("OMD_DEVICE", "ANDROID_SERIAL"):
            monkeypatch.delenv(name, raising=False)
        self.monkeypatch = monkeypatch
        self.attach(*devices)

    def attach(self, *serials):
        self.monkeypatch.setenv(
            "OMD_FAKE_ADB_DEVICES", "".join(f"{s}\\tdevice\\n" for s in serials)
        )

    def crash_obsidian(self):
        self.log.with_name(f"{self.log.name}.crashed").touch()

    def fail_pidof(self, message="", *, code=1, call=None):
        """Fail the ``call``-th ``pidof`` of this device, or else the next one."""
        call = call or sum("shell pidof" in line for line in self.calls) + 1
        self.log.with_name(f"{self.log.name}.pidof{call}").write_text(
            f"printf %s {shlex.quote(message)} >&2; exit {code}\n"
        )

    def serve(self, port):
        self.monkeypatch.setenv("OMD_FAKE_CDP_PORT", str(port))

    @property
    def calls(self):
        return self.log.read_text().splitlines()


# What Obsidian's own WebView page reports once it is on screen.
OBSIDIAN_PAGE = {
    "type": "page",
    "title": "Obsidian",
    "url": "http://localhost/",
    "description": json.dumps(
        {
            "attached": True,
            "empty": False,
            "height": 2400,
            "screenX": 0,
            "screenY": 0,
            "visible": True,
            "width": 1080,
        }
    ),
}


@dataclass
class Thrown:
    """What an evaluation returns when the JavaScript throws."""

    description: str


@contextlib.contextmanager
def cdp_server(evaluate, targets=(OBSIDIAN_PAGE,), listing_delay=0.0):
    """CDP targets whose Runtime.evaluate answers with ``evaluate(expression)``.

    Target ``n`` listens on ``/devtools/page/<n>``.
    """
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.server import serve

    def process_request(connection, request):
        if request.path == "/json":
            time.sleep(listing_delay)
            base = f"ws://127.0.0.1:{connection.local_address[1]}/devtools/page"
            listing = [
                {**target, "webSocketDebuggerUrl": f"{base}/{index}"}
                for index, target in enumerate(targets)
            ]
            return connection.respond(HTTPStatus.OK, json.dumps(listing))

    def handler(ws):
        with contextlib.suppress(ConnectionClosed):
            for message in ws:
                request = json.loads(message)
                result = {}
                if request["method"] == "Runtime.evaluate":
                    value = evaluate(request["params"]["expression"])
                    result = {"result": {"type": "object", "value": value}}
                    if isinstance(value, Thrown):
                        details = {"exception": {"description": value.description}}
                        result = {"exceptionDetails": details}
                ws.send(json.dumps({"id": request["id"], "result": result}))

    with serve(handler, "127.0.0.1", 0, process_request=process_request) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server.socket.getsockname()[1]
        server.shutdown()
