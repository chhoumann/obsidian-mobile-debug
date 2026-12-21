# obsidian-mobile-debug

An installable CLI (`omd`) plus hard-won notes for **debugging Obsidian WebViews
on a physical phone or isolated Android emulator** - driving the page's JS,
deploying a locally-built plugin, reproducing user-reported bugs, and capturing
crashes. Most commands work the same on both platforms:

- **`omd ios ...`** - iPhone WKWebView via [`pymobiledevice3`](https://github.com/doronz88/pymobiledevice3)
  (WebKit Web Inspector + AFC/house_arrest).
- **`omd android ...`** - Android Chromium WebView via `adb` + Chrome DevTools
  Protocol.

`command`, `restore` and `backups` exist only on iOS, and `setup` only on
Android.

OMD started as the tooling for a PodNotes bug, where downloading a large podcast
episode OOM-killed Obsidian on mobile.

## How it works

Obsidian is a Capacitor WebView app on both platforms; the transport differs.

**iOS is a WKWebView.** Two USB channels, both via `pymobiledevice3`, do
everything:

- **WebKit Web Inspector** (`com.apple.webinspector`, over usbmux/lockdown) - open
  an `InspectorSession` against the page and evaluate arbitrary JS against
  Obsidian's `app` API. This is how we read state, enable/reload plugins, and
  trigger actions.
- **AFC / house_arrest** (`com.apple.mobile.house_arrest`, documents mode) - read
  and write files inside the app's container (the vault lives at
  `/Documents/<vault>/`). This is how we push a built plugin onto the phone.

There is **no Chrome-style `--remote-debugging-port`** on Safari/Obsidian; the
inspector protocol is reached over Apple's own transport, which is why
`pymobiledevice3` (not `ios-webkit-debug-proxy`) is the tool - the latter doesn't
support iOS 17+.

**Android is a Chromium WebView** that speaks **standard Chrome DevTools
Protocol** - simpler than iOS's WIP, and it exposes `performance.memory` (real
JS-heap tracing, which iOS/WebKit doesn't). No physical device needed - an
emulator works. `omd` discovers the app's `webview_devtools_remote_<pid>` unix
socket, `adb forward`s it to a local port, and speaks CDP over the resulting
websocket. It sets up and tears down the forward for you.

## Install

OMD is not published to PyPI. Install it from a checkout with the locked
dependency set:

```bash
git clone https://github.com/chhoumann/obsidian-mobile-debug
cd obsidian-mobile-debug
uv sync --locked --no-dev
uv run --locked --no-dev omd --help
```

macOS includes the iOS transport by default. Other platforms install only
`websockets` at runtime. For iOS on those hosts, add `--extra ios` to
`uv sync` and `uv run`, for example `uv run --locked --extra ios omd ios pages`.

To put `omd` on your PATH, link the locked environment's entry point:

```bash
ln -s "$PWD/.venv/bin/omd" ~/.local/bin/omd
```

`uv.lock` pins every transitive dependency with hashes. Resolution ignores
releases younger than 7 days (`[tool.uv] exclude-newer`), so `uv lock --upgrade`
never picks up a publish that hasn't had time to be vetted.

### iOS prerequisites

- An unlocked iPhone connected over USB and trusted by the host. macOS is the primary host.
- On the phone: **Settings -> Apps -> Safari -> Advanced -> Web Inspector = ON**
  (iOS 18+ path). The target app's WebView must be `isInspectable` - Obsidian is.
- On **iOS 17+ the webinspector + AFC services work directly over usbmux - no
  sudo RemoteXPC tunnel needed** (unlike most other developer services).

### Android prerequisites

- To use an existing device or emulator, put `adb` on `PATH` or set
  `ADB=/path/to/adb`, then launch Obsidian with the vault you intend to touch.
- To provision everything from scratch, run `omd android setup`. It installs an
  isolated Android SDK and AVD under the OMD cache, boots a headless emulator,
  verifies and installs Obsidian, and waits for its CDP socket. Set
  `OMD_ANDROID_STATE_DIR` to relocate that state; the other Android commands
  take `adb` from the same place. The legacy `./android_setup.sh` entry point
  is a wrapper around the same command.
- Java is the only extra host prerequisite for the official emulator backend.
  Hardware acceleration is detected automatically. A no-KVM Linux x86_64 VPS
  can instead use the digest-pinned ReDroid backend described below.

