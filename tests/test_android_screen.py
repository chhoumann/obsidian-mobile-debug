"""Screenshots: what counts as Obsidian being shown, and blank-frame retries."""

import gzip
import json
import struct
import subprocess
import zlib

import pytest
from fake_cdp import FakeAdb
from fake_phone import FakeAndroid, FakePhone, outcome

from obsidian_mobile_debug import android, verify
from obsidian_mobile_debug.cli import build_parser, main
from obsidian_mobile_debug.errors import DeviceError
from obsidian_mobile_debug.timeouts import Deadline


def window(package, display=0):
    """One app window on screen, as ``dumpsys window visible-apps`` lists it."""
    return (
        f"    mDisplayId={display} rootTaskId=8 mSession=Session{{6 3137:u0a10192}}\n"
        f"    mOwnerUid=10192 showForAllUsers=false package={package} appop=NONE\n"
    )


def focused(title):
    return f"  mCurrentFocus=Window{{1 u0 {title}}}\n"


MAIN = "md.obsidian/md.obsidian.MainActivity"
OBSIDIAN = focused(MAIN) + window("md.obsidian")
STALLED = focused("Application Not Responding: com.android.systemui") + window(
    "md.obsidian"
)
OTHER_APP = focused("com.bank/com.bank.Main") + window("com.bank")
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
    """Successive answers for what is on screen and for the captured frame.

    One capture takes two of the former: before it and after it.
    """

    def __init__(self, shown=(OBSIDIAN,), frames=(RENDERED,), disposable=True):
        super().__init__(FakePhone(None, set(), plugins=("demo-plugin",)))
        self.disposable = disposable
        self.shown, self.frames = list(shown), list(frames)

    @staticmethod
    def _next(answers):
        return answers.pop(0) if len(answers) > 1 else answers[0]

    def run_adb(self, args, *, check=True):
        if args == ["shell", android.SHOWN_COMMAND]:
            return subprocess.CompletedProcess(args, 0, self._next(self.shown), "")
        if args[:2] == ["exec-out", "uiautomator"]:
            return subprocess.CompletedProcess(args, 0, DIALOG, "")
        return super().run_adb(args, check=check)

    def adb_bytes(self, command):
        assert command == [android.CAPTURE_COMMAND]
        before, image = self._next(self.shown), gzip.compress(self._next(self.frames))
        after = self._next(self.shown)
        return before.encode() + android.FRAME_MARK + image + after.encode()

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
    monkeypatch.setattr(android, "Deadline", lambda: Deadline(0))
    with pytest.raises(DeviceError, match="a blank frame"):
        Screen(frames=[frame()]).screenshot(tmp_path / "shot.png")
    assert not (tmp_path / "shot.png").exists()


def test_another_app_on_screen_is_never_captured(monkeypatch, tmp_path):
    monkeypatch.setattr(android, "Deadline", lambda: Deadline(0))
    with pytest.raises(DeviceError, match=r"com\.bank.*\n.*open Obsidian"):
        Screen(shown=[OTHER_APP], disposable=False).screenshot(tmp_path / "shot.png")
    assert not (tmp_path / "shot.png").exists()


# Android moves the focus when a switch starts, while the other app slides away.
SLIDING = OBSIDIAN + window("com.bank")


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (OTHER_APP, OBSIDIAN),
        (OBSIDIAN, OTHER_APP),
        (SLIDING, OBSIDIAN),
        (OBSIDIAN, SLIDING),
        # A slow capture can outlast a whole switch away and back.
        ("mLayoutSeq=101\n" + OBSIDIAN, "mLayoutSeq=109\n" + OBSIDIAN),
    ],
    ids=["leaving", "arriving", "sliding-away", "sliding-in", "came-and-went"],
)
def test_a_frame_that_may_show_another_app_is_discarded(tmp_path, before, after):
    screen = Screen(shown=[before, after, OBSIDIAN], frames=[frame((8, 12)), RENDERED])
    screen.screenshot(tmp_path / "shot.png")
    assert decode(tmp_path / "shot.png") == RENDERED[16:], "omd saved another app"


def test_split_screen_is_an_error_that_names_the_other_app(monkeypatch, tmp_path):
    monkeypatch.setattr(android, "Deadline", lambda: Deadline(0))
    screen = Screen(shown=[OBSIDIAN + window("com.bank")])
    with pytest.raises(DeviceError, match=r"com\.bank"):
        screen.screenshot(tmp_path / "shot.png")
    assert not (tmp_path / "shot.png").exists()


