# Examples - historical campaign scripts

These scripts predate the `omd` CLI. They are the plugin-specific scratch tools
that the generalized CLI was distilled from, kept close to as written because each one
documents a real on-device debugging campaign (mostly the PodNotes mobile OOM
investigation). They are **recipes, not supported entry points** - for everyday
work use `omd ios ...` / `omd android ...` instead.

Run them from the repo root in the locked project environment, e.g.:

```bash
PODNOTES_REPO=/path/to/PodNotes uv run --locked python examples/podnotes_ios.py diagnose
uv run --locked python examples/android_dl_monitor.py
```

## What each one is

- **`podnotes_ios.py`** - the original iOS harness with `BUNDLE` and `PLUGIN_ID`
  hardcoded at the top and the plugin checkout read from `PODNOTES_REPO`
  (default: the current directory), plus two download-specific commands used to
  chase the OOM bug: `repro [--count N]` (stack concurrent downloads to force the crash) and
  `verify` (fire one download and watch the on-disk file grow chunk-by-chunk).
  The template for how to write plugin-specific reproduction commands.
- **`obsidian_inspect_demo.py`** - read-only first-contact smoke test: connect and
  print vault name, file counts, plugins, dark mode, recent notes.
- **`afc_discover.py`** - list the app's `/Documents` container over AFC and locate
  the vault dir that contains `.obsidian`. Use when the vault layout is unknown.
- **`provider_matrix.py`** - survey many podcast hosts (redirect depth, Range
  support, size) via the iTunes Search API, so download tests do not overfit to
  one CDN. Provider-agnostic.
- **`android_dl_monitor.py`** / **`android_timed_download.py`** - PodNotes-specific
  Android download harnesses: fire a download and trace `performance.memory` +
  on-disk growth + wall-time + crash over CDP.
- **`android_waypoint_validate.py`** - instruments the vault event bus
  (`vault.on('create'|'modify'|...)`), fires one download, and reports crash /
  byte-perfection / leftover temp files. Built to prove the PodNotes x Waypoint
  watcher-storm crash and its fix; run it across the provider matrix, old vs new
  build, watcher plugin off vs on.

## Porting a recipe to the CLI

Most of what these scripts do is now one `omd` command:

- connect + eval JS  ->  `omd ios eval '<js>'` / `omd android eval '<js>'`
- deploy a build     ->  `omd ios deploy --plugin <id> --repo <path> --vault <name>`
- reload a plugin     ->  `omd ios reload --plugin <id>`
- stream logs/errors  ->  `omd ios logs` / `omd android logs`

The parts that stay plugin-specific (driving a plugin's own API to reproduce a
bug, tracing `performance.memory` around a download) are exactly what a **probe**
is for: put the JS in a `.js` file and run `omd ios eval --probe my_probe.js`.
See `src/obsidian_mobile_debug/probes/core_smoke.js` for the shape.

## What the Android trace settled (2026-06)

In a **clean** vault the streamed download is memory-clean on Android -
`appendBinary` is O(1), JS heap stays flat (~22 MB) through a 47-155 MB download,
no crash. That clean-vault result is also what made the real bug *hard* to see:
the reported crash only reproduces with a **vault-watcher plugin installed**.
Appending each chunk to the final vault path fires ~1 create + ~11 modify events
on the growing file; Waypoint (and any `vault.on('modify')` plugin - Dataview,
Obsidian Git) calls `cachedRead` on each event with no extension filter, loading
the growing media file into memory over and over -> OOM. PodNotes 2.17.2 fixes it
by streaming to a dot-prefixed temp (which Obsidian keeps out of the file index,
so it fires zero watcher events) then `adapter.rename`-ing it into place. The
`examples/android_waypoint_validate.py` recipe measured the event count drop from
~12 to 1 and the crash disappearing with Waypoint enabled.