```bash
# Official Google emulator, with hardware acceleration when available.
omd android setup

# Pure TCG diagnostic path. Its first boot can take 15-30 minutes.
omd android setup --acceleration off

# Native x86_64 Android container for an isolated no-KVM Linux test host.
omd android setup --backend container --acknowledge-privileged-container
export ANDROID_SERIAL=127.0.0.1:5555
```

`setup` reads several defaults from the environment, and a flag wins over its
variable. Names like `API` and `DEVICE` are often set for other reasons, so
check your shell before running it.

| Variable | Flag | Default |
|---|---|---|
| `API` | `--api` | `34` |
| `ABI` | `--abi` | `auto` (host-native) |
| `AVD` | `--avd` | `obsidian-debug` |
| `DEVICE` | `--device` | `pixel_6` |
| `OMD_ANDROID_STATE_DIR` | `--state-dir` | `${XDG_CACHE_HOME:-~/.cache}/obsidian-mobile-debug` |
| `ANDROID_SDK_ROOT` | `--sdk-root` | `<state dir>/android-sdk` |
| `ANDROID_USER_HOME` | `--android-home` | `<state dir>/android-user` |
| `OBSIDIAN_APK` | `--apk` | latest official GitHub release |
| `OBSIDIAN_SIGNER_SHA256` | `--signer-sha256` | Obsidian's signer certificate |

With `ANDROID_SDK_ROOT` set, setup installs into that SDK rather than an
isolated one. Without it, macOS uses Homebrew's `android-commandlinetools` when
present. `setup --device` is an avdmanager hardware profile, while every other
Android command's `--device` is an adb serial.

The container backend requires Docker and BinderFS. On Ubuntu, install the
matching `linux-modules-extra-$(uname -r)` and `docker.io` packages, load
`binder_linux`, and mount BinderFS at `/dev/binderfs` before running setup.
OMD never installs host packages, prompts for privilege, or exposes ADB beyond
loopback. It prefers direct Docker access and otherwise accepts non-interactive
`sudo -n docker`.

```bash
sudo apt-get install docker.io "linux-modules-extra-$(uname -r)"
sudo modprobe binder_linux devices=binder,hwbinder,vndbinder
sudo mkdir -p /dev/binderfs
mountpoint -q /dev/binderfs || sudo mount -t binder binder /dev/binderfs
```

ReDroid is deliberately opt-in. Its official Android 14 amd64 image is pinned
to an immutable SHA-256 digest, but Android runs in a privileged test container
and guest SELinux is unavailable on an AppArmor host. The acknowledgement flag
exists so this weaker host boundary cannot be selected accidentally. Use it
only on an isolated test machine. OMD reports the limitation, checks that ADB is
exactly `127.0.0.1:<port>`, verifies the Android package UID against the live
process UID, and requires multiprocess WebView isolation.

Automatic setup downloads the pinned official Android command-line tools and
checks their published archive checksum. It obtains the latest Obsidian APK from
the official GitHub release, verifies GitHub's SHA-256 asset digest, requires APK
Signature Scheme v2, and pins Obsidian's signer certificate. A local
`--apk /path/to/Obsidian.apk` must pass the same signer checks.

The initial ADB transport gate allows 20 minutes by default so a clean no-KVM
userdata image can finish initializing. The later stable-boot gate has its own
40-minute deadline. Both remain configurable with `--adb-timeout` and
`--boot-timeout`.

Pure TCG emulation is unusually slow and Android's normal service watchdogs can
kill `system_server` before boot completes. OMD starts the userdebug emulator in
permissive mode only long enough to set `ro.hw_timeout_multiplier`, then restores
SELinux enforcing mode without interrupting APEX activation. It preserves
QEMU's broad CPU model because masking SSSE3 prevents current Android images
from exposing ADB in a practical time. Modern Google WebView builds can still
trap in PNG decoding under pure TCG, so the sustained renderer gate rejects
those runtimes instead of claiming a false pass. OMD uses the emulator's
supported `software` graphics mode instead of the
deprecated `swiftshader_indirect` backend. Because Chromium's renderer hang
monitor can mistake extreme TCG slowness for a dead renderer, OMD also writes
`--disable-hang-monitor` to the official userdebug-only WebView command-line
file. This does not disable SELinux, the WebView sandbox, or multiprocess
isolation. OMD refuses to install or launch an APK until the
package service, `system_server`, boot-completed property, timeout multiplier,
and enforcing state remain healthy for 30 seconds with no watchdog kill.
After launching Obsidian, it requires two successful CDP evaluations 30 seconds
apart after a quiet 30-second renderer warm-up, the same app and system process
IDs, and no renderer or app crash marker. On failure, isolated-emulator logcat is
saved in the OMD state directory before the launched emulator is terminated.
If setup fails after launching a new emulator, OMD terminates only that emulator
by syncing the guest and requesting Android power-off first, then falling back
to console shutdown and its scoped process group if needed. It keeps the log for
diagnosis.

