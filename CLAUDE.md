# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

A native Rust desktop application (eframe/egui) for VHS digitization: live capture
monitoring, a file library with per-category pipeline actions, embedded mpv
playback, and AI upscaling with resumable segment-checkpoint tracking. It's one of
three sibling projects forked from a former monorepo:

- **`vhs-gui`** (this repo) — the GUI, self-contained.
- **[`vhs-cli`](https://github.com/RyanEiri/vhs-cli)** — the bash pipeline scripts,
  for terminal/standalone use. Independent of this repo — no shared code, and the
  GUI calls none of its scripts. The ignored golden tests compare the native code with
  the real scripts, so they need a vhs-cli checkout beside this one.
- **[`plex-reencoder`](https://github.com/RyanEiri/plex-reencoder)** — unrelated
  Plex library tooling, no relationship to this repo.

All three expect to live as siblings under `~/Videos/` (`~/Videos/vhs-gui/`,
`~/Videos/vhs-cli/`, `~/Videos/plex-reencoder/`), alongside data directories
(`captures/`, `logs/`, `vhs_upscale_work/`) that belong to none of them — `src/
config.rs` references them by absolute path.

**Self-contained.** Every pipeline operation is native Rust spawning the underlying
tool directly (ffmpeg, `vspipe`, Real-ESRGAN). Do not add a dependency on a vhs-cli
script or a `Command::new("bash").arg(script)` call site.

## Build & Launch

```bash
cd vhs-gui && cargo build            # debug
DISPLAY=:0 ./target/debug/vhs-gui
```

## Architecture

- **`src/app.rs`** — shell: owns `Config`, `MpvView`, `MonitorPanel`, `UpscalePanel`,
  `ViewMode`, debounced settings persistence. Layout (redesign phase 2): a full-width status bar
  (`panels/status_bar.rs`), a 56 px labelled rail (Capture, Library, Upscale | Tools, Folders, About), a 40 px
  per-view toolbar, side panels (Capture: V4L2 input; Library: file list and actions; Upscale: settings
  behind the toolbar's Settings toggle) and the central area. The status bar is the one place that shows a
  running capture (REC chip) or job (stage, progress, time left, Pause, Stop after seg, Cancel…) in every
  view. `src/status.rs` holds its pure state: `Confirm` (a control armed by its first click, disarmed
  by Escape, the safe button or 4 s; used by job Cancel, Stop Capture, Stop it via
  `status_bar::confirm_button`) and `TimeLeft` (rate estimate over the last two minutes, shown only once
  stable). A saved `upscale` view opens the Library unless an upscale is running (`ViewMode::at_startup`);
  starting an upscale switches to the Upscale view.
- **`src/pipeline.rs`** — `PipelineJob`: spawns a job (`start_native_single`, `start_native_pipe`,
  `start_native_sequence`),
  always with `.process_group(0)` so `killpg()` never reaches vhs-gui itself; tails
  its log for ffmpeg `frame=`/`time=` progress (**time-based progress**, not
  frame-based — robust to fps changes from QTGMC/VDecimate), and exposes
  pause/resume/cancel via `killpg(SIGSTOP/SIGCONT/SIGINT)`. Upscale jobs additionally
  track segment-checkpoint counts off disk (`with_upscale_tracking`) for dual
  progress bars and resumability. Success/failure today is inferred by output-file
  existence (no exit-code inspection yet — an ongoing improvement, see the
  native-port work). An upscale job outlives the GUI that started it — `on_exit`
  doesn't cancel it, and a later vhs-gui process can find one still running via
  `PipelineJob::check_lock`/`attach_running` (reads `vhs_upscale.sh`'s own
  `WORK_DIR/upscale.pgid`, written by the script or the native worker) and reattach for progress display and Cancel, instead of
  racing a second Real-ESRGAN process against the same checkpoint segments.
  `check_lock` only trusts the pid if it is a process-group leader whose
  `/proc/<pid>/cmdline` names a `vhs_upscale*.sh` script or the `upscale-worker` subcommand (a SIGKILLed script leaves
  a stale pgid file whose pid can be reused); a failing lock is deleted. Reattach
  takes the segment length from the running job's `WORK_DIR/run_config.txt`
  (`SEG_SECONDS`), not the UI slider.
- **`src/panels/monitor.rs`** + **`src/capture.rs`** — capture state machine (its UI is the Session block at the top of the Capture side panel, `MonitorPanel::show_session`: Idle/Monitoring, Releasing, Recording and the orphan block, above the collapsible V4L2 Input section; while recording the Capture toolbar turns red) (`Idle →
  Monitoring → Releasing → Capturing`). mpv never opens `/dev/video`: `monitor_feed::MonitorFeed` is
  a small ffmpeg that reads the grabber and sends the preview mpv plays over UDP; Releasing waits
  until it has exited (mpv's `idle` is not a signal that the device is free). Closing mpv's own V4L2
  source crashed the GUI (libavdevice buffer-release callback after the device closed; see
  ROADMAP.md), which is why.
  `CaptureController` spawns ffmpeg directly (formerly `vhs_capture_ffmpeg.sh`) in its own
  process group, with stderr going straight to `logs/<prefix>_<ts>.ffmpeg.log` so a capture and
  its log survive the GUI dying. `CaptureSettings` holds the hardware/codec settings: compiled-in
  defaults equal to the shipped archival `capture.env`, with the active slot's
  `~/Videos/ffmpeg-current/capture.env` applied over them. `ffmpeg_args` is pure and compared with
  the real script by the ignored `matches_the_bash_script` test (read its safety notes before
  changing it: it once started a real capture). Capture length is enforced by a re-armable SIGINT
  timer (`arm_stop_timer`) that only signals the live process group (`signal_if_live`): the "Cap"
  field arms it at capture start and "Stop after"/Set re-arms it up or down at any time. ffmpeg
  itself runs with a fixed 6 h `-t` backstop (`FFMPEG_HARD_SAFETY_CAP`) because its own `-t` can't
  be changed once running; "Cap" is disabled while capturing. Progress is read from the last 8 KiB
  of the log, split on `\r` as well as `\n`. A capture outlives a GUI crash by design (own process
  group, 6 h backstop), so `find_orphans` scans `/proc` for capture ffmpegs this process did not
  start (program `ffmpeg`, `-f v4l2` input, `.mkv` output); the monitor panel shows a banner with
  Reattach (`CaptureController::adopt`, group leaders only) and Stop it, and replaces Monitor/Start
  Capture while one is running because it holds the grabber. `logs/capture.pgid` is written for
  manual stops (`kill -INT -$(cat ~/Videos/logs/capture.pgid)`).
- **`src/panels/upscale.rs`** — file library, per-`FileKind` action buttons
  (`launch_pipeline`/`launch_upscale`), upscale settings panel, before/after preview.
- **`src/library.rs`** — categorizes files into Viewer / EditMasterVD / EditMaster /
  Stabilized / Archival by directory + filename pattern (no probing).
  It also draws the list (redesign phase 4): a folding header per section with a count (a section the
  user opened or closed is saved in the settings; otherwise only the section holding the selection is
  open) and 24 px rows with the section's prefix dropped and the middle of long names elided
  (`elide_middle`; the full name is the hover text and shows in the toolbar).
- **`src/panels/actions.rs`** — what each file category offers, as data (`groups`): titled groups with a
  recommended next step (a filled button, or two outlined ones for an Edit Master, none for Stabilized),
  plus the drawing (`show_groups`, the two-line next-step button, `inline_header`). A test keeps every
  pre-redesign action present. `UpscalePanel::run_action` maps an `ActionId` to the same launch calls
  as before. The action region sits in a bottom panel under the list and shows either the groups or one
  inline panel (`Inline`: Trash, Rename, Audio Cleanup, Letterbox) that replaces them; Move to Trash… is
  in the Library toolbar.
- **Upscale view** (`UpscalePanel::show_central`): while a job runs, a large block (Segment x of y, %, time left from the status bar's `TimeLeft`, overall and segment bars, Pause / Stop after Segment / Cancel… via `confirm_button`) over the before/after frames at their own aspect. Controls stack under the block below 700 px of width; everything scales 1.8x above 1500 px. The Settings panel is open by default (toolbar toggle closes it); Backend is a two-segment toggle in it.
- **`src/v4l2.rs`** — the native-Rust precedent to imitate for future ports: raw
  `libc::ioctl` (`VIDIOC_G_CTRL`/`VIDIOC_S_CTRL`), no subprocess, fd owned by a
  dedicated background thread reached via a bounded channel so the UI thread never
  blocks on a slow USB control transfer. This replaced an earlier `v4l2-ctl`
  subprocess-based implementation.
- **`src/config.rs`** — all hardcoded paths (data dirs,
  `upscale_work_root()` on a separate scratch drive).
- **`src/settings.rs`** / **`src/persist.rs`** — upscale knobs (backend, model,
  scale, CRUSH/BRIGHTNESS presets; Luma Crush is None, Small, Soft knee, Medium or Heavy,
  where Soft knee curves the blacks down smoothly instead of cutting them to 0, adds no brightness
  and is the only preset the old scripts do not have) and TOML settings persistence. A model with a
  fixed native scale (e.g. `VHS-Sharpen-1x`) locks the internal scale, and
  `clamp_final_scale` keeps Final Scale something the scripts accept (<= and a
  divisor of the internal scale); both run at launch, not just in the panel.
- **`src/tools.rs`** + **`src/panels/tools.rs`** — the single resolver for external tools
  (`Tool`, `resolve`, `require`, `command`; order: `VHS_GUI_<TOOL>` override, the private
  VapourSynth environment (`vspipe` only), bundled dir, `/usr/bin`, `~/bin`+`PATH`) and the background startup check behind the Tools window and the
  toolbar warning. Never hardcode `/usr/bin/<tool>` or call `Command::new("ffmpeg")`; use
  `tools::command(Tool::X)` or `tools::require(Tool::X)?` before spawning. `/usr/bin` precedes
  `PATH` on purpose: `/usr/local/bin/ffmpeg` is the DeckLink build and must not be picked up here.
- **`src/denoise.rs`** — native port of `vhs_denoise.sh` + `denoise.sh` (Denoise button): a three-step
  `SeqStep` sequence (extract WAV, `sox norm -2`, remux) built by the pure `steps`, sharing
  `extract_full_args`/`remux_args` with `audio_cleanup.rs`. Denoise+QTGMC is this job with QTGMC chained
  after it by `UpscalePanel::chain_after` (see `chained_next`). Its work files (and Audio Cleanup's) go in a hidden dir beside the output, not `/tmp`, which is
  RAM-backed (`audio_cleanup::unique_work_dir`); every sox step goes through `checked_sox_step` because
  SoX_ng exits 0 after `sox FAIL`. The ignored `matches_the_bash_script`
  test compares against the real script with stub tools; rerun it after changes.
- **`src/upscale/`** — the native upscale engine (all three variants; the bash-script engine and its
  setting are gone). `plan.rs` is pure: segment math, output size, filter chains, the
  `run_config.txt` fingerprint (byte for byte as the scripts write it) and every command's arguments.
  `engine.rs` runs them (`Binaries` are injected so tests use stubs); a segment is encoded into
  `seg_part/` and renamed into `segments/` only after its frame count checks out. `worker.rs` is
  `vhs-gui upscale-worker JOB.toml`, decided in `main()` before any GUI setup: it runs detached in its
  own process group (`upscale::start_worker`, via `/proc/self/exe`), writes `upscale.pgid`, refuses a
  second worker on the same work dir, and treats SIGINT/SIGTERM as cancel (exit 130). Pause/resume are
  SIGSTOP/SIGCONT to the group. `testkit.rs` + `tests/support/stub.py` are stub ffmpeg/ffprobe/upscaler
  programs; the ignored golden test compares the engine with the real script, and
  `tests/upscale_equivalence.rs` (ignored, needs the GPU) compares real outputs. Read
  `docs/upscale-engine-design.md` before changing any of it.
- **`src/theme.rs`** + **`src/icons.rs`** + **`assets/fonts/`** — the redesign's tokens (from the Claude Design
  handoff): colours by role (`theme::color::*`), sizes, text styles, button/badge/progress helpers, and the
  Phosphor icon constants. `install_fonts(bundled_fonts())` and `apply` run once in `App::new`. Panels use
  these, never a literal `Color32` or an emoji glyph; a test (`theme::tests`) scans `app.rs`, `v4l2.rs`,
  `library.rs` and `panels/` for them (`mpv_view.rs` draws its own on-video display and is exempt).
- **`src/panels/notice.rs`** — what an ended job leaves behind: a red banner above the status bar for a failure (names the job, whose label carries the file, and its log path or, for a reattached job, the log folder; Open log via `xdg-open`; stays until dismissed) and an 8 s toast with Show for a success. `UpscalePanel::poll` reports the ended job via `take_finished`; `Notices::push`/`expire` are pure and tested. A job that fails to *start* still only reaches the status line.
- **`src/vs_setup.rs`** — the Tools window's "Set up VapourSynth": a five-step `SeqStep` job (create a venv
  in `~/.local/share/vhs-gui/vapoursynth`, `pip install --require-hashes --only-binary=:all: --no-deps`
  from `assets/vs/requirements.txt`, download `havsfunc.py` at a pinned commit and sha256, `vapoursynth
  config`, import check). `tools::SearchPath.private` puts that environment's `vspipe` ahead of
  `/usr/bin`, and `vs_stack` looks for modules in its `site-packages`. Regenerate the wheel pins with
  `scripts/pin-vs-requirements.py`; change the havsfunc pin only after QTGMC has been run with the new
  file (in a container).
- **`scripts/package-deb.sh`** + **`packaging/`** — builds the `.deb` (release binary, desktop entry, icon,
  man page `packaging/vhs-gui.1` (keep its flags, environment variables, files and exit codes in step with `main.rs`, `tools.rs` and `upscale/worker.rs`),
  licences, and the three plugin libraries from `scripts/build-vs-plugins.sh` in
  `/usr/lib/vhs-gui/vs-plugins`). Plugin search order lives in both `assets/vs/vhs_plugins.py`
  (`_DEFAULT_DIRS`) and `vs_stack::default_plugin_dirs`; a test keeps them in step.
- **`src/crop.rs`** + **`src/panels/letterbox.rs`** — letterbox detection (Detect Letterbox under Edit
  Master rows). `CropScan` samples about 30 points with ffmpeg `cropdetect` on a background thread (the
  `QuietSpotScan` pattern); `decide` crops only when at least 80% of usable samples agree on picture
  height and top line, and only vertically (dark scenes make the detected width unreliable). Mixed
  files are reported and left uncropped. The crop goes in front of the upscale pre-filter chain
  (`JobSpec.crop`, native engine only) and before the Viewer Encode scale. Results are kept in memory,
  per file.
- **`src/viewer_encode.rs`** — native port of `vhs_viewer_encode.sh` (Viewer Encode button). `plan` picks
  the SD/VHS or HD preset from the source height (`Plan::with_crop` adds a letterbox crop; `sd_cfr` keeps a 24 fps film master at 24 and a 25 fps source at 25, other SD rates are 30000/1001), `ffmpeg_args` builds the argument list as a pure
  function, `launch` returns `Started(job, output)` or `Exists(path)` (an existing viewer copy is never
  overwritten). The ignored `matches_the_bash_script` test runs the real script with stub ffmpeg/ffprobe
  and compares arguments; rerun it after any change here.
- **`src/monitor_feed.rs`** — the live monitor's source: `feed_args` (the capture's video input plus
  its UDP preview encode) and `MonitorFeed` (own process group; `PR_SET_PDEATHSIG` so the kernel
  terminates it if the GUI dies, unlike a capture; `stop` = SIGINT, `kill` = SIGKILL, reaped by
  `poll`). Ignored hardware tests check the stream and the monitor-capture-monitor handoff on the
  real grabber (GUI must be closed).
- **`src/vs_stack.rs`** — presence check (not import) for the VapourSynth plugins and the two Python
  modules the scripts need (`havsfunc`, `vsutil`); feeds the Tools window and toolbar warning. Keep
  `NEEDS` in step with the `vhs_plugins.load(...)` calls in `assets/vs/*.vpy`. It also accepts R81's
  plugin names (`mvtools.so`, `znedi3.so`, `vivtc.so`) and the plugin folder next to a pip `vspipe`.
  `mvsfunc`, `adjust`, `nnedi3_resample` are deliberately absent (havsfunc imports them only in
  functions we never call; they have no licence to ship).
- **`tools/realesrgan-rocm/`** — source of the ROCm upscaler (`driver.py`, `requirements.txt`, the
  `realesrgan-rocm` shim). Installed by hand into `~/opt/realesrgan-rocm` and `~/bin` per
  `docs/INSTALL.md`; the app calls the installed shim, not these files.
- **`src/vs_assets.rs`** + **`assets/vs/`** — the VapourSynth scripts (`qtgmc`, `ivtc`, `ivtc_decombed`,
  `field_align`, `vdecimate` `.vpy` and the `vhs_plugins.py` plugin loader) embedded with
  `include_str!`. `materialize()` writes them to `$XDG_CACHE_HOME/vhs-gui/vs/<content-hash>/` and
  `vs_ops` runs vspipe from there with that dir first on `PYTHONPATH`. Plugins are looked up by file
  name (`VS_PLUGIN_DIRS` overrides), never by absolute path. `havsfunc` (Unlicense) and `vsutil` (MIT) are
  not embedded: they come from `~/.local/share/vsrepo/py` or from the environment `vs_setup` builds;
  `vhs_plugins.prepare_havsfunc` makes havsfunc call znedi3 on R81 and gives it a stand-in for a missing
  `eedi3m` (see ROADMAP.md).
- **`src/mpv_view.rs`** — `MpvView` owns the leaked `&'static Mpv` and its
  `RenderContext`, GL thread only. Its `Drop` replaces the repaint callback with a
  zero-sized no-op before the context is freed: `libmpv2` frees the callback's
  closure *before* `mpv_render_context_free`, and mpv can still fire it from a
  decoder thread meanwhile (this segfaulted the app on exit). Keep the no-op
  zero-sized.

## Key Design Patterns

- **Time-based progress**, not frame-based (see `pipeline.rs`).
- **`.process_group(0)`** on every spawned job so signaling a job's process group
  never reaches the GUI process itself.
- **No PGID files for directly-held children.** `PipelineJob` and `CaptureController` signal
  via the live `Child`'s pid directly. A PGID file (a bash script's `trap ... EXIT`) is only
  *read* by the GUI, and only for a reattached upscale job (see `pipeline.rs` above), where the GUI
  holds no handle because the job outlived the process that started it. The native upscale worker
  writes its own `upscale.pgid` (it is the job, not the GUI) and `check_lock` accepts either kind.
- **`~/bin` is prepended to PATH** on every spawn so user-installed tools
  (`realesrgan-rocm`, etc.) resolve even from a desktop-launched session.
- **Work dirs are deleted only after output-file existence is confirmed** — the
  de-facto success check throughout, in the absence of exit-code inspection.
- **`on_exit` doesn't cancel the upscale job.** It used to, but that made the
  GUI's own stability a single point of failure for a multi-hour GPU job —
  `on_exit` fires on any event-loop shutdown, not just a deliberate quit, and
  can't tell the two apart. The job is process-group-isolated and
  checkpoint-resumable already, so leaving it running is strictly safer; Cancel
  and Stop-after-Segment in the UI remain the explicit way to stop one.

## Versioning

Tags: `v0.1.0` (single-view build), `v0.2.0` (dual-panel Monitor/Upscale rework),
`v0.3.3` (upscale jobs survive/reattach across GUI restarts), `v0.3.4` (native
Audio Cleanup for Edit Master/VD/Viewer -- hum notch, noisered, two-pass
loudnorm, and a "Find Quiet Spot" noise-sample-window scan; see
`start_native_sequence`/`SeqStep` in `pipeline.rs` for the underlying job shape),
`v0.3.5` (live-extendable capture Cap timer with a 6 h ffmpeg backstop, hardened
upscale reattach, Final Scale clamped to the model's internal scale, and a fix for
the segfault on exit from a freed mpv update callback), `v0.4.0` (self-contained: no bash
scripts, native upscale engine only, letterbox crop, the "Set up VapourSynth" button, and
`.deb` packages for Ubuntu 24.04 and 26.04), `v0.5.0` (the UI redesign: status bar, labelled rail,
redesigned Capture/Library/Upscale views, failure banner and success toast; a user-stopped job is
"stopped", not failed; changed upscale settings ask before discarding earlier segments).
System install: the `.deb` (`/usr/bin/vhs-gui`, `/usr/share/applications/vhs-gui.desktop`,
plugins in `/usr/lib/vhs-gui/vs-plugins`). `install-desktop.sh` is the older hand install
into `/usr/local/bin` and `~/.local/share/applications`; remove those when using the package.
Release process: bump `Cargo.toml` (and `Cargo.lock` via `cargo check`) → merge into `main` →
tag → `scripts/package-deb.sh --container 24.04` and `26.04` from the tagged commit →
attach both `.deb` files to the GitHub release.

`[profile.release]` sets `strip = true` — the installed production binary has no
symbols. A crash address from `dmesg`/`journalctl` won't resolve against it. To
debug a real crash, build a temporary symbol-retaining binary (unset `strip`, or
use the debug profile) rather than trying to resolve addresses against the stripped
release build.
