---
name: oma-use
description: >
  Fast, zero-dependency Computer Use CLI for Omarchy Linux (Hyprland + Wayland) with an isolated
  hidden background display (own cursor, own keyboard, own clipboard), instant screen/window/workspace
  seeing (`oma-use shot`), and 1-frame atomic tiling.
  Use whenever the user asks to look at their screen, monitor, workspace, or a specific window
  ("look at my screen", "look at workspace 3", "look at my X window", "what's on my other monitor"),
  inspect or rearrange desktop windows, run/test GUI apps without interrupting them, take screenshots,
  record the screen across turns, or discover Omarchy commands. Also use it when an agent should drive an
  app on workspace N, on this or another Omarchy computer ("Steam is on workspace 5, have an agent drive it"):
  that is Skydive, `oma-use run --workspaces N "GOAL"`, or `ssh HOST ~/.local/bin/oma-use run --workspaces N "GOAL"`,
  not a new worker agent.
---

# Omarchy Computer Use (`oma-use`)

Use `oma-use` instead of guessing raw `hyprctl dispatch` syntax or touching the user's live seat when running background GUI work.

## Choosing the Right Mode (1-Question Intent Router)

Ask one question: **does this task need something already open / logged-in on the user's live desktop, or is it isolated/testing/parallel work?**

| User Intent | Mode | Command |
| :--- | :--- | :--- |
| Look, screenshot, tile, arrange, or point to a control | **Look & Arrange** | `oma-use shot`, `oma-use arrange`, `oma-use run --show-only` |
| Act inside an already-open tab, logged-in app, or named workspace (`ws 8`) | **Live Workspace Skydive** | `oma-use run --workspaces 8 --stop-before "Add To Bag" "<goal>"` |
| The same on another Omarchy computer | **Skydive over ssh** | `ssh HOST '~/.local/bin/oma-use run --workspaces 5 --json "<goal>"'` |
| Use a Steam, Windows (Wine/Proton) or game window | **Skydive on the hidden display** | `oma-use bg run -- <command>`, then `oma-use run --bg "<goal>"` |
| Test a newly built app, inspect a fresh URL, run cleanroom QA or parallel swarms | **Hidden Cleanroom** | `oma-use bg ...` / `oma-use swarm ...` |

## Supervisor + Skydive Fast Hands (Zero-Hijack Live Workspaces)

When the user asks you to work inside their already-open tabs or apps on a live workspace, **you act as the Supervisor** and delegate fast UI execution to Skydive (`--workspaces`) — **never hijack the user's physical mouse (`oma-use click <x> <y>`) or system clipboard (`wl-copy`)**:

```bash
# Multi-step fast loop (uses zero-seat CDP + workspace-filtered colored cursor + SafetyGuard):
oma-use run --workspaces 8 --stop-before "Add To Bag" --json "Select Noctua fan, US cable, and report Est. Price"

# Span multiple workspaces (e.g. pull reference from ws 6 into ws 8):
oma-use run --workspaces 6,8 --agent-id "sup-1" --json "<goal>"

# Deterministic 1-shot zero-seat overrides (zero mouse movement, zero clipboard):
oma-use --workspace 8 read
oma-use --workspace 8 click --name "Noctua NF-A12x25" --stop-before "Add To Bag"
oma-use --workspace 8 type --name "Search" --text "query" --enter
oma-use --workspace 8 scroll --notches 5
```

- **Skydive before a worker agent:** for "have an agent drive the app on workspace N" run Skydive yourself, here or over ssh, and check its receipt. Do not start another agent with raw `hyprctl` or app commands for it.
- **Steam, Wine and Proton windows** name no controls, so `--workspaces` answers `needs_hidden_display`. Start the app with `oma-use bg run -- <command>` (the command that starts the program itself; `steam` hands over to the Steam that is already open on the desktop), then `oma-use run --bg "<goal>"`: Skydive reads the picture and has its own mouse there. Never close or restart the user's own copy for it.
- **`--allow-seat-borrow` only when the user agreed to it for this task.** For an app nothing else can reach, it waits for a pause, switches the user's screen to that workspace, uses their mouse and keyboard for 45 s at most, and goes back (`screen: {switched, returned}` in the receipt). Without it, `no_zero_seat_plan` means: start the app with `--cdp`, or ask.
- **Always set `--stop-before`** before checkout, submit, delete, or send actions; verify the returned Supervisor Receipt JSON (`status`, `step_count`, `summary`, `stopped_before`, `windows_touched`) before reporting done.
- **Per-window human yield:** Moving/typing in other workspaces or sibling panes never interrupts Skydive; if the user clicks into the *exact* window Skydive is driving, it yields cleanly (`status: "yielded_to_user"`).
- **Exclusive workspace leases:** Two concurrent agents cannot fight over the same workspace (`status: "lease_busy"`).