def test_a_personal_device_is_never_tapped(monkeypatch, tmp_path):
    monkeypatch.setattr(android, "Deadline", lambda: Deadline(0))
    screen = Screen(shown=[STALLED], disposable=False)
    with pytest.raises(DeviceError) as excinfo:
        screen.screenshot(tmp_path / "shot.png")
    assert screen.taps == [], "omd tapped on a device it does not own"
    assert "answer it on the device" in str(excinfo.value)


def test_only_the_throwaway_emulators_own_commands_may_tap(monkeypatch, tmp_path):
    FakeAdb(tmp_path, monkeypatch, devices=("R58M", "emulator-5586"))
    monkeypatch.setenv("OMD_THROWAWAY_DEVICE", "emulator-5586")

    def opened(serial):
        args = build_parser().parse_args(
            ["android", "screenshot", "--device", serial, "x.png"]
        )
        return android.open_device(args)

    assert opened("emulator-5586").disposable is True
    assert opened("R58M").disposable is False


def test_screenshot_reports_a_path_it_cannot_write(monkeypatch, tmp_path, capsys):
    FakeAdb(tmp_path, monkeypatch)
    monkeypatch.setattr(android, "Deadline", lambda: Deadline(0))
    (tmp_path / "README.md").touch()
    path = tmp_path / "README.md/shot.png"
    assert main(["android", "screenshot", "--json", str(path)]) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert f"Cannot write {path}" in error


def test_verify_checks_the_screenshot_directory_first(tmp_path, capsys):
    (tmp_path / "taken").touch()
    screen = Screen()
    args = verify_args(tmp_path, "--screenshot-dir", str(tmp_path / "taken/shots"))
    result = outcome(android.cmd_verify(screen, args))
    assert "Cannot write" in str(result)
    assert screen.calls == [], "verify started before it could save screenshots"


def test_a_stalled_system_ui_is_told_to_wait(tmp_path):
    screen = Screen(shown=[STALLED, STALLED, STALLED, OBSIDIAN])
    screen.screenshot(tmp_path / "shot.png")
    assert screen.taps == [["500", "1150"]], "omd did not tap the Wait button"


@pytest.mark.parametrize(
    ("dialog", "button"),
    [
        # Both seen on a machine that was swapping.
        ("Application Error: com.google.android.bluetooth", ["500", "1050"]),
        ("Application Not Responding: system", ["500", "1150"]),
    ],
)
def test_a_dialog_about_another_app_is_closed(tmp_path, dialog, button):
    blocked = focused(dialog) + window("md.obsidian")
    screen = Screen(shown=[blocked, blocked, blocked, OBSIDIAN])
    screen.screenshot(tmp_path / "shot.png")
    assert screen.taps == [button], "omd waited in front of a dialog it could close"


@pytest.mark.parametrize("kind", ["Error", "Not Responding"])
def test_a_dialog_about_obsidian_is_a_finding(monkeypatch, tmp_path, kind):
    monkeypatch.setattr(android, "Deadline", lambda: Deadline(0))
    title = f"Application {kind}: md.obsidian"
    screen = Screen(shown=[focused(title) + window("md.obsidian")])
    with pytest.raises(DeviceError, match=title):
        screen.screenshot(tmp_path / "shot.png")
    assert screen.taps == [], "omd hid that Obsidian crashed or hung"


def test_advice_for_a_throwaway_emulator_fits_one(monkeypatch, tmp_path):
    monkeypatch.setattr(android, "Deadline", lambda: Deadline(0))
    with pytest.raises(DeviceError) as excinfo:
        Screen(shown=[OTHER_APP]).screenshot(tmp_path / "shot.png")
    assert "Unlock the device" not in str(excinfo.value)
    assert "less busy" in str(excinfo.value)


def test_a_dialog_opening_during_the_capture_is_not_saved(tmp_path):
    dialog = frame((8,))
    screen = Screen(
        shown=[OBSIDIAN, STALLED, STALLED, OBSIDIAN], frames=[dialog, RENDERED]
    )
    screen.screenshot(tmp_path / "shot.png")
    assert decode(tmp_path / "shot.png") == RENDERED[16:], "omd saved the dialog"
    assert screen.taps == [["500", "1150"]]


