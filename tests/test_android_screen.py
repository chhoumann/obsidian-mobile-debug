"""Screenshots: what counts as Obsidian being shown, and blank-frame retries."""

import json
import struct
import subprocess
import zlib

import pytest
from fake_phone import SCRATCH, FakeAndroid, FakePhone, outcome

from obsidian_mobile_debug import android, verify
from obsidian_mobile_debug.cli import build_parser
from obsidian_mobile_debug.errors import DeviceError

OBSIDIAN = "mCurrentFocus=Window{1 u0 md.obsidian/md.obsidian.MainActivity}"
STALLED = "mCurrentFocus=Window{2 u0 Application Not Responding: com.android.systemui}"
DIALOG = (
    '<node text="Close app" resource-id="android:id/aerr_close" bounds="[100,1000][900,1100]"/>'
    '<node text="Wait" resource-id="android:id/aerr_wait" bounds="[100,1100][900,1200]"/>'
)
WIDTH, HEIGHT = 4, 24
WHITE, BLACK = b"\xff" * 4, b"\0\0\0\xff"


def frame(content=(), *, header=16):
    """A white screen with black pixels at the ``content`` rows."""
    rows = [(BLACK if y in content else WHITE) * WIDTH for y in range(HEIGHT)]
    head = struct.pack("<4I", WIDTH, HEIGHT, 1, 1)[:header]
    return head + b"".join(rows)


RENDERED = frame((12,))


class Screen(FakeAndroid):
    """Successive answers for the focused window and the captured frame."""

    def __init__(self, focus=(OBSIDIAN,), frames=(RENDERED,)):
        super().__init__(FakePhone(None, set()))
        self.focus, self.frames = list(focus), list(frames)

    def run_adb(self, args, *, check=True):
        if args == ["shell", "dumpsys window | grep mCurrentFocus"]:
            focus = self.focus.pop(0) if len(self.focus) > 1 else self.focus[0]
            return subprocess.CompletedProcess(args, 0, focus, "")
        if args[:2] == ["exec-out", "uiautomator"]:
            return subprocess.CompletedProcess(args, 0, DIALOG, "")
        return super().run_adb(args, check=check)

    def adb_bytes(self, command):
        assert command == ["screencap"]
        return self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]

    @property
    def taps(self):
        return [
            call[3:] for call in self.calls if call[:3] == ["shell", "input", "tap"]
        ]


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(android.time, "sleep", lambda _seconds: None)


def decode(path):
    """Pixels of an 8-bit RGBA PNG, checking every chunk's checksum."""
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    position, chunks = 8, {}
    while position < len(data):
        (length,) = struct.unpack_from(">I", data, position)
        kind, body = data[position + 4 : position + 8], data[position + 8 :][:length]
        (checksum,) = struct.unpack_from(">I", data, position + 8 + length)
        assert checksum == zlib.crc32(kind + body)
        chunks[kind] = body
        position += 12 + length
    width, height, *_format = struct.unpack(">2I5B", chunks[b"IHDR"])
    raw, row = zlib.decompress(chunks[b"IDAT"]), width * 4 + 1
    assert len(raw) == row * height
    return b"".join(raw[y * row + 1 : (y + 1) * row] for y in range(height))


@pytest.mark.parametrize("header", [12, 16])
def test_screenshot_saves_the_captured_pixels(tmp_path, header):
    captured = frame((12,), header=header)
    path = tmp_path / "new/shot.png"
    report = Screen(frames=[captured]).screenshot(path)
    assert report == {"path": str(path), "width": WIDTH, "height": HEIGHT}
    assert decode(path) == captured[header:]


def test_screenshot_waits_out_blank_transition_frames(tmp_path):
    # Android's own bars (first and last rows) still draw over a blank page.
    blank, rendered = frame((0, HEIGHT - 1)), frame((0, 12, HEIGHT - 1))
    Screen(frames=[blank, blank, rendered]).screenshot(tmp_path / "shot.png")
    assert decode(tmp_path / "shot.png") == rendered[16:], "a blank frame was saved"


def test_a_page_that_stays_blank_is_an_error(monkeypatch, tmp_path):
    monkeypatch.setattr(android, "SCREEN_TIMEOUT", 0)
    with pytest.raises(DeviceError, match="a blank frame"):
        Screen(frames=[frame()]).screenshot(tmp_path / "shot.png")
    assert not (tmp_path / "shot.png").exists()