## Golden Rule: Background Cleanroom Work Stays Hidden (`oma-use bg`)

When launching/testing GUI apps, clicking, typing, or browsing in the background, use **`oma-use bg`** — it runs an isolated headless Wayland display with its **own Wayland socket, own cursor, own keyboard, own clipboard, own private D-Bus, and isolated Chromium profile**. The user's physical cursor, keyboard focus, and clipboard are NEVER touched.

```bash
oma-use bg [--session NAME] start [--size 1920x1080]   # parallel agents use distinct --session names! (up to 6 GB of memory: 1280x720 and 30m idle stop)
oma-use bg sessions [--json]                           # list all active hidden desktop sessions
oma-use bg run --wait -- foot -e btop                  # Chromium/Brave get an isolated profile, readable by tree/read/--name; no extensions unless OMA_USE_BG_EXTENSIONS=1
oma-use bg windows [--json]
oma-use bg batch "swap 5 6" "resize 200 0 5" "layout splitv 6"   # 1-frame atomic tiling inside bg
oma-use bg split|move|swap|resize|float|fullscreen|layout ...

# Semantic in-window targeting, reading & waiting (zero pixel guessing, zero flaky sleeps):
oma-use bg tree [--window QUERY] [--all] [--json]
oma-use bg read [--window QUERY] [--ocr] [--json]                # dump visible text via AT-SPI2 (~40ms) or --ocr fallback
oma-use bg wait (--name Q | --title Q | --idle) [--timeout 10]   # wait deterministically for UI/title/frame settle
oma-use bg shot --som [--window QUERY] [--out FILE] [--json]     # numbered [1..N] boxes + ref table
oma-use bg shot --grid [200] [--out FILE]                        # pixel coordinate ruler overlay (PIL or magick)
oma-use bg click --ref 4 [--double]                              # click element [4] from tree/--som
oma-use bg click --name "Install" [--role button]                # find & click by accessible name
oma-use bg type --name "Search" --clear --enter "hyprland"       # focus field by name, clear, type, submit

# Direct coordinates, keyboard, clipboard & live PiP peek:
oma-use bg click 640 400 [--button right] [--double]
oma-use bg move 640 400                        # cursor move (or `move left <id>` for window move)
oma-use bg scroll 3 [640 400]                  # +down / -up
oma-use bg drag 200 300 700 300 [--steps 12]
oma-use bg type "hello"
oma-use bg key ctrl+l Return
oma-use bg clip set "text" && oma-use bg clip get
oma-use bg peek [start|stop|status] [--size 480x360]   # live floating corner PiP preview of bg
oma-use bg record start [--out FILE] && oma-use bg record stop --json
oma-use bg clean                               # close all bg windows
oma-use bg stop                                # when you are done; also deletes its browser profile (logins)
                                               # unused for 4h it stops by itself: `start --keep` or `--idle-stop 12h` for longer jobs, `start --keep-profile` keeps logins

# Fast-loop runner, declarative safety policy & resident native daemon (`oma-used`, background-first):
oma-use run "click \"Search\" then type \"hyprland\" and press Return"  # default --bg, Tier-0 ~1ms + OpenAI-compatible VLM
oma-use run --bg --allow auth "click \"Verify Login\" then type \"482-917\" into \"Login Code\""
oma-use run --bg --ask "delete the draft"     # a stopped action waits for the person (oma-use voice gates); without --ask the run ends
oma-use run --live --hud "scroll down 3"       # opt-in live steering with <15ms hardware preemption & click-through HUD
oma-use policy show                            # Safe defaults out of the box. Your machine, your policy.
oma-use policy allow auth localhost            # per-domain/app allowlists (`privilege` / sudo always stays gated)
oma-use policy deny auth localhost             # remove allowlist entry or deny category
oma-use policy reset                           # reset to safe defaults ("ask")
oma-use swarm [--tile] [--max-slots N] [--range 1..8] [--observer auto]  # parallel multi-desktop swarm (alias: factory)
oma-use swarm submit "<goal>" [--name LABEL] [--allow CATS] [--ask] [--wait]
oma-use swarm status [--json] && oma-use swarm stop <SLOT|--all>
oma-use voice [--bg|--live|--swarm] [status]   # always-open silent voice channel (local ASR, <100ms 'stop', zero TTS)
                                               # --live: a web page in front over CDP (own cursor), else the native app in front with the real mouse
oma-use annotate --text "<note>" [--box X,Y,W,H] [--point X,Y] [--ttl 5] [--clear|--list]
oma-use notify [-w N] [-k done|approval|look] [--always] "<headline>" "[body]"  # native push notification w/ 1-click WS jump (auto-fires on unfocused --workspaces runs for done/approval/look)
oma-use daemon status                          # inspect oma-used AF_UNIX daemon (<1ms cached state, capture ring, virtual input)
```