On Linux with a systemd user session, the emulator runs in its own scope
(`omd-emulator-<avd>-<port>`), so it keeps running after the terminal or agent
session that started setup ends. A new process session alone is not enough:
stopping the caller's cgroup kills every process in it. The scope still ends
with the user's systemd manager, which logind stops after the last login
session closes unless lingering is on (`loginctl enable-linger`), as it usually
is not for SSH-only users.

`./android_teardown.sh` stops and deletes only OMD's isolated AVD. Set
`BACKEND=container` to remove the named ReDroid container instead, while keeping
its data for reuse. Set `REMOVE_SDK=1` to remove OMD-owned SDK/cache state too.
It never deletes a shared SDK or `~/.android`.

## Quickstart

```bash
# iOS: confirm you're connected and inspecting, then smoke-test the runtime.
omd ios pages
omd ios diagnose
omd ios eval --probe core_smoke        # bundled, plugin-agnostic health check

# Android: same surface. The CDP forward is set up and torn down automatically.
omd android diagnose
omd android eval --probe core_smoke
```

## Command reference

`--bundle` defaults to `md.obsidian` on both platforms; pass it to target another
WebView app. Device commands take `--device` (iPhone UDID or adb serial, falling
back to `$OMD_DEVICE`, then `$ANDROID_SERIAL` on Android); with several devices
attached and none named, they exit 1 and list the attached devices instead of
guessing. Android forwards CDP over an ephemeral local port per command (pin one
with `--port`), so concurrent runs never collide.

### `omd ios <cmd>`