def test_another_app_on_screen_is_never_captured(monkeypatch, tmp_path):
    monkeypatch.setattr(android, "SCREEN_TIMEOUT", 0)
    other = "mCurrentFocus=Window{3 u0 com.bank/com.bank.Main}"
    with pytest.raises(DeviceError, match=r"com\.bank.*\n.*open Obsidian"):
        Screen(focus=[other]).screenshot(tmp_path / "shot.png")
    assert not (tmp_path / "shot.png").exists()


def test_a_stalled_system_ui_is_told_to_wait(tmp_path):
    screen = Screen(focus=[STALLED, STALLED, OBSIDIAN])
    screen.screenshot(tmp_path / "shot.png")
    assert screen.taps == [["500", "1150"]], "omd did not tap the Wait button"


def test_a_dialog_opening_during_the_check_is_not_captured(tmp_path):
    # dumpsys reports the focus twice; the dialog can open in between.
    screen = Screen(focus=[f"{OBSIDIAN}\n  {STALLED}", STALLED, OBSIDIAN])
    screen.screenshot(tmp_path / "shot.png")
    assert screen.taps == [["500", "1150"]], "omd captured the System UI dialog"


def test_an_unfocused_second_display_does_not_matter(tmp_path):
    screen = Screen(focus=[f"{OBSIDIAN}\n  mCurrentFocus=null"])
    assert screen.screenshot(tmp_path / "shot.png")["width"] == WIDTH


def test_a_dialog_that_closed_by_itself_is_not_tapped(tmp_path):
    screen = Screen(focus=[STALLED, OBSIDIAN])
    screen.screenshot(tmp_path / "shot.png")
    assert screen.taps == [], "omd tapped on Obsidian behind the closed dialog"


def test_an_unusable_capture_is_an_error():
    with pytest.raises(DeviceError, match="no usable screen image"):
        android.parse_screencap(b"")


# ---------- verify ----------
def verify_args(tmp_path, *extra):
    main, manifest = tmp_path / "main.js", tmp_path / "manifest.json"
    main.write_text("// plugin")
    manifest.write_text("{}")
    build = ["--main", str(main), "--manifest", str(manifest)]
    return build_parser().parse_args(
        ["android", "verify", "--plugin", "quickadd", *build, *extra]
    )


def test_verify_captures_each_stage_in_order(tmp_path, capsys):
    directory = tmp_path / "shots"
    args = verify_args(tmp_path, "--screenshot-dir", str(directory))
    assert outcome(android.cmd_verify(Screen(), args)) == 0
    names = ["01-start.png", "02-plugin-loaded.png", "03-probe-core_smoke.png"]
    assert sorted(path.name for path in directory.iterdir()) == names
    shots = json.loads(capsys.readouterr().out)["screenshots"]
    assert [shot["path"] for shot in shots] == [str(directory / name) for name in names]


def test_verify_fails_when_the_device_holds_different_plugin_bytes(tmp_path, capsys):
    class Corrupting(FakeAndroid):
        def run_adb(self, args, *, check=True):
            result = super().run_adb(args, check=check)
            if args[0] == "push" and args[2].endswith("main.js"):
                self.phone.files[args[2]] = b"truncated"
            return result

    device = Corrupting(FakePhone(None, set()))
    assert outcome(verify.run_verify(device, verify_args(tmp_path))) == 2
    report = json.loads(capsys.readouterr().out)
    pushed = report["provision"]["plugin"]["pushed"]
    assert pushed["main.js"]["ok"] is False and pushed["manifest.json"]["ok"] is True
    assert device.phone.vault_name != SCRATCH, "verify went on with a corrupt build"


def test_an_interrupted_verify_does_not_report_a_pass(tmp_path, capsys):
    phone = FakePhone(None, set())
    evaluate = phone.ev

    def interrupted(expr):
        if "enablePluginAndSave" in expr:
            raise SystemExit(143)
        return evaluate(expr)

    phone.ev = interrupted
    with pytest.raises(SystemExit):
        outcome(verify.run_verify(FakeAndroid(phone), verify_args(tmp_path)))
    report = json.loads(capsys.readouterr().out)
    assert report["error"] == "interrupted"
    assert report["assertions"]["passed"] is False