## Seeing the User's Screen, Workspace, or Window (Read-Only, Zero Disruption)

Use `oma-use shot` and read the returned PNG — it never steals focus, never touches the clipboard, and never switches workspaces:

- **Named app or content** ("look at my tweet", "my X window", "Discord", "Brave"): go straight to `oma-use shot --window "<query>"` (1 command, ~0.3s; ranks exact/word-boundary title & class matches across all monitors and workspaces).
- **Unnamed or multi-monitor** ("look at my screen", "what's on my other monitor"): run `oma-use state` (shows all visible monitors' windows with titles in ~25ms) or `oma-use windows` first so you don't blindly screenshot the chat terminal's focused monitor, then shoot the right `--window 0x...` or `--monitor NAME` once.

```bash
oma-use shot --window "X" --scale 1920         # match by title, class, initialTitle, command, or 0x... address
oma-use shot --window "Brave" --json           # returns {path, target, mode, workspace, width, height, bytes}
oma-use shot --monitor HDMI-A-2 --scale 1920   # specific monitor ("what's on my other monitor")
oma-use shot --workspace 3 --scale 1920        # workspace 3 (captures its monitor if visible; offscreen grim -T composite if hidden)
oma-use shot --scale 1920                      # focused monitor
oma-use shot --window "Discord" --peek         # opt-in fallback ONLY if hidden & offscreen capture fails (switches, captures, restores)
```

- Hidden windows/workspaces use non-intrusive Hyprland 0.57 `grim -T <stableId>` offscreen capture first so the user's view never moves.
- If a hidden window/workspace cannot be captured offscreen, `oma-use shot` refuses safely instead of capturing the wrong visible pixels — pass `--peek` only when the user explicitly wants you to briefly peek and restore.

## Live Desktop Control (Fast 2-Turn Workflow)

When the user asks to inspect or rearrange their **live** Hyprland workspace:

1. **Observe in 1 call (<120ms, includes exact `TREE` in `arrange` DSL — no screenshot needed unless reading visual content inside panes):**
   ```bash
   oma-use state                               # monitors, visible windows + --proc, live dwindle TREE, layout, recording, cursor
   ```
2. **Rearrange declaratively in 1 atomic frame (~20ms, zero dwindle tree algebra, auto-pulls windows from other workspaces, restores focus):**
   ```bash
   # `|` = columns, `/` = vertical stack, `( )` = grouping, `:weight` = relative size (e.g. `:2`)
   oma-use arrange --workspace 2 "0xA/0xB | 0xC | 0xD/0xE | 'Messages'"
   oma-use arrange "0xA:2 | 0xB:1" --dry-run   # preview tree + exact hyprctl batch ops
   oma-use arrange --append-rest "0xA | 0xB"   # keep any unmentioned workspace windows in a trailing column
   ```
   For single tiny tweaks (one swap, resize, or split), `oma-use batch` is also available:
   ```bash
   oma-use batch "swap d 0x..." "resize 120 0 0x..." && oma-use windows --workspace active
   ```

## Full Live Command Reference

```bash
oma-use state [--workspace ID|visible|active|all] [--json]
oma-use windows [--workspace ID|visible|active|all] [--proc] [--json]
oma-use arrange [-w ID|active] [--append-rest] [--focus Q] [--no-restore] [--dry-run] [--json] "<SPEC>"
oma-use batch [--no-restore] "<op>" ...
oma-use window focus|split|move|swap|resize|float|fullscreen|close ...
oma-use workspace list|focus|layout|move-monitor ...
oma-use layout save|restore|list|show|auto [on|off|status]   # save/restore exact dwindle layouts & toggle once-per-boot auto-restore
oma-use shot [--monitor NAME|--workspace ID|NAME|--window ADDR|QUERY|--match Q|--region X,Y,W,H] [--peek] [--grid [200]] [--scale 1920] [--out FILE] [--json]
oma-use record start [--monitor NAME] [--out FILE] [--audio] [--mic] [--json]
oma-use record status [--json] && oma-use record stop [--json]
oma-use launch --workspace N [--url|--tui|--app] [--cdp [PORT]] [--timeout 10] [--json] <target>   # the only way to open a window on the live desktop
oma-use where                                      # the workspace this session works on (what --workspace mine means)
oma-use click <x> <y> [--button right] [--double]  # zero-root Wayland virtual pointer (only when user asks)
oma-use scroll <notches> [x y]
oma-use drag <x1> <y1> <x2> <y2> [--steps 12]
oma-use key <combo> [--window ADDR]            # send_key_state down/up (no stuck keys)
oma-use type [--window ADDR] <text>
oma-use find <query> [--json]                  # searches live `omarchy commands --json` + Hyprland Lua bindings
oma-use world show [HOST] | distill latest [--dry-run] | reset HOST   # what live runs learned per website or app
oma-use doctor [--json] [--offline]            # read-only health check, with a fix for each problem
oma-use remote serve --bind tailscale           # the person's phone page for hidden sessions; never read, print or use its token, and never answer its questions yourself
oma-use android --serial S screen|ask "..."|run "..."   # a phone, only when the person named it for this; never pass --allow yourself
oma-use run --show-only "the export button"    # only points at it for 5 s: no click, no key
oma-use mcp --print-config --host claude       # MCP setup snippet (also codex, cursor, opencode, antigravity, agy)
# add --allow-act only when the person asked for tools that act; never answer its questions (`voice approve`) yourself
```

## Rules
- **Never use raw `oma-use click <x> <y>` on live browser windows when zero-seat `--workspaces` is available** — raw virtual-pointer clicks move Hyprland's physical `seat0` cursor. Use `oma-use run --workspaces N` or `oma-use --workspace N <read|click|type|scroll|open-tab|navigate>` for live workspace work, and `oma-use bg` for cleanroom/testing/QA work.
- **Never use raw CDP `Target.createTarget` or unguarded `window.open` to open a tab on a specific workspace** — Chromium routes `Target.createTarget` to the last-focused browser window on whichever workspace the user is currently on, and unguarded `window.open` emits `xdg_activation_v1` while `misc:focus_on_activate` is enabled (switching the user's screen to that workspace). Always use `oma-use --workspace N open-tab <url>` (which wraps `_no_focus_steal`, uses `userGesture: true` inside workspace `N`'s own window, and verifies `Browser.getWindowForTarget` matches).
- **Never use the user's live desktop or live browsers unless explicitly requested** — always run GUI apps, browser QA, and visual checks inside `oma-use bg` (which enforces an isolated hidden display and isolated browser profile so Chromium/Brave never leaks tabs via `SingletonSocket`), or mock openers in tests. Set `OMA_USE_NO_LIVE_LAUNCH=1` in agent environments to hard-block `oma-use launch` against the live desktop.
- **Never pop any visual preview, image viewer, or QA window over the user's live desktop** — including `omarchy agent look plugin/app/theme` (which flashes a floating window on live Hyprland even with `no_initial_focus`), `imv`, `mpv`, `omaview`, or browser previews. Do all visual inspection, app/UI review, and screenshot QA inside `oma-use bg` (or by reading PNG files directly without opening a window on the user's workspace).
- **A window you open belongs on your workspace, not the one the user is looking at.** Always `oma-use launch --workspace N -- COMMAND` (or `--url URL`); without `--workspace` it uses your own (`oma-use where`). It opens there directly and never takes focus, also when a running browser opens the page, and the app keeps running after ssh ends (`ssh HOST '~/.local/bin/oma-use launch --workspace N -- COMMAND'` needs no other environment). Never open one with `hyprctl dispatch exec "[workspace N silent] ..."` (refused by a Lua Hyprland), `systemd-run --user`, `setsid`, `nohup` or a bare browser command: those land on the user's screen. To restart an app, read its workspace first and pass the same one.
- **Hyprland 0.57 uses Lua dispatchers** — never guess legacy `hyprctl dispatch closewindow|exec|focuswindow ...` syntax; use `oma-use window close|focus|...`, `oma-use launch`, `oma-use arrange`, or `oma-use batch` (and use `oma-use state --workspace all` / `oma-use layout show last` for 1-call workspace + TUI thread discovery).
- **Hyprland reuses window `0x...` addresses immediately after close** — when closing and relaunching windows in a script, always distinguish old vs. new windows by **`pid`**, never by Hyprland window `address`.
- Never run `ydotool` or send clicks/typing to the user's live desktop unless explicitly asked — use `oma-use bg` for background GUI work.
- Never run raw `omarchy screenrecord` across multiple tool calls — use `oma-use record start` / `stop` (or `oma-use bg record`).
- Never read the user's live clipboard (`oma-use clip get`) unless explicitly asked.
- For any stock Omarchy command not listed here, run `oma-use find <keyword>` first.