| Command | What it does |
|---|---|
| `pages` | List inspectable pages/webviews on the device. |
| `eval "<js>"` / `eval --probe <file\|name>` | Evaluate an async-aware JS expression (or a probe file) against the page; print JSON. |
| `command <id>` | Run an Obsidian command by id (`executeCommandById`). |
| `diagnose [--plugin <id>] [--vault <name>]` | Report runtime state (vault, platform, plugin counts); with `--plugin`, add that plugin's install/enable state and its AFC files. `--vault` picks the vault folder when there are several. |
| `deploy --plugin <id> --repo <path>` | Back up, then AFC-push the build (`main.js` + `manifest.json`, plus `styles.css` if present) into the vault, then reload. |
| `provision [--plugin <id> --repo <path>] [--open] [--remove]` | Create a scratch vault with an `.obsidian` skeleton (optionally deploy a plugin), open it, or tear it down. See [Provision](#provisioning-a-scratch-vault). |
| `verify --plugin <id> --repo <path> [--probe <file\|name>]...` | The complete verification loop in one command. See [Verify](#the-verify-loop). |
| `reload --plugin <id>` | Run `setEnable(true)`, then disable and re-enable the plugin. Exits 2 unless the plugin ends up enabled and instantiated. |
| `logs [--seconds N]` | Stream console + uncaught errors. |
| `restore [--backup <dir>] [--force] [--no-reload]` | Restore a pre-deploy backup (newest by default). `--force` allows a backup from a different device ID; `--no-reload` copies files without changing the enabled state. |
| `backups` | List local pre-deploy backups. |

### `omd android <cmd>`

| Command | What it does |
|---|---|
| `setup [--backend emulator\|container]` | Install and boot a verified Android runtime and Obsidian; the container backend supports isolated no-KVM Linux hosts. See [Android prerequisites](#android-prerequisites) for its flags and variables. |
| `pages` | List CDP targets. |
| `eval "<js>"` / `eval --probe <file\|name>` | Evaluate JS over CDP (awaitPromise by default; `--no-await` to disable). |
| `diagnose [--plugin <id>]` | Report runtime state; with `--plugin`, add that plugin's state. |
| `deploy --plugin <id> --repo <path> --vault-path <abs>` | `adb push` the build to `<vault-path>/.obsidian/plugins/<id>`, then reload. |
| `provision [--plugin <id> --repo <path>] [--open] [--remove]` | Create a scratch vault with an `.obsidian` skeleton (optionally deploy a plugin), open it, or tear it down. See [Provision](#provisioning-a-scratch-vault). |
| `verify --plugin <id> --repo <path> [--probe <file\|name>]...` | The complete verification loop in one command. See [Verify](#the-verify-loop). |
| `reload --plugin <id>` | Run `setEnable(true)`, then disable and re-enable the plugin. Exits 2 unless the plugin ends up enabled and instantiated. |
| `logs [--seconds N] [--json]` | Stream logcat lines matching Obsidian, WebView, Chromium, fatal or crash. With `--json`, emit one `{"event":"logcat","line":"..."}` object per line. |

`deploy` derives the build files from `--repo` (`main.js` at the repo root or
`build/main.js`; `manifest.json`; optional `styles.css`); override any with
`--main` / `--manifest` / `--styles`.

## How deploy / reload works

1. **Resolve the build** from `--repo` (or explicit `--main`/`--manifest`/`--styles`).
2. **iOS: back up first.** Before writing, the existing on-device plugin folder is
   pulled to `~/.obsidian-mobile-debug/backups/<device>/<vault>/<plugin>/<timestamp>/`
   and byte-verified against the device (skip with `--no-backup`). Android has no
   backup path - see Safety.
3. **Push the files.** iOS uses AFC `set_file_contents` and re-reads every file to
   confirm byte count + SHA-256 match; Android uses `adb push`. A `.hotreload`
   marker is written (iOS) so pjeby's Hot Reload can watch it.
4. **Load + enable.** `app.plugins.loadManifests()` (so a newly-added manifest is
   registered), then disable -> `enablePluginAndSave` (falling back to
   `enablePlugin`). `app.plugins.setEnable(true)` runs first because Restricted
   Mode adds the id to the enabled list but won't instantiate the plugin.
5. **Verify.** The runtime state after deploy is printed; a non-instantiated plugin
   yields a non-zero exit code.

`reload` is just step 4 against the already-installed plugin.

## Provisioning a scratch vault

`omd <platform> provision` stands up a **disposable, isolated vault on the
device** so a verification loop never runs against real notes - the on-device
mirror of the desktop runner's `provision` step (obsidian-e2e). It lays down a
minimal `.obsidian` skeleton, optionally deploys a plugin into it, and can switch
Obsidian into the vault for you.

```bash
# Create the default scratch vault (name: omd-scratch) and open it in the app.
omd android provision --open
omd ios provision --open

# Provision WITH a plugin already deployed + enabled, seeding its data.json.
omd android provision --plugin my-plugin --repo ../my-plugin \
  --data ./seed.json --open
# ...then instantiate it (disables Restricted Mode on Android):
omd android reload --plugin my-plugin

# Tear the scratch vault back down.
omd android provision --remove
```

**What it writes** (mirrors the desktop runner exactly): `.obsidian/app.json`,
`appearance.json`, `core-plugins.json`, `community-plugins.json` (listing the
`--plugin` so it is enabled), a split `workspace.json`, and - with `--plugin
--repo` - the plugin's `main.js` / `manifest.json` / `styles.css` plus a seeded
`data.json` (`--data <file>`).

**Where it writes.** iOS goes through AFC into the app's documents container at
`/Documents/<vault>/`. Android writes under `--vault-root` (default
`/storage/emulated/0/Documents`, the emulator layout), so the vault is
`/storage/emulated/0/Documents/<vault>`.

**Idempotent.** A re-run only fills in missing files and never overwrites an
existing `data.json` (your seeded document survives), matching the desktop
runner's write-if-missing semantics. `community-plugins.json` is the one file
rewritten every run, so the enable list stays authoritative even after a partial
prior run.

**Opening the vault (`--open`).** Mobile Obsidian has no by-name "open this
vault" JS API; `app.openVaultChooser` only clears the current selection and
reloads to the chooser UI. What it revealed is that the open vault is recorded in
`localStorage` - `mobile-selected-vault` (an absolute path) plus a
`mobile-external-vaults` registry. `--open` registers the scratch vault's path,
selects it, and reloads Obsidian into it (over CDP on Android, over the Web
Inspector on iOS). On iOS the sandbox-absolute path is derived from the
currently-open vault, so a vault must already be open once. On Android a fresh
install works too: Obsidian only opens a vault in shared storage with All files
access, so `--open` grants it over adb (`appops set --uid <pkg>
MANAGE_EXTERNAL_STORAGE allow`) when it is missing, reports `allFilesAccess`,
and waits until the vault is actually open. Without `--open` the
command prints the manual step (vault switcher -> Manage vaults). After opening a
vault that carries a plugin, run `omd <platform> reload --plugin <id>` to
instantiate it (`reload` turns Restricted Mode off on both platforms).

**No Trust prompt.** Obsidian mobile normally shows a manual "Trust vault"
prompt the first time it opens an unknown vault whose `community-plugins.json`
lists plugins. When `--open` carries a `--plugin`, the vault is pre-trusted by
writing the same per-vault localStorage flag the Trust button would set
(`enable-plugin-<vault-path>`), so the switch is fully hands-off. Restoring or
opening a user's own vault never touches their trust decision.

**Safety.** Provisioning recognizes `test`, `scratch`, `debug` and `sandbox` as
separate words, including in `MyScratchVault`. A name like `Latest` needs
`--confirm-real-vault` or an exact `--test-vault` match. Vault names and plugin
IDs must each be a single path segment.

**Deletion.** Only use `omd-scratch` and names ending in `-omd-scratch` for
disposable vaults. Both `--remove` and `verify --cleanup` can delete the entire
directory, including pre-existing contents. They accept only those names,
even with `--confirm-real-vault`. Keep Obsidian running with another vault open.

## The verify loop

`omd <platform> verify` runs the complete plugin verification loop the
primitives above compose by hand - one command, one owned inspector/CDP
transport, one structured JSON summary:

```bash
omd ios verify \
  --plugin my-plugin \
  --repo ../my-plugin \
  --probe core_smoke \
  --probe ./probes/my_check.js \
  --logs-seconds 10 \
  --cleanup
```

It diagnoses the runtime, provisions a plugin-namespaced scratch vault
(`<plugin>-omd-scratch`; artifacts hash-verified on iOS), switches Obsidian
into it hands-off (the scratch vault is pre-trusted, so no manual "Trust
vault" prompt), enables the plugin and asserts it is enabled + instantiated, runs
each `--probe` while capturing every console argument on the same session
(no second process contending for the inspector), optionally keeps capturing
for `--logs-seconds`, then restores the original vault (skip with
`--keep-vault`) and - with `--cleanup`, only after a verified restore -
removes the scratch vault, deregistering it from the vault switcher and
dropping its trust flag. Right before deleting, cleanup re-reads the vault
path Obsidian has selected and skips the delete (exit `2`) if it is still the
scratch vault. `--cleanup` refuses to start when Obsidian is already in the
scratch vault, since there would be no other vault to restore to: open another
vault first, or use `--keep-vault`. On Android a run can start with no vault
open (a fresh install on onboarding): it grants All files access like
`provision --open`, and restoring returns Obsidian to the no-vault screen.

Exit codes: `0` when every assertion passed, `2` when an assertion failed (a
probe returned `ok:false` or threw, the plugin did not instantiate, artifact
verification failed), `1` on transport/tool failure. On a transport failure
after the vault switch, a best-effort restore still runs and the partial
summary is printed. The summary records each step's evidence: original and
scratch vault identities (name, path, storage kind), pushed-artifact hashes,
runtime plugin state, per-probe results with captured console events and
durations, and restore/cleanup status - so an agent or CI can consume a
single JSON document as proof.

## Safety model

The phone vault is real data. Guards, strongest first:

- **`--confirm-real-vault`.** `deploy` and `reload` refuse to touch a vault whose
  name lacks a test word (one of `test`, `scratch`,
  `debug`, `sandbox`) unless you pass `--confirm-real-vault`, or whitelist the
  exact name with `--test-vault <name>`.
- **Open-vault match (iOS/Android deploy).** Deploy refuses unless the vault open
  in the WebView is the same one the files are being written to, so you can't push
  into a background vault by accident. Android compares the runtime base path
  with `--vault-path` using `adb shell realpath` and refuses an unknown path.
- **Backup + byte-verify (iOS).** Every deploy snapshots the existing plugin
  folder and verifies it before writing, and verifies each pushed file after.
  `restore` checks the device ID, vault path and local files against the backup
  manifest. It verifies the staged copy on the phone before swapping folders
  and attempts rollback if the swap fails. A backup recording no previous
  plugin directory removes the installed directory.
- **Android has no backup/restore path.** `adb push` is not snapshot-verified, so
  Android `deploy` is intended for a **disposable scratch vault** and always
  requires the confirm flag for a non-test-named vault.
- **Whole-vault deletion** requires an OMD scratch name and a closed vault.
  See [Provision](#provisioning-a-scratch-vault).

Set `OMD_BACKUP_DIR` to relocate the backup root.

## Agent usage

Everything prints JSON to stdout, and exit codes are meaningful:

- **`0`** - success.
- **`1`** - usage/connection/device error. The message on stderr names the fix;
  with `--json` it is a `{"ok": false, "error": "..."}` object.
- **`2`** - the command ran but the result is a failure: an `eval`/probe that
  returned `{ "ok": false, ... }`, or a `deploy`/`reload` where the plugin
  didn't end up enabled and instantiated.

So a probe doubles as a CI/agent gate:

```bash
omd ios eval --probe ./probes/my_check.js || echo "probe failed"
```

Write probes as `.js` files (a bare expression or an async IIFE) and pass them
with `--probe`. A path wins; otherwise the name resolves against the bundled
probes. `core_smoke` is bundled as a plugin-agnostic starting point - see
`src/obsidian_mobile_debug/probes/core_smoke.js`. The iOS eval transfers the
source base64-chunked and awaits it via a stash-and-poll runner, so large,
multi-statement probes work despite WebKit's `runtime_evaluate` quirks.

## Examples

`examples/` holds the original plugin-specific scratch scripts (the PodNotes OOM
campaign, provider surveys, the Waypoint watcher-storm validator). They predate
the CLI and are kept as recipes. `examples/README.md` describes each one and
what the Android trace showed about the OOM.

## Development

```bash
uv sync --locked
uv run --locked pytest -q
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked ty check src tests
uv run --locked --extra ios pytest -q
```

## Key learnings / gotchas

- **No remote-debugging port on iOS.** Use `pymobiledevice3`'s `webinspector`
  (iOS 17+); `ios-webkit-debug-proxy` is dead on modern iOS.
- **Push files via AFC, not JS.** Injecting a 350 KB `main.js` as a JS string
  through the inspector is painfully slow / hangs. AFC (`house_arrest`
  `set_file_contents`) is fast and robust. The vault is at
  `/Documents/<vault>/.obsidian/plugins/<id>/`.
- **Reload = disable + enable.** `app.plugins.disablePlugin(id)` then
  `enablePluginAndSave(id)` (or `enablePlugin`). After writing files, call
  `app.plugins.loadManifests()` first so a newly-added manifest is registered.
- **Android Restricted Mode blocks community plugins.** `enablePlugin` adds to
  the list but won't instantiate. Run `app.plugins.setEnable(true)` first (deploy
  and reload do this for you).
- **`app.vault.adapter.appendBinary` exists at runtime** on the mobile
  CapacitorAdapter (and desktop), though it's missing from Obsidian's public
  `DataAdapter` types. It's the key to streaming large downloads to disk in
  chunks (write first chunk with `writeBinary`, append the rest) instead of
  buffering the whole file in memory - which was the OOM root cause.
- **iOS eval quirk:** the bundled pymobiledevice3's `runtime_evaluate(return_by_value=True)`
  throws `KeyError: 'preview'` on JS `null`. Work around it by `JSON.stringify`-ing
  on the device side and `json.loads`-ing back.
- **Async eval:** WebKit doesn't reliably await promises via `runtime_evaluate`, so
  `ev()` uses a base64-chunk + stash-and-poll pattern (`window.__omd_r`) to resolve
  async results.
- **iOS crash signal:** when the WebView content process is OOM-killed, the
  inspector session goes unreachable - that's the observable. Device crash logs
  (`pymobiledevice3 crash ls`, look for `JetsamEvent`) corroborate native kills.
- **Android vault paths vary.** App-storage vaults live at
  `/sdcard/Android/data/md.obsidian/files/<vault>`; a `/sdcard/Documents/<vault>`
  scratch vault is easier to `adb push` into. Pass the absolute path via
  `--vault-path`.
- **Don't pin a well-known CDP port.** Other Electron apps often use 9222, so
  `omd` lets adb pick a free port for each command instead.