def test_an_unfocused_second_display_does_not_matter(tmp_path):
    screen = Screen(
        shown=[OBSIDIAN + "  mCurrentFocus=null\n" + window("com.bank", display=2)]
    )
    assert screen.screenshot(tmp_path / "shot.png")["width"] == WIDTH


def test_a_dialog_that_closed_by_itself_is_not_tapped(tmp_path):
    screen = Screen(shown=[STALLED, OBSIDIAN, OBSIDIAN])
    screen.screenshot(tmp_path / "shot.png")
    assert screen.taps == [], "omd tapped on Obsidian behind the closed dialog"


def test_an_unusable_capture_is_an_error():
    with pytest.raises(DeviceError, match="no usable screen image"):
        android.parse_screencap(b"")


# ---------- verify ----------
BUILD = {"main": "main.js", "manifest": "manifest.json"}


def verify_args(tmp_path, *extra):
    main, manifest = tmp_path / "main.js", tmp_path / "manifest.json"
    main.write_text("// a plugin build")
    manifest.write_text("{}")
    build = ["--main", str(main), "--manifest", str(manifest)]
    return build_parser().parse_args(
        ["android", "verify", "--plugin", "demo-plugin", *build, *extra]
    )


def test_verify_captures_each_stage_in_order(tmp_path, capsys):
    directory = tmp_path / "shots"
    args = verify_args(tmp_path, "--screenshot-dir", str(directory))
    assert outcome(android.cmd_verify(Screen(), args)) == 0
    names = ["01-start.png", "02-plugin-loaded.png", "03-probe-core_smoke.png"]
    assert sorted(path.name for path in directory.iterdir()) == names
    shots = json.loads(capsys.readouterr().out)["screenshots"]
    assert [shot["path"] for shot in shots] == [str(directory / name) for name in names]


class Truncating(FakeAndroid):
    """A device whose storage keeps only the first 9 bytes of main.js."""

    def __init__(self):
        super().__init__(FakePhone(None, set(), plugins=("demo-plugin",)))

    def run_adb(self, args, *, check=True):
        result = super().run_adb(args, check=check)
        if args[0] == "push" and args[2].endswith("main.js"):
            self.phone.files[args[2]] = self.phone.files[args[2]][:9]
        return result


def test_verify_fails_when_the_device_holds_different_plugin_bytes(tmp_path, capsys):
    device = Truncating()
    assert outcome(verify.run_verify(device, verify_args(tmp_path))) == 2
    plugin = json.loads(capsys.readouterr().out)["provision"]["plugin"]
    assert plugin["pushed"]["main.js"]["ok"] is False
    assert plugin["pushed"]["manifest.json"]["ok"] is True
    assert device.phone.vault_name is None, "verify went on with a corrupt build"


def test_the_report_counts_the_bytes_on_the_device(tmp_path, capsys):
    outcome(verify.run_verify(Truncating(), verify_args(tmp_path)))
    plugin = json.loads(capsys.readouterr().out)["provision"]["plugin"]
    main_js = plugin["pushed"]["main.js"]
    assert (main_js["bytes"], main_js["wantBytes"]) == (9, len("// a plugin build"))
    # Released in v0.3.0.
    assert plugin["files"] == ["main.js", "manifest.json"]


def test_provision_never_opens_or_trusts_a_vault_with_a_corrupt_plugin(
    tmp_path, capsys
):
    from obsidian_mobile_debug.commands import cmd_provision

    device = Truncating()
    device.phone.all_files_access = False
    build = [f"--{name}={tmp_path / file}" for name, file in BUILD.items()]
    verify_args(tmp_path)  # writes the build
    args = build_parser().parse_args(
        ["android", "provision", "--open", "--plugin", "demo-plugin", *build]
    )
    opened, evaluate = [], device.phone.ev

    def recording(expr):
        if "location.reload" in expr:
            opened.append(expr)
        return evaluate(expr)

    device.phone.ev = recording
    result = outcome(cmd_provision(device, args))
    assert opened == [], "omd opened and trusted a vault with a corrupt plugin"
    assert "main.js" in str(result) and "differs" in str(result)
    assert device.phone.all_files_access is False
    assert json.loads(capsys.readouterr().out)["opened"] is None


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
