<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/readme/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/readme/hero-light.svg">
    <img src="docs/readme/hero-light.svg" width="428" alt="obsidian-mobile-debug">
  </picture>
</h1>

obsidian-mobile-debug is a command-line tool, `omd`, for testing Obsidian plugins on a phone. It connects to the running Obsidian app on an iPhone, an Android device or an Android emulator, installs your local build, and runs JavaScript against the live `app` object.

Most commands print JSON and set an exit code, so you can use them from a terminal, a script or a coding agent.

[Install](#install) · [Start with an AI coding agent](#start-with-an-ai-coding-agent) · [Commands](#commands) · [Full docs](https://tools.obsidian.guide/obsidian-mobile-debug/)

## Test your plugin on a phone

[Install `omd`](#install), connect a phone with Obsidian open, and run this from your plugin's repository after a build. Replace `my-plugin` with the `id` from your `manifest.json`.

```shell
omd ios verify --plugin my-plugin --repo . --logs-seconds 10
```

```shell
omd android verify --plugin my-plugin --repo . --logs-seconds 10
```

`verify` creates a scratch vault called `my-plugin-omd-scratch`, copies your build into it, and switches Obsidian over. It checks that the plugin loads, runs a health check, and records console output for 10 more seconds. Then it returns Obsidian to the vault you had open and prints one JSON report.

The scratch vault stays on the phone for the next run. Add `--cleanup` to delete it once Obsidian is back in your own vault.

No phone? [Use a throwaway emulator](#test-on-a-throwaway-android-emulator).

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/readme/workflow-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/readme/workflow-light.svg">
    <img src="docs/readme/workflow-light.svg" width="440" alt="omd runs on your computer. Over USB it reaches an iPhone, using the Web Inspector for diagnose, eval, reload and logs, and file transfer for deploy. Over adb it reaches an Android phone or emulator, using DevTools for diagnose, eval and reload, and adb for deploy and logs.">
  </picture>
</p>

## Test on a throwaway Android emulator

`--ephemeral` boots a new Android 14 emulator, installs the official Obsidian app, tests your build in it, and erases the emulator when it finishes, fails or is stopped.

```shell
omd android doctor
omd android verify --ephemeral --plugin my-plugin --repo .
```

`doctor` checks that your machine is ready and prints the command that fixes each problem. You need Java 21, an Android SDK and hardware acceleration (KVM on Linux). Without an SDK, `omd android setup --sdk-only` installs one. This has been tested on Linux x86_64, not yet on macOS.

A run takes a few minutes, mostly for Android to boot. It uses its own adb server and ports, so it never touches a phone you have plugged in, and several runs can go at once. `omd` checks the APK's checksum and Obsidian's signature before installing it. Google Play services are turned off in the emulator, because on a busy machine they can stall and take Obsidian down with them.

Seed your plugin's settings, run your own probe, and save a screenshot of each stage:

```shell
omd android verify --ephemeral --plugin my-plugin --repo . \
  --data seed.json --probe ./probes/works.js --screenshot-dir shots
```

To run anything else, put it after `emulator --`. Inside, `adb` and every `omd android` command already point at the emulator, even if `adb` is not on your `PATH`. `omd` exits with your command's exit code, and stops anything the command left running, background jobs included.

```shell
omd android emulator -- npm run test:android
```

Without a command, `omd android emulator` opens your shell so you can try things by hand. The emulator is erased when you exit the shell.

If a run cannot finish, or its command fails, `omd` keeps Android's log and prints where it is.

## Start with an AI coding agent

Open your plugin's repository in Claude Code, Codex or Cursor, connect your phone, and paste this:

```text
Test this Obsidian plugin on my phone with omd and fix what breaks.
Docs: https://tools.obsidian.guide/obsidian-mobile-debug.md

1. Ask whether I'm on iOS or Android, and what bug to reproduce, if I
   haven't said. Use that platform wherever you see <platform>.
2. If `omd --version` fails, install it:
   uv tool install "obsidian-mobile-debug[ios] @ git+https://github.com/chhoumann/obsidian-mobile-debug"
3. Run `omd <platform> diagnose`. If it fails, read stderr and tell me
   what to change on the phone. If several devices are attached, ask me
   which one and pass it with --device.
4. Read the plugin id from manifest.json and run this repo's build.
5. Run `omd <platform> verify --plugin <id> --repo . --logs-seconds 10 --keep-vault`.
   This leaves Obsidian in a scratch vault. Take its name and path from
   "vault" in the JSON report.
6. After each code change, rebuild and redeploy. This also reloads the plugin.
   iOS:     omd ios deploy --plugin <id> --repo . --vault <vault name>
   Android: omd android deploy --plugin <id> --repo . --vault-path <vault path>
7. To catch errors, start `omd <platform> logs --seconds 60 --json`, then
   ask me to reproduce the bug on the phone. On iOS, wait for it to finish
   before running another omd command.
8. If Obsidian crashes, check the device's own reports.
   iOS:     uvx pymobiledevice3 crash ls   (look for JetsamEvent)
   Android: adb logcat -d                  (run before `omd android logs`,
            which clears the log)
9. Write a probe, a .js file that returns {ok: false} while the bug exists:
   one async IIFE with no semicolon after the final ().
   Run it with `omd <platform> eval --probe <file>`. Show me it failing
   before the fix and passing after.

Work only in the scratch vault. Never pass --confirm-real-vault.
Exit code 0 is a pass, 1 is a connection or tool error, and 2 is a failed
check or a mistyped flag. Quote the output behind anything you report.
```

## Install

You need Python 3.11 or later and Git. obsidian-mobile-debug is not on PyPI, so each command installs the latest commit on `main` from GitHub.

With [uv](https://docs.astral.sh/uv/):

```shell
uv tool install "obsidian-mobile-debug[ios] @ git+https://github.com/chhoumann/obsidian-mobile-debug"
```

With [pipx](https://pipx.pypa.io/):

```shell
pipx install "obsidian-mobile-debug[ios] @ git+https://github.com/chhoumann/obsidian-mobile-debug"
```

With pip, inside a virtual environment:

```shell
python -m pip install "obsidian-mobile-debug[ios] @ git+https://github.com/chhoumann/obsidian-mobile-debug"
```

The `[ios]` extra adds [pymobiledevice3](https://github.com/doronz88/pymobiledevice3), which talks to iPhones. macOS installs it either way. If you only test on Android from Linux, drop the extra and install `git+https://github.com/chhoumann/obsidian-mobile-debug`.

Check the install with `omd --version`. To update, run `uv tool upgrade obsidian-mobile-debug` or `pipx upgrade obsidian-mobile-debug`.

<details>
<summary>Install from a checkout with locked dependencies</summary>

`uv.lock` pins every dependency by hash. Use a checkout when you want exactly those versions, or to work on `omd` itself.

```shell
git clone https://github.com/chhoumann/obsidian-mobile-debug
cd obsidian-mobile-debug
uv sync --locked --no-dev --extra ios
uv run --locked --no-dev --extra ios omd --version
```

</details>

### Connect an iPhone

1. Connect the phone over USB, unlock it, and trust the computer. macOS is the main supported host.
2. On the phone, turn on **Settings > Apps > Safari > Advanced > Web Inspector** (the iOS 18 path).
3. Open Obsidian in a vault stored on the phone. `verify` and `provision --open` cannot switch away from an iCloud vault.

```shell
omd ios diagnose
```

On iOS 17 and later this works over plain USB, without a `sudo` tunnel.

### Connect an Android device

Turn on USB debugging and open Obsidian on the device. `omd` finds `adb` on your `PATH` or in your Android SDK. To use another one, set `ADB=/path/to/adb`.

```shell
omd android diagnose
```

For an emulator that keeps running between commands, use `setup`. It creates the emulator and installs Obsidian in it. It needs Java 21 or later.

```shell
omd android setup
```

<details>
<summary>Emulator options and hosts without hardware acceleration</summary>

`setup` downloads the Android SDK and the latest Obsidian APK, verifies both, and boots a headless emulator. Everything goes in its own cache folder unless `ANDROID_SDK_ROOT` is set or, on macOS, Homebrew's `android-commandlinetools` is present. Without hardware acceleration, the first boot can take 15 to 30 minutes.

By default, setup waits for ADB and a stable boot until you cancel with Ctrl+C. Use `--adb-timeout` and `--boot-timeout` to limit those waits in seconds. Software emulation keeps Android’s service timeouts unless you pass `--timeout-multiplier`.

Some defaults come from environment variables, and a flag overrides its variable. Names like `API` and `DEVICE` are often set for other reasons, so check your shell first.

| Variable | Flag | Default |
|---|---|---|
| `API` | `--api` | `34` |
| `ABI` | `--abi` | `auto` (matches the host) |
| `AVD` | `--avd` | `obsidian-debug` |
| `DEVICE` | `--device` | `pixel_6` (a hardware profile, not an adb serial) |
| `OMD_ANDROID_STATE_DIR` | `--state-dir` | `${XDG_CACHE_HOME:-~/.cache}/obsidian-mobile-debug` |
| `ANDROID_SDK_ROOT` | `--sdk` | `<state dir>/android-sdk` |
| `ANDROID_USER_HOME` | `--android-home` | `<state dir>/android-user` |
| `OBSIDIAN_APK` | `--apk` | Latest official release |
| `OBSIDIAN_SIGNER_SHA256` | `--signer-sha256` | Obsidian's signing certificate |

On a Linux x86_64 host without KVM, you can run Android in a [ReDroid](https://github.com/remote-android/redroid-doc) container instead. The container is privileged and runs without SELinux, so use it only on an isolated test machine. It needs Docker and BinderFS, which you set up yourself. On Ubuntu:

```shell
sudo apt-get install docker.io "linux-modules-extra-$(uname -r)"
sudo modprobe binder_linux devices=binder,hwbinder,vndbinder
sudo mkdir -p /dev/binderfs
mountpoint -q /dev/binderfs || sudo mount -t binder binder /dev/binderfs
```

```shell
omd android setup --backend container --acknowledge-privileged-container
export ANDROID_SERIAL=127.0.0.1:5555
```

To remove the emulator, run `./android_teardown.sh` from a checkout. Set `BACKEND=container` to remove the container instead, and `REMOVE_SDK=1` to delete the downloaded SDK and cache too.

</details>

## Examples

### Deploy a build and reload it

`deploy` copies `main.js`, `manifest.json` and `styles.css` (if you have one) into the vault open on the phone, then reloads the plugin. It looks for `main.js` at the root of `--repo`, then in `build/`.

To stay in the scratch vault between deploys, run `verify` once with `--keep-vault`. Then:

```shell
omd ios deploy --plugin my-plugin --repo . --vault my-plugin-omd-scratch
```

```shell
omd android deploy --plugin my-plugin --repo . \
  --vault-path /storage/emulated/0/Documents/my-plugin-omd-scratch
```

When you finish, open another vault on the phone and delete the scratch one. On Android, use `omd android` with the same flags.

```shell
omd ios provision --plugin my-plugin --remove
```

### Run JavaScript in Obsidian

```shell
omd ios eval "app.vault.getMarkdownFiles().length"
```

For anything longer, write a probe: a `.js` file holding one expression, usually an async function that calls itself. Return `ok: false` to make the command exit 2, and leave off the final semicolon, which is a syntax error on iOS.

```js
(async () => {
  const plugin = app.plugins.plugins["my-plugin"];
  if (!plugin) return { ok: false, reason: "my-plugin is not loaded" };
  return { ok: true, version: plugin.manifest.version };
})()
```

```shell
omd android eval --probe ./probes/loaded.js
```

`verify` accepts `--probe` more than once, and includes each result and its console output in [its report](#the-verify-report). The bundled [`core_smoke`](src/obsidian_mobile_debug/probes/core_smoke.js) probe works with any plugin.

### Take a screenshot

```shell
omd android screenshot shot.png
```

It waits until Obsidian is the only app on screen and has drawn something. If another app appears while the picture is taken, even for a moment, `omd` discards it and tries again. In split screen it stops and names the other app. Android captures the whole display, so the status bar, keyboard and notifications are in the picture too.

### Capture console errors and crashes

```shell
omd ios logs --seconds 60
```

On iOS, `logs` streams console messages, uncaught errors and unhandled promise rejections. Only one `omd` command can use the inspector at a time, so let it finish before you run another.

```shell
omd android logs --seconds 60
```

On Android, `logs` clears logcat and then streams the lines that mention Obsidian, WebView, Chromium, a fatal error or a crash. For console messages as structured JSON, use `verify --logs-seconds`.

If iOS kills Obsidian's WebView for using too much memory, the inspector connection drops. Look for a `JetsamEvent` from the same moment:

```shell
uvx pymobiledevice3 crash ls
```

One cause is buffering a large download in memory. [The PodNotes case](examples/README.md) shows how that bug was traced.

## Commands

Run each as `omd ios <command>` or `omd android <command>`, and add `--help` to see every flag.

| Command | Platform | What it does |
|---|---|---|
| `pages` | Both | List the pages `omd` can connect to, and the one it uses. |
| `diagnose [--plugin <id>]` | Both | Report the open vault, Obsidian API version and plugin counts, plus one plugin's state. |
| `eval "<js>"` or `eval --probe <file\|name>` | Both | Run JavaScript in Obsidian and print the result. |
| `verify --plugin <id> --repo <path>` | Both | Test a build in a scratch vault, then switch back. |
| `deploy --plugin <id> --repo <path>` | Both | Copy a build into the open vault and reload it. Android also needs `--vault-path <path>`. |
| `reload --plugin <id>` | Both | Turn off Restricted Mode, then disable and enable the plugin. |
| `provision [--plugin <id> --repo <path>] [--open]` | Both | Create a scratch vault. `--remove` deletes it. |
| `logs [--seconds <n>]` | Both | Stream console output on iOS or logcat on Android, for 60 seconds by default. |
| `command <id>` | iOS | Run an Obsidian command by its ID. |
| `backups` | iOS | List the backups `deploy` has made. |
| `restore [--backup <dir>]` | iOS | Put a backup back, the newest by default. |
| `verify --ephemeral --plugin <id> --repo <path>` | Android | Test a build on a throwaway emulator. |
| `emulator [-- <command>]` | Android | Run a command, or your shell, on a throwaway emulator. |
| `doctor` | Android | Check your machine can run a throwaway emulator. |
| `screenshot <file>` | Android | Save the screen as a PNG while it shows only Obsidian. |
| `setup` | Android | Create an emulator with Obsidian that keeps running. |

Device operations and evaluations wait without a default deadline. Pass `--timeout SECONDS` to limit each operation or wait, or press Ctrl+C to cancel. A wait of more than 10 seconds says on stderr what it is for. For `verify`, `--probe-timeout SECONDS` overrides that limit for each probe.

With several devices attached, pass `--device` or set `OMD_DEVICE` to an iPhone UDID or adb serial. Android also reads `ANDROID_SERIAL`. If you name none, `omd` lists them and stops.

`pages`, `logs` and `doctor` print plain text unless you add `--json`, which also turns error messages into JSON.

### The `verify` report

`verify` prints one JSON object, also when the run fails.

| Field | What it holds |
|---|---|
| `assertions` | `passed`, and `failures` as a list of reasons. |
| `error` | Only there if the run could not finish. Details are on stderr. |
| `vault` | The scratch vault's `name` and `path`. |
| `device` | The device that ran the test. With `--ephemeral`, `device.emulator` adds `apk`, `obsidian`, `bootSeconds`, `readySeconds` and `teardown`, plus `failureLogcat` with the path of Android's log if the run could not finish. |
| `provision.plugin.pushed` | For each plugin file, `ok` and its size and hash on the device (`bytes`, `sha256`) and in your build (`wantBytes`, `wantSha256`). |
| `provision.plugin.files` | Android only: the names of the files. |
| `runtime.plugin` | Whether the plugin is `enabled` and `instantiated`, and its `loadedVersion`. |
| `probes` | For each probe, `ok`, `result` or `error`, `durationMs` and `console`. |
| `logs` | Console output from `--logs-seconds`. |
| `screenshots` | The `path`, `width` and `height` of each picture from `--screenshot-dir`. |

`provision` reports the same `plugin` object at the top level. If a file differs on the device, neither command opens the vault.

### Exit codes

| Code | Meaning |
|---|---|
| `0` | The command succeeded. |
| `1` | `omd` could not do the work, for example because no phone was found, a safety check refused, or `eval` threw. |
| `2` | A check failed: a probe returned `ok: false`, the plugin did not load, or `doctor` found a problem. Unknown flags and missing required ones also exit 2. |

In `verify`, a probe that throws counts as a failed check and exits 2. `emulator` exits with the code of the command it ran.

## Safety

The vault on your phone holds your notes, so `omd` refuses risky writes unless you override it.

- `deploy`, `reload`, `provision` and `verify` write only to vaults with `test`, `scratch`, `debug` or `sandbox` as a word in the name. `--test-vault <name>` allows one more name, and `--confirm-real-vault` allows any.
- `eval`, `command` and `restore` have no such check. `eval` and `command` act on whichever vault is open.
- `omd` never taps on your own device. Only on a throwaway emulator does it close Android's dialogs about other apps that hang or crash.
- `deploy` also stops if the vault open in Obsidian is not the one it would write to.
- On iOS, `deploy` first backs up the plugin's folder to `~/.obsidian-mobile-debug/backups/` (or `OMD_BACKUP_DIR`). Android has no backups, so use a scratch vault there.
- `provision --remove` and `verify --cleanup` delete a whole vault, including anything you added to it. They accept only `omd-scratch` and names ending in `-omd-scratch`, and no flag overrides that.

## Contributing and license

Bug reports and fixes are welcome in [issues](https://github.com/chhoumann/obsidian-mobile-debug/issues). Before you open a pull request, run the checks CI runs:

```shell
uv run --locked pytest -q -n 8 --dist worksteal
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked ty check src tests
```

obsidian-mobile-debug is [MIT-licensed](LICENSE).
