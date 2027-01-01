# oma-use

**Fast, zero-dependency Computer Use CLI + Agent Skill for [Omarchy](https://omarchy.org) Linux (Hyprland + Wayland).** See [CHANGELOG.md](CHANGELOG.md) for recent updates and release notes.

![oma-use — 20ms atomic Hyprland tiling & isolated hidden Wayland display](assets/preview.png)

Two flagship capabilities in one tiny Bash + `jq` toolkit (zero Python venvs, zero Rust builds, zero root, **zero MCP context-window tax**):

1. **Zero-Interruption Hidden Background Display (`oma-use bg`) + Native Omarchy Top-Bar Hover-Peek Widget:** Give background agents their **own Wayland display, own virtual mouse cursor, own keyboard, own clipboard, own private D-Bus + isolated AT-SPI2 accessibility bus, and isolated Chromium/Firefox profiles**. A native Omarchy Quickshell bar plugin (`itskaitou.oma-use`) stays invisible when idle (0% CPU, zero polling) and lights up (`󱄄 2`) whenever a background agent is active — hover to open a **live-refreshing preview card** with quick **Pop Out / Clean / Stop** controls.
2. **20ms 1-Frame Atomic Tiling & Zero-Root Live Desktop Control (`oma-use`):** Inspect your live desktop in 1 call (`state`), execute complex multi-window rearranges in a single ~20ms `hyprctl --batch` compositor frame without stealing focus (`batch`), click/scroll/drag via native `zwlr_virtual_pointer_v1` with zero `ydotool`/sudo, overlay pixel grids (`shot --grid`), record persistent multi-turn 60fps videos (`record`), and search live Omarchy commands & Hyprland Lua bindings (`find`).

## Benchmark: Complex 8-Op Rearrange + Restore (16 Hyprland Ops)

| Method | Wall time | Compositor frames | Focus theft |
|---|---:|---:|---|
| Individual `hyprctl dispatch` agent turns | **2m 17s** (16 turns) | 16+ animated steps | Focus jumps every step |
| **`oma-use batch`** | **~20ms** (`23ms` forward, `18ms` back) | **1 atomic frame** | **Zero** (restores focus automatically) |

## Quick Install (Zero Sudo)

```bash
curl -fsSL https://raw.githubusercontent.com/itskaitou/oma-use/main/install.sh | bash
```

Or from a local clone:

```bash
git clone https://github.com/itskaitou/oma-use.git
cd oma-use
./install.sh
```

> **Note for `oma-use bg` & recording:** Core live desktop control runs on stock Omarchy packages (`hyprctl`, `jq`, `grim`, `wtype`, `wl-clipboard`, `systemd-run`). For the isolated hidden display (`oma-use bg`), install `sway` once (`omarchy pkg add sway`); for screen recording and the bar widget's live **Pop Out** peek window, install `wf-recorder` (`omarchy pkg add wf-recorder`) — or run `./install.sh --with-deps`.

### Setting up a fresh Omarchy machine

1. **Packages.** `./install.sh --with-deps` installs what is missing, or do it yourself:
   ```bash
   omarchy pkg add sway wf-recorder python-pillow python-gobject gtk4-layer-shell at-spi2-core
   ```
   Pillow scales and masks screenshots. PyGObject with `gtk4-layer-shell` draws the on-screen notes and the agent's cursor, and with AT-SPI2 it reads apps by element.
2. **Browser, for live control.** Add one line to `~/.config/brave-flags.conf` (Chromium: `~/.config/chromium-flags.conf`) and restart the browser:
   ```
   --remote-debugging-port=9222
   ```
   Any program running under your user can then control that browser, so keep the port local.
3. **Models.** Put your servers into `~/.config/oma-use/config.toml` (all settings are [below](#safe-defaults-out-of-the-box-your-machine-your-policy)). They can run on another computer:
   ```toml
   [vlm]
   base_url = "http://gpu-box:8000/v1"
   model = "your-vision-model"

   [voice]
   asr_url = "http://gpu-box:8178/inference"
   ```
   Screenshots and voice go to these addresses, so over plain `http` use only a network you trust, such as a VPN.
4. **Voice key.** The installer sets no shortcut. For Alt+/ (tap to open or close, hold to talk), add this to `~/.config/hypr/bindings.lua`:
   ```lua
   o.bind_hold("ALT + slash", "oma-use voice", "oma-use voice trigger down", "oma-use voice released", "oma-use voice trigger up")
   ```
   Write the full path, `/home/you/.local/bin/oma-use`, if `~/.local/bin` is not on Hyprland's `PATH`.
5. **Check.** `oma-use doctor` names whatever is still missing and how to fix it.

Installs into `~/.local/bin/`, `~/.local/lib/oma-use/`, and `~/.agents/skills/oma-use/` (auto-symlinking into Claude Code, Codex, Gemini/Antigravity, and OpenCode skill directories). Never modifies `/usr/share/omarchy`. Uninstall anytime with `./uninstall.sh`.

## 1. Isolated Hidden Background Display (`oma-use bg`)

Your agent gets its own seat — **your physical cursor never moves, your keyboard focus never shifts, your clipboard stays untouched, and browsers never hijack your open tabs**:

```bash
# Start a hidden 1920x1080 Wayland display (use --session <name> for parallel agents!)
oma-use bg start --size 1920x1080
oma-use bg --session agent2 start --size 1280x720
oma-use bg sessions

# Launch any GUI app, TUI, or browser (Chromium/Firefox auto-get isolated profiles + AT-SPI2)
oma-use bg run --wait -- foot -e btop
oma-use bg run --wait -- chromium https://omarchy.org

# 1-frame atomic tiling inside the hidden display (zero touch to your live workspaces)
oma-use bg batch "swap 5 6" "resize 240 0 5" "layout splitv 6"
oma-use bg float toggle 5
oma-use bg fullscreen toggle 5

# Semantic in-window targeting, reading & deterministic waits (zero pixel guessing, zero sleeps)
oma-use bg tree                                # list clickable/editable elements [1..N] with global screen coords
oma-use bg read                                # dump visible text via AT-SPI2 (~40ms; --ocr fallback via tesseract)
oma-use bg wait --name "Manual" --timeout 10   # wait until UI element appears (or --title Q / --idle)
oma-use bg shot --som --out /tmp/som.png       # screenshot with numbered emerald [1..N] boxes + ref table
oma-use bg shot --grid 200 --out /tmp/grid.png # crisp pixel coordinate ruler overlay (PIL or stock magick)
oma-use bg click --ref 4                       # click element [4] directly from tree / --som
oma-use bg click --name "Get Omarchy"          # resolve & click by accessible name (optional --role button)
oma-use bg type --name "Search" --clear --enter "hyprland"

# Live floating PiP preview of the hidden display (watch a background agent live!)
oma-use bg peek start --size 480x360
oma-use bg peek stop

# Agent's OWN cursor (zwlr_virtual_pointer_v1 — never touches your physical pointer)
oma-use bg move 640 400
oma-use bg click 640 400                      # --button right|middle, --double
oma-use bg scroll 3 640 400                   # +down / -up
oma-use bg drag 200 300 700 300 --steps 12

# Agent's OWN keyboard & clipboard (never touches your live seat or clipboard)
oma-use bg type "hello from hidden display"
oma-use bg key ctrl+l Return
oma-use bg clip set "isolated clip" && oma-use bg clip get

# Live 60fps screenshots & video recording of the hidden display while you work
oma-use bg shot --out /tmp/bg.png
oma-use bg record start --out ~/Videos/bg-demo.mp4
oma-use bg record stop --json

# Clean up windows or tear down the hidden display
oma-use bg clean
oma-use bg stop                               # also removes its browser profile, logins included
```

The `mpv` PiP viewer uses the dedicated Wayland app ID `oma-use-peek` so compositor rules can float the preview without stealing focus from your active window.

**What goes away by itself**
- A hidden display stops after 4 hours without use: no `oma-use` command, no agent request, no recording or peek. While a program outside it is still tied to it (a shell after `eval "$(oma-use bg env)"`), it waits 24 hours. Time asleep does not count. `oma-use bg start --keep` lets one run until you stop it, `--idle-stop 30m` changes the time, and `OMA_USE_BG_IDLE_STOP=never` (or `12h`) changes the default. `oma-use bg status` shows it.
- Its browser profile goes when it stops, by hand or by itself. To stay logged in between uses: `oma-use bg start --keep-profile`, which holds for that session until `oma-use bg stop --delete-profile`. `OMA_USE_BG_KEEP_PROFILE=1` keeps all of them.
- Screenshots without `--out`: the newest 30 stay in `/tmp`, for a day at most. An MCP server removes its own when it ends.

**What it costs, and small machines**
- An empty hidden display needs about 3 MB besides `sway`. Xwayland starts with the first X11 app and leaves after the last one.
- A hidden browser starts without extensions and without an accessibility tree. `tree`, `read`, `--name` and `--som` switch the tree on while they read, over the browser's debugging port. To have them from the start: `OMA_USE_BG_EXTENSIONS=1` (or `--load-extension=...`) and `OMA_USE_BG_FORCE_A11Y=1` (or `--force-renderer-accessibility`).
- With up to 6 GB of memory a display starts at 1280x720 and stops after 30 minutes without use, and its browser gets two renderer processes and a 32 MB disk cache. `--size`, `--idle-stop` and the browser's own flags still decide; `OMA_USE_LOW_MEM=1` or `0` turns this on or off on any machine. A browser started with `--disable-gpu` needs 80 MB less, with some graphics drivers 500 MB less, but has no WebGL.
- `oma-use swarm` starts another browser only while about 1.5 GB stays free, else the job waits in the queue. `oma-use swarm submit --force` starts it anyway.
- `install.sh` compiles a small helper from `src/oma-use-core.c` if there is a C compiler (`omarchy pkg add base-devel`). It answers `state` and `windows` in a few milliseconds, holds the hidden pointer and watches for layout changes in about 1 MB. Without it the scripts do the same, only slower; `OMA_USE_CORE=0` selects them.

## 2. Resident Daemon (`oma-used`) & Background-First Fast Runner (`oma-use run`)

`oma-used` is an on-demand local `AF_UNIX` daemon supporting both hidden `oma-use bg` displays and live Hyprland:
- **Sub-5ms state & <2ms dispatch:** Persistent Hyprland `.socket.sock`/`.socket2.sock` and Sway binary `i3-ipc` listeners eliminate repeated CLI spawn overhead.
- **Change-gated DPMS-safe capture ring:** Uses `ext_image_copy_capture_v1` (with `grim` fallback), `<1ms` strided thumbnail frame-diffing, and instant DPMS-off detection so sleeping monitors never hang.
- **Leaves when nobody needs it:** Lets go of a hidden display within seconds of its stop, and exits after 10 minutes without a request (`OMA_USED_IDLE_EXIT_S`, 0 = stay). The next command starts it again.
- **Persistent native virtual input:** Holds `zwlr_virtual_pointer_v1` + `zwp_virtual_keyboard_v1` open with zero per-click/per-key spawn and `<1ms` `release_all()`.
- **`DisplayFrameFence` & `<15ms` live hardware preemption:** Stale actions after focus/window changes return `fence.stale`; in opt-in `--live` mode, physical mouse/key input or double-Esc immediately releases held modifiers and emits `input.nack` (never interferes in `--bg`).
- **Hyprland + Sway AT-SPI2 incremental AX diffs & optional `--hud`:** Maps AT-SPI2 elements onto both Hyprland and Sway coordinates with pruned incremental diffs, plus an opt-in click-through `zwlr_layer_shell` HUD for `--live`.

```bash
# Background-first fast runner (default: --bg; deterministic Tier-0 grammar runs in ~1ms)
oma-use run "click \"Search\" then type \"hyprland\" and press Return"
oma-use run --bg --session work "focus Chromium then scroll down 5"

# A Steam, Wine or Proton app: start it on the hidden display, where Skydive has a mouse of its own
oma-use bg run -- ./start-my-game.sh && oma-use run --bg "Open the settings and turn off the music"

# Opt-in live steering with hardware preemption and click-through HUD
oma-use run --live --hud "scroll down 3"

# Zero-seat workspace-scoped Skydive (drives open browser tabs on ws 8 without touching your mouse or clipboard)
oma-use run --workspaces 8 --stop-before "Add To Bag" --json "Select options and return Est. Price"
# Last resort, only if you agree: switch to ws 8, use your mouse and keyboard for up to 45 s, and switch back
oma-use run --workspaces 8 --allow-seat-borrow "Export the drawing as PNG"
oma-use --workspace 8 read
oma-use --workspace 8 click --name "Continue" --stop-before "Checkout"

# Declarative safety policy ("Safe defaults out of the box. Your machine, your policy.")
oma-use policy show                                  # inspect categories & per-domain/app allowlists
oma-use policy allow auth localhost                  # allow login/OTP flows on localhost (127.0.0.1)
oma-use policy allow financial amazon.com            # allow checkout on amazon.com only
oma-use policy deny financial amazon.com             # remove from allowlist (or deny globally)
oma-use policy reset                                 # reset all categories back to "ask"

# Per-run category overrides (privilege / sudo ALWAYS stays gated unless --confirm-irreversible)
oma-use run --bg --allow auth "click \"Verify Login\" then type \"482-917\" into \"Login Code\""
oma-use run --confirm-irreversible "click \"Delete Draft\""

# Wait for a person instead of ending the run when SafetyGuard stops an action (also: oma-use swarm submit --ask)
oma-use run --bg --ask "delete the draft"             # prints the request ID; no answer in 120 s (--ask-timeout) means no
oma-use voice gates                                  # what is waiting, in which session
oma-use voice approve --gate ID                      # or: oma-use voice deny --gate ID

# Daemon inspection
oma-use daemon status
oma-use daemon ping
```

### Web pages in hidden sessions

With a Chromium-family browser in front of a hidden session, `oma-use run --bg` and swarm jobs drive the page over the browser's debugging port, with the same loop as live voice mode: `<select>` lists, reading long pages, tabs its own clicks opened, what was learned about the site, and a full stop at human checks. Other apps, and Firefox, are driven by picture, AT-SPI2 and the session's own pointer and keyboard.

- `oma-use bg run` starts each browser with `--remote-debugging-port=0`: the kernel picks a free loopback port, and the browser writes it to `chromium-profile/DevToolsActivePort` in the session's state folder. No two sessions share one, and port 9222 is never used. Any program of your user can connect to such a port, so treat a hidden browser's logins like files in your home. `OMA_USE_BG_CDP=0` turns it off.
- A run goes to the browser that owns the focused window, and only after that browser has proved the port is its own.
- `--trace` keeps the prompts, answers and pictures of a page run in the session's `traces` folder. Runs are logged to `~/.local/state/oma-use/bg.log`.

### Multi-Desktop Parallel Agent Swarm (`oma-use swarm`, alias `oma-use factory`)

Run up to **32 isolated Wayland desktops simultaneously** (default concurrency threshold `max_slots = 8` via `[swarm]` in `~/.config/oma-use/config.toml` or `--max-slots N`; overflow tasks queue cleanly and drain automatically as slots complete). View active slots either as **native Hyprland tiled windows (`--tile`)** — zero custom chrome, inheriting your real theme, gaps, borders, and top bar — or inside the auto-tiling **Mission Control + Esports Observer** viewer (`0`/`Esc` Bird's-Eye wall, `1`–`8` or click for full-res Pro-View closeup, `A`/`Tab` for Auto-Observer cuts):

```bash
# Native Hyprland tile mode: each live slot opens as its own frameless tiled window
oma-use swarm --tile --max-slots 8

# Single-monitor or dual-monitor Mission Control viewer with Esports Auto-Observer
oma-use swarm --range 1..8 --observer auto
oma-use swarm --range 9..16 --app-id dev.omause.factory.m2 --observer auto

# Submit parallel tasks (jobs beyond --max-slots queue cleanly and auto-dispatch as slots finish)
oma-use swarm submit "Verify login code 482-917" --name "OTP Auth" --allow auth
oma-use swarm submit "Export analytics CSV" --name "Analytics" --wait

# Inspect, tune concurrency threshold live, or stop slots (zero orphaned processes)
oma-use swarm config --max-slots 12
oma-use swarm status --json
oma-use swarm stop slot-1
oma-use swarm stop --all
```

### Always-Open Pointer-Aware Silent Voice Channel (`oma-use voice`) & On-Screen Writing (`oma-use annotate`)

`oma-use voice` opens a continuous, local-first microphone channel (`pw-record` / `arecord` + PCM16 energy VAD) backed by any OpenAI-compatible `/v1/audio/transcriptions` or local `/inference` ASR endpoint. **Pointer-aware hover routing is ON by default (`--pointer-aware`)**: simply hover over any `--tile` slot (`dev.omause.slot<N>`), any cell in the Swarm grid, or any live desktop window and talk naturally — target selection locks at **VAD speech onset** (`<1 ms`) so mid-sentence cursor drift never misroutes, while global verbs (`"stop all"`, `"open 2 more ..."`, `"swarm ..."`) override globally. **Strictly zero TTS** — it never talks back; all feedback is written silently on screen via click-through Wayland Layer-Shell annotations (`oma-use annotate`).

```bash
# Check configured ASR endpoint, mic backend, and click-through Layer-Shell readiness
oma-use voice status

# Start continuous silent voice steering (default --bg, or --live / --swarm)
oma-use voice --bg
oma-use voice --swarm --max-slots 8

# Write click-through highlight boxes, directional pointers, or 1-line notes directly on screen
oma-use annotate --text "Found 3 matching invoices" --box 120,240,420,88 --ttl 5
oma-use annotate --text "Click here to export" --point 640,360 --color amber --ttl 4
oma-use annotate --list
oma-use annotate --clear
```

### Safe Defaults Out of the Box. Your Machine, Your Policy.

Every sensitive category defaults to `"ask"` (fail-closed, `exit 3`), while reading, copying, and verbatim transcription to local terminals/agents are never blocked. Configure allowlists, swarm concurrency, VLM, and local ASR via `oma-use policy` or `~/.config/oma-use/config.toml`:

```toml
[safety]
auth        = "ask"   # login codes, 2FA, password fields
financial   = "ask"   # checkout, pay, buy, place order, any form on a payment page; a plain "Buy" link to a product page just opens
publish     = "ask"   # post, send, submit
destructive = "ask"   # delete, remove, wipe
privilege   = "ask"   # sudo / root (ALWAYS gated — config cannot permanently set "allow")
# llm_guard = true    # a second opinion from the [vlm] model on what the rules above let pass. Not set: on for `mcp --allow-act`, off elsewhere.
                      # true: also for voice tasks and `oma-use run`, never for a single spoken step. false: off everywhere

[safety.allow]
# Optional per-domain / per-app allowlists (matched against active window title / URL / app_id):
auth      = ["localhost", "github.com"]
financial = ["amazon.com"]

[swarm]
max_slots = 8         # configurable concurrency threshold (1..32; overflow queues & drains automatically)

[voice]
asr_url        = "http://127.0.0.1:8178/inference"   # or OpenAI-compatible .../v1/audio/transcriptions
asr_model      = "whisper-1"
vad_silence_ms = 350
pre_roll_ms    = 500    # sound kept from before speech was noticed, so the first syllable is not cut off
speculative    = true   # live mode: while the last silence runs out, already read the page and work out the words; it never acts early
idle_timeout_s = 120
step_delay_ms  = 0      # pause between live actions; say "slower", "faster" or "normal speed" to change it
understand     = true   # one short text call to the [vlm] model decides what you meant; false = built-in rules
                        # while it works: "no, the other one" replaces the request, "and then ..." waits its turn (up to 3)

live_native_fallback = true  # live mode with no web page in front: act in the native app that is (see below); false = say so and do nothing
record_video   = false  # true (or --record-video) also films the whole monitor into session.mp4 while live voice runs
                        # always kept, newest 20 sessions: masked keyframes, trace, voice clips and summary

[vlm]
base_url = "http://127.0.0.1:8000/v1"
model = "your-vision-model"
api_key_env = "OPENAI_API_KEY"
timeout_s = 15
vision_max_width = 480
reasoning_effort = "none"
live_max_tokens = 224   # room for one live browser action; at least 384 with compact_actions, which may chain up to 6 form edits
# Optional server of its own for live browser and app runs. It may sleep when unused (socket activation): a run wakes it and
# uses fast_vision_url, else base_url, until it is up, or for as long as it answers 503:
# live_vision_url = "http://127.0.0.1:8203/v1"
# live_vision_model = "your-vision-model"
# Optional 2-tier fast GUI Reflex grounder (sub-200ms visual click grounding; auto-escalates to base_url for planning):
# reflex_url = "http://127.0.0.1:8195/v1"
# reflex_model = "your-fast-gui-grounder"

[live]
thinking        = "low"  # how much the model thinks before each step of a task: none, low, medium or high
step_thinking   = "none" # the same for one spoken step ("next", "go back twice"), which should be quick
text_fast_lane  = true   # ask for such a step without a screenshot first; one is sent when the page's text does not settle it
compact_actions = true   # compact «action!args» wire syntax (3-5x fewer output tokens than JSON)
stream_actions  = true   # stream SSE action tokens live (types text while the model is still decoding)
history         = true   # send the last 10 turns along as a conversation, the latest 2 with their screenshot

[mcp]
allow_act     = false    # true = `oma-use mcp` also offers tools that act, as with --allow-act
target        = "bg"     # where they act: the hidden display, or "live" for your own desktop
ask_timeout_s = 120      # no answer within this counts as no
```

### Just show me

`oma-use run --show-only "the export button"`, or "just show me ...", "show me where ..." and "point to ..." in live voice mode: oma-use finds the control, glides its own pointer there and draws a box labelled "Here: Export" for 5 seconds. It never clicks, types, presses a key or scrolls. When the control is further up or down the page, it says so. On the hidden display (`--bg`, the default for `run`) there is no overlay to draw on, so the box only shows up in the output and in `oma-use annotate --list`; use `--live` to see it on your screen.

### Native apps in live voice mode

With a web page in front, live voice drives the page over the browser's debugging port and never touches your mouse. When the window in front is a native app (files, a terminal, notes, settings), it looks at a picture of that window, plus the app's AT-SPI2 elements when it offers them, and uses the virtual pointer and keyboard. Those share your mouse and focus, so this lane gives way to you:

- Move the mouse, or bring another window to the front, and the run ends. Before its first action it only waits for your hand to rest. A physical key press also ends it if your user may read `/dev/input` (the `input` group); without that, only the mouse and window changes are noticed.
- Sign-in windows, keyrings, lock screens and password managers are never looked at or typed into, and neither is a terminal's hidden password prompt. `sudo`, delete, send and pay controls ask first.
- "stop" ends it between two inputs, also in the middle of a long text.
- With a page in view beside a terminal, the page gets the request, unless you name the terminal ("run it in the terminal").
- "Switch to workspace 2" and "close this window" are done by the compositor, without a model.

## 3. Live Omarchy Desktop Control (`oma-use`)

### Observe & See (`state`, `windows`, `shot`)
Ask your agent *"look at my screen"*, *"look at workspace 3"*, or *"look at my X window"* — `oma-use shot` captures cleanly via `grim` without stealing focus, touching the clipboard, or switching workspaces (using Hyprland 0.57 `grim -T` offscreen capture for hidden windows/workspaces, and refusing safely unless `--peek` is passed):

```bash
oma-use state                                  # 1-call desktop snapshot (all visible monitors, windows+proc, layout, recording, cursor)
oma-use state --json
oma-use windows --workspace visible --proc     # all visible monitors (also: active, all, or workspace ID)
oma-use shot --scale 1920                      # focused monitor ("look at my screen")
oma-use shot --workspace 3 --scale 1920        # workspace by ID/name (direct monitor capture if visible; offscreen if hidden)
oma-use shot --window "X" --scale 1920         # match by title, class, initialTitle, command, or raw 0x... address
oma-use shot --window 0x55a1... --scale 1280   # raw hex address still works identically
oma-use shot --window "Notes" --peek           # opt-in brief switch -> capture -> restore if hidden & offscreen unavailable
```

### 1-Frame Atomic Tiling (`batch`, `window`, `workspace`)
Dual-compatible with **Hyprland 0.57+ Lua (`hl.dsp.*`)** and **legacy `hyprctl dispatch`** syntax:

```bash
# Execute multiple swaps, splits, moves, and resizes in ONE compositor frame
oma-use batch \
  "swap l 0x55a1..." \
  "split 0x55a2..." \
  "move l 0x55a3..." \
  "resize 120 0 0x55a1..."

# Single-window & workspace control
oma-use window focus|split|move|swap|resize|float|fullscreen|close ...
oma-use workspace list|focus|layout|move-monitor ...
```

### Agents' windows stay off your screen
`oma-use launch --workspace N` is how an agent should open a window. For the ones that don't (a bare command over ssh, `systemd-run`, `setsid`), add this as the last lines of `~/.config/hypr/hyprland.lua` (Hyprland 0.55+ with a Lua config):
```lua
local ok, place = pcall(dofile, os.getenv("HOME") .. "/.local/lib/oma-use/oma-use-place.lua")
if ok then place.setup({ adopt = true }) end
```
A window an agent's process opens then goes, without focus, to the workspace of the terminal it was started from, else where that app was last, else to an empty workspace. Your own windows are untouched. `markers = { "MY_AGENT_ENV" }` adds environment variables that mean "an agent started this".

### Persistent Recording, Launch & Live Discovery (`record`, `launch`, `key`, `type`, `find`, `doctor`)
```bash
# Persistent screen recording via systemd-run --user (survives across agent tool turns)
oma-use record start && oma-use record stop --json

# Launch app/URL/TUI on a workspace and get its window address. It opens there directly and takes no focus, also when a
# browser that is already running opens the page. An agent that names none gets its own workspace
# (oma-use where); over ssh, where none is known, it is asked for one.
oma-use launch --workspace 3 --url https://omarchy.org --json

# Native Wayland input (zero root / zero ydotool — virtual pointer + send_key_state)
oma-use click 640 400                         # --button right|middle, --double
oma-use scroll 3 640 400                      # +down / -up
oma-use drag 200 300 700 300 --steps 12
oma-use key ctrl+r --window 0x55a1...
oma-use type --window 0x55a1... "hello"
oma-use shot --grid 200 --out /tmp/live-grid.png

# Live discovery over installed `omarchy commands --json` + default Hyprland Lua bindings
oma-use find screenrecord
oma-use doctor                                # read-only health check; --json, --offline
```

### Per-Site World Model (`world`)
oma-use can learn how a website works from your recorded live sessions: where controls lead, what wastes steps, and which steps finish a task. On later live runs, the few rules that fit the page are added to the prompt (180 tokens at most). Rules that work gain hits, and two misses in a row remove one. Nothing is built in for any site.
```bash
oma-use world distill latest --dry-run        # show what the last session would teach, save nothing
oma-use world distill latest                  # learn from it
oma-use world show [github.com] [--json]
oma-use world reset github.com                # or --all
```
Apps have models too: `android:com.example.app` for Android (views are activities) and `app:<class>` for desktop windows. What is sent to learn from them includes the names of the controls that were used, scrubbed the same way, and no other text from the screen.

Session events are scrubbed of URLs' query strings, credentials, e-mails and long numbers, then sent to the distiller. That is your `[vlm]` model unless you set another one. Rules are plain JSON in `~/.local/state/oma-use/world/`. After a redesign, the next distill can also remove the views and rules that no longer hold.

A `distiller_cmd` runs without a shell and gets the events on stdin; its answer is read from stdout. Without the placeholders, `--model` (if `distiller_model` is set) and `--system-prompt` are added at the end. `"claude-cli"` runs Claude Code with no tools, MCP servers or user settings. A hosted distiller sees the scrubbed events, including page titles, button names and what you said. Automatic runs are logged as `world.distill_auto` in `events.jsonl`.
```toml
[world]
enabled = true            # false: never add hints to live runs
auto_distill = "off"      # "smart": learn in the background after a live voice session that met a new site or page, went wrong,
                          # or was corrected; smooth repeats cost no model call. "always": after every session. true means "smart"
# distiller_url = "https://api.example.com/v1"
# distiller_model = "your-strongest-model"
# distiller_api_key_env = "DISTILLER_API_KEY"   # or distiller_api_key
# distiller_cmd = "claude-cli"                  # or a command instead of a server: ["my-cli", "--model", "{model}", "--system-prompt", "{system}"]
distiller_timeout_s = 240
reasoning_effort = "low"
```

### From your phone (`remote`)
Start, watch, steer, stop and approve hidden sessions from any browser. The server and its page use only the Python standard library.

```bash
oma-use remote serve --bind tailscale        # your Tailscale address, port 8789; without --bind only this computer can reach it
oma-use remote url                           # a link that opens the page and pairs the phone (it holds the token)
oma-use remote status                        # UP or DOWN, sessions, waiting questions
oma-use remote token --rotate                # a new token; phones have to pair again
```

- **Who may use it:** every `/api/` request needs the 256-bit token in `~/.local/state/oma-use/remote-token` (mode 0600). Whoever has it can start runs and approve what SafetyGuard stops, and so can any program that runs as you and can read that file.
- **Where it listens:** loopback or Tailscale. Any other address is refused unless you add `--allow-lan`: the traffic is plain HTTP, and only Tailscale encrypts it. For HTTPS, put `tailscale serve` in front of the loopback address.
- **What it reaches:** hidden sessions only, never your desktop. It does answer approval questions of every run, including live voice. Swarm slots can be watched and answered, not started or stopped.

| Request | |
|---|---|
| `GET /api/health` | `{ok, version, sessions_active, pending_gates}` |
| `GET /api/sessions` | `{sessions: [{session, up, running, run_id, step, goal, phase, status, answer, last_url, last_title, pending_gate, updated_at}]}` |
| `POST /api/sessions/NAME/run` | `{goal, url?, ask=true, replace=true}`; starts the display and browser when needed, answers 202 with `run_id` |
| `POST /api/sessions/NAME/stop`, `.../close` | stop the run; `close` also takes the display down |
| `GET /api/sessions/NAME/frame.jpg?w=960&q=65` | a JPEG at most 0.4 s old, with an `ETag` |
| `GET /api/gates` | `{gates: [{gate_id, session, origin, category, domain, action, label, can_always, expires_in_s}]}` |
| `POST /api/gates/ID/decide` | `{decision: "once" \| "always" \| "deny"}`; no answer in 5 minutes (`--ask-timeout`) means no |
| `GET /api/events` | Server-Sent Events: `hello` (everything as it is now), `run.start`, `run.phase`, `run.end`, `gate.pending`, `gate.resolved`, `session.closed` |

Send `Authorization: Bearer TOKEN`. `?token=` works for `events` and `frame.jpg` only, for clients that cannot set a header. A run ends as `done`, `cannot`, `stopped`, `replaced`, `blocked_safety`, `human_check`, `max_steps`, `error` or another status of `oma-use run`.

### On an Android phone (`android`)
Ask about what is on the screen, or give a goal in the app you are in. Only the phone you name is ever used.

```bash
oma-use android --serial SERIAL screen                      # what the model gets: numbered controls and text
oma-use android --serial SERIAL ask "is this true?"         # one look, nothing pressed, an answer in 1 to 5 lines
oma-use android --serial SERIAL run "archive the first conversation"
adb -s SERIAL forward tcp:8791 tcp:8791                     # for the companion app
oma-use android --companion http://127.0.0.1:8791 --token-file ~/.config/oma-use/phone-token say "check my order" \
  --bg-display 7 --remote http://my-computer:8789 --remote-token-file ~/.config/oma-use/remote-token
```

| | ADB (`--serial`) | Companion app (`--companion`, in [`android/`](android/)) |
|---|---|---|
| To set up | USB or wireless debugging | build and install the app, turn on its accessibility service |
| Reading a screen | `uiautomator dump`, usually 1 to 2 s | the app reads the tree itself |
| Typing | taps the field; plain English characters | any text, without the keyboard |
| Other displays | no | yes, a display that something else made; no Back there |

- **`say` picks one of four lanes:** `ask` (answer only), `phone_live` (the app on the screen), `phone_bg` (another app on `--bg-display`), `remote` (a computer running `oma-use remote serve`). A lane that isn't set up is reported, never replaced by another one.
- **Text first:** a routine step sends about 2 KB of text. The model gets a picture when it asks for one, when a name is missing or not unique, after a step without effect, and before it may say it is done.
- **Safety:** `SafetyGuard` stops purchases, sending and calls, deleting, sign-ins and permission dialogs before the tap; a CAPTCHA or a locked phone ends the run. It judges by names, in English: an app that names a button misleadingly can get past it. Password fields and card numbers are left out of the text and painted over in pictures. The rest of what is on the screen does go to your `[vlm]` model.

### MCP Server (`mcp`)
`oma-use mcp` lets any MCP client look at the desktop over stdio: `oma_state`, `oma_shot`, `oma_ax_tree`, `oma_annotate`, `oma_bg_status`, `oma_doctor`. By default it has no mouse or keyboard tools, and it never has approval or safety-mode ones.
```bash
oma-use mcp --print-config --host claude      # or codex, cursor, opencode, antigravity, agy, all
```

**Tools that act are opt-in.** `oma-use mcp --allow-act` adds `oma_look` (controls with ids such as `e12`, and the text), `oma_click`, `oma_type`, `oma_scroll`, `oma_press`, `oma_open`, `oma_show` and `oma_stop`. They act on the hidden display; `--target live` is your own desktop. The client can't choose or change either.

```bash
oma-use mcp --allow-act --print-config --host claude
oma-use policy apps                            # sites and apps you always allow; `policy forget NAME` asks again
```

You are asked, on the bar card or with `oma-use voice gates` and `voice approve|deny`, before:
- the **first action in each site or app**. "Approve" lasts until the server ends; "always" is kept, apart for the hidden display and your desktop.
- anything the `SafetyGuard` rules stop, and anything the second opinion below calls risky.
- every text or key that goes into a terminal.

No answer, a no, or a client that goes away means that nothing was sent. While a question is open, no action goes out. No tool approves, or changes a mode or policy; `oma_type` refuses `oma-use voice approve` and the like, the `oma-use remote` page is off limits, and these questions can't be answered by voice. Another program running as you, or a client with its own shell, is outside of what this can stop.

**Second opinion (`llm_guard`).** The rules go by fixed words, so "Revoke all API keys" gets past them. For what they let pass, one short text question goes to your `[vlm]` model: the action, its label, the typed text and the address without its query, with recognised secrets removed. It can only add a question, never drop one. No answer within 1.2 s, or an unclear one, counts as risky. It is a guard against mistakes, not a sandbox: it judges by labels, so a page that lies about its buttons can fool it. `test/bench_second_opinion.py` scores it on your model.

## Upstream Compatibility

All `bin/omarchy-hyprland-window-*` helpers follow Omarchy's native `# omarchy:summary=` / `# omarchy:args=` / `# omarchy:examples=` metadata convention and pass `omarchy commands --check`.

## Testing

```bash
./test/run.sh
./test/stress_low_memory.py   # hidden displays held to 1.2 GB, about three minutes
```

## License

[MIT](LICENSE)
