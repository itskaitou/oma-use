# Changelog

All notable updates to `oma-use` are documented here so users and contributors can see what changed and why.

## Unreleased

- **Spoken changes with a correction in them are carried out:** "change it from A, I mean B to C, to change it to A to B" could be rewritten as "B to C, or A to B". The page already showed the first of the two, so the run reported success and had done nothing. The last version you say now counts, alone, and the rest of what is set on the page (date, class, filters) stays.
- **The first request after opening voice knows what page you are on.** Before, the model that works out what you said was told the page's title only from the second request on.
- **"Done" before anything was changed is questioned once:** the model is shown your own words again and has to act, or say again that the page already is as you asked. Questions about the page are not affected.
- **A button that does the very same thing each time is not pressed on and on,** such as a Reload that only brings the error back. Pressing Next or + many times is still fine.
- **Layout restore brings back Brave web apps, and one bad window no longer stops it:** a web app opened in Brave was saved as its whole command line in one piece, which cannot be started, and the restore after a reboot ended there with an error. It is now saved and reopened as a web app, also from layouts saved before. A window that cannot start is named in the log and skipped, and the rest of the layout comes back.
- **Skydive works in Steam, Wine and Proton windows on the hidden display:** `oma-use run --bg "<goal>"` now uses such a window with the picture loop of live runs: it says so when something is not there, checks its work before it reports done, and keeps to `--stop-before`. Before, a button that did not exist was reported as clicked. With `tesseract` and Pillow installed, the words on screen and their positions are read from the picture, so a menu item is hit at the first try. On your own workspaces `--workspaces N` answers `needs_hidden_display` for these windows and says what to do.
- **`--allow-seat-borrow` does what it says:** for an app that nothing else can reach, `run --workspaces N --allow-seat-borrow` waits for a pause in what you do, switches to workspace N, uses your mouse and keyboard for 45 s at most, and returns to your workspace, window and mouse position, also when the run fails or is killed. If you go to another workspace meanwhile, it stops and leaves you there. Two agents never borrow at once. Before, the flag was ignored for most goals, and with no window on N the run went on in the workspace in front of you.
- **`run --bg --stop-before` also holds on web pages.** Before, it was only obeyed with `--workspaces`.
- **`run --bg --stop-before` holds everywhere else too:** for plain commands such as `click "Save"`, and for native apps, whether the control is clicked by name, by position, or pressed with Enter or Space while it has the focus.
- **`oma-use bg type`, `key` and Ctrl+V now work in Wine and Proton windows:** Keys sent to an X11 window of the hidden display keep their usual US keyboard positions. Before, such apps read the made-up key table of `wtype` by position, so "VRoid Prototype 1" came out as "12" and Ctrl+V as Escape. Text with characters that are not on a US keyboard still goes through `wtype`; for those apps, paste it with `oma-use bg clip set` and `key ctrl+v`.

---

## v0.6.6 (2026-12-30)

### Multi-Turn Reasoning Continuity, Control Snapping & Faster SPA Settle
- **Sanitized multi-turn provider reasoning continuity:** Captures and echoes sanitized provider `reasoning` / `reasoning_details` / `reasoning_content` across the latest 12 tool-calling turns (capped at 1600 chars, SSE delta assembly supported, strictly omitted on password/secret turns, with automatic `HTTP 4xx` strip & fallback for providers that reject echoed reasoning fields).
- **Optional `control` label snapping on `click` / `click_type`:** Adds an optional `control` parameter on `click` and `click_type` tools (and prompt guidance to pass the exact listed `UI:` label) so unique visible controls—or duplicate-label twins within 45 px—snap to exact element centers, preventing aspect-ratio coordinate slips.
- **Faster same-page SPA settle polling:** Tightens post-action settle intervals (`25 ms` initial / `20 ms` poll) and settles same-URL in-page mutations at `still >= 1` (while preserving `still >= 2` + fill grace for cross-page navigations), roughly cutting per-click local overhead in half.
- **Blank-tab `back()` guard & expanded compact `Text:`:** Prevents `back()` from stepping off an `http(s)://` SPA onto `about:blank` or `chrome://newtab/` / `edge://newtab/` history entries, and expands compact `Text:` excerpts on short non-secret pages to `1400` characters.

**Full Changelog:** https://github.com/itskaitou/oma-use/compare/v0.6.5...v0.6.6

---

## v0.6.5 (2026-12-30)

### Native OpenAI Tool-Calling & Live Browser Agent Reliability
- **Native OpenAI `tools=[...]` function calling:** Opt-in `[live] tool_calls = true` (`OMA_USE_LIVE_TOOL_CALLS=1`) lets frontier VLMs drive live browser sessions via standard OpenAI tool schemas, SSE `delta.tool_calls` streaming assembly, native `assistant(tool_calls)` + `role: "tool"` multi-turn history, `tool_choice="required"` plain-text retry, automatic `HTTP 4xx` fallback, and strict password/secret redaction in tool arguments.
- **40-turn collapsed text history, configurable sampling temperature & 4096 token headroom:** Expands live conversation history from 10 to 40 turns (retaining screenshots on the latest 2 turns), adds `[live] temperature` / `OMA_USE_LIVE_TEMPERATURE` (`0.0..1.5`, default `0.0`), and raises `live_max_tokens` ceiling from `1024` to `4096`.
- **Richer `UI:` discovery & accurate `0..1000` feedback:** Dynamically shares the 130-control `UI:` budget between buttons and links (preventing button-heavy SaaS tables from truncating at 45 buttons), lists up to 6 distinct duplicate-label visible controls per label while keeping nested `<label>`+`<input>` dedup and `twins` disambiguation intact, skips empty `<label>` wrappers around named checkboxes, and reports unnamed click outcomes in normalized `0..1000` coordinates instead of raw viewport pixels.
- **Live page awareness, selection state & read-only dialogs:** Surfaces unsolicited non-clock page updates between turns (`Live update on page:`), tags `[active]` / `[read-only]` controls and `Selected:` rows (including compact `<div>` rows), keeps full 900-char compact `Text:` across turns on short non-secret pages (and beside empty non-login code boxes while strictly suppressing on filled secrets, login/payment pages, or card inputs), keeps scrollable documentation dialogs readable (not flagged read-only), notes `skippedAbove` when `read_text()` starts below the top of a scroll container, and preserves up to 5 changed lines in `_news()` / `PrevResult`.
- **Countdown keypad diff & macro-loop breakout:** Matches unchanged line indices first so numeric keypads never scramble countdown diffs during `wait`, extends macro-loop cycle detection to 40 moves (`n = 2..15`, dead-click resilient), and tightens post-action settle polling.

### Windows open where the agent works, not where you do
- **`launch --workspace N` holds for a running browser too:** the window opens on N and takes no focus. Before, a page taken over by a browser that was already running opened on the focused workspace, with focus, and was moved afterwards. Hyprland now places it before it is mapped (`lib/oma-use-place.lua`).
- **`oma-use where`**, and `launch` without `--workspace` from an agent uses it: the workspace of the terminal the agent runs in, or what `OMA_USE_WORKSPACE_CMD` prints. Never the focused one.
- **Optional catch-all** (`place.setup({ adopt = true })` in `hyprland.lua`): windows an agent opens over ssh, with `systemd-run` or `setsid` stay off your workspace too, and an app it restarts comes back where it was.
- Popups from a workspace-scoped click open on that workspace in the first place.
- `launch` no longer moves an unrelated window that happens to open at the same time, and works over ssh without `HYPRLAND_INSTANCE_SIGNATURE`.
- **Electron & workspace CDP discovery:** Parses space-joined `/proc/<pid>/cmdline` CDP ports and adds zero-seat CDP discovery, `ws-act` key verb, seat-leak guards, and `launch --workspace`/`--cdp`.

**Full Changelog:** https://github.com/itskaitou/oma-use/compare/v0.6.4...v0.6.5

---

## v0.6.4 (2026-12-28)

### Real-Time Live Monitoring & Multi-Turn Browser Agent
- **Event-driven `wait` with clock-tick filtering:** `wait` now polls live page text, controls, and field values every `0.25 s` and wakes immediately when meaningful content changes (with scrubbed change snippets), while sleeping cleanly through ticking clocks, timers, `HHMM/SS` UTC clocks, and countdown numbers (still waking when a countdown hits `0`). Secret-safe: dashboards with an empty password/PIN input still wake on visible text changes while filled secret fields and login/payment pages remain strictly protected.
- **Rolling multi-turn conversation history & elapsed wall clock:** Live browser runs now keep a sliding window of up to 10 recent turns (with screenshots on the last 2 prior turns plus the current turn, and older turns collapsed to scrubbed text summaries) and display `Elapsed: Ns` on every turn, giving the agent episodic memory across multi-screen/modal flows and improving prefix caching. Configurable via `[live] history = false` or `OMA_USE_LIVE_HISTORY=0`.
- **Disabled control awareness:** Disabled controls (`disabled` / `aria-disabled="true"` / disabled `<fieldset>`) are now tagged `[disabled]` in `UI:` and report immediate `NO_CHANGE ('<name>' is disabled — ...)` feedback at click time without hiding enabled sibling controls of the same name.
- **Loop-breaker hints & temperature recovery:** Detects repeated `NO_CHANGE` clicks as well as 2-step and 3-step interactive action cycles (even across intervening `read_text`, `zoom`, or `wait` turns), injects an advisory hint, and bumps sampling temperature (`0.6`) on loop-recovery turns to escape deterministic repetition.
- **Scrollable panel routing & edge containment:** `scroll!"Panel Name",down,5` now routes cleanly to matching listed `Scrollables` when no offscreen heading matches, and wheel-scrolling at the edge of an inner panel stops cleanly instead of scrolling the page behind it.
- **Cloud-router reasoning compatibility:** Adds `minimal` reasoning effort support (`[live] thinking = "minimal"` / `OMA_USE_LIVE_THINKING=minimal`), sends `reasoning: {"effort": ...}` alongside `reasoning_effort`, and sends `reasoning: {"enabled": false}` on `effort="none"` / retry turns with automatic `HTTP 4xx` fallback for servers that omit those fields.

**Full Changelog:** https://github.com/itskaitou/oma-use/compare/v0.6.3...v0.6.4

---

## v0.6.3 (2026-12-28)

### Multi-Action Compact Batching & Live Browser Loop
- **Chained form actions in one turn:** Live compact mode now executes up to 6 visible in-place form actions (`click_type`, `type`, `select`, checkbox/radio `click`) per VLM turn with per-action `stop`, `SafetyGuard`, and DOM layout-shift verification, cutting multi-field form turns by 2–3× while preserving `<100 ms` mid-chain voice stop.
- **No mid-form premature submit & radio-group fix:** Prompt guidance keeps `,submit` for single-field search boxes rather than multi-field forms, and switching between radios in a group now reports a change cleanly.
- **Allow real non-scroll actions on `last_turn`:** After repeated refused scrolls turn scrolling off, a genuine non-scroll action (such as clicking a button already on screen) now executes instead of aborting as stuck.

### Workspace-Scoped Skydive (`--workspaces` & `ws-act`)
- **Zero-seat multi-workspace execution:** Drive unfocused Hyprland workspaces in parallel via `--workspaces N[,M]` with exclusive workspace leases, unfocused CDP focus emulation, zero-seat native AT-SPI2 lane, `--stop-before` safety boundaries, and Supervisor Receipt JSON output.
- **Liftoff & Omarchy desktop integration:** Publishes window-local cursor telemetry (`bar-status.json`) for live Skydive cursors/ripples/glows inside Liftoff overview, adds generic local PNG sprite cursor pack loading with vector fallback, dual-layer popup/download containment, per-window human yield monitoring, and 1-click Omarchy push notifications.

**Full Changelog:** https://github.com/itskaitou/oma-use/compare/v0.6.2...v0.6.3

---

## v0.6.2 (2026-12-28)

### Live browser forms & reading
- **Typing into a form field counts as an effect:** The value of a field is compared before and after a step (`"Full name" field now "Alice"`), so a run no longer waits in vain and then reports `NO_CHANGE`. Of password, payment and similar fields only whether something stands in them is told, never what.
- **Date and time fields:** Native `date`, `time`, `month`, `week` and `datetime-local` inputs take dates as people write them (`7 May 2027`, `2:30 pm`), are listed with their format (`[date:YYYY-MM-DD]`), and are checked after they were set.
- **Labels name their fields:** A field without a name of its own is listed once, under the text of its `<label>`.
- **`read_text` stays at hand:** What was read is kept as a reference after a tab, form or page of the same site, until something else is read or a password field appears.
- **Compact actions:** A reply that starts with `note!"..."` without its `«` keeps its note.

**Full Changelog:** https://github.com/itskaitou/oma-use/compare/v0.6.1...v0.6.2

---

## v0.6.1 (2026-12-28)

### Hidden Display (`oma-use bg`)
- **Pass isolated Sway displays to D-Bus-activated services ([#4](https://github.com/itskaitou/oma-use/pull/4), thanks @teo-ornn):** Updates the private D-Bus activation environment (`WAYLAND_DISPLAY` and optional `DISPLAY`) right after headless Sway starts, failing closed if the private bus or Wayland socket is missing so portals (e.g. Qt/GTK file choosers) launch cleanly inside the hidden display without leaking to the host bus.
- **Dedicated Wayland app ID for PiP peek ([#3](https://github.com/itskaitou/oma-use/pull/3), thanks @teo-ornn):** `oma-use bg peek` now launches `mpv` with `--wayland-app-id=oma-use-peek` so Hyprland rules can float and unfocus the preview independently of normal `mpv` playback.

**Full Changelog:** https://github.com/itskaitou/oma-use/compare/v0.6.0...v0.6.1

---

## v0.6.0 (2026-12-28)

### Highlights
- **Compact streaming actions & live typing:** New `«action!args»` wire format cuts per-step decode tokens ~3–5× and streams typed text directly into browser fields and native Linux apps while the model is still decoding, with instant mid-stream voice `"stop"` preemption and safe partial handover.
- **Faster native Linux app control:** Speculative AT-SPI2 turn pipelining (`NATIVE_LOOK_REUSE`), honest AT-SPI2 element feedback with mismatch coordinates, label-first compact click prompts, and hardened vague-button dialog checks.
- **Leaner & faster runtime:** New small compiled core (`state`, `windows`, layout watcher, hidden pointer), on-demand Xwayland/AT-SPI2 in `oma-use bg`, swarm memory admission guards, and socket-activated on-demand `live_vision_url` wake + fallback.
- **Voice, MCP, Remote & Android:** Live voice native-app fallback, 500 ms pre-roll + speculative pause understanding, opt-in `oma-use mcp` action tools, `--show-only` pointer mode, `oma-use remote` watch/steer/approve, and Android ADB/companion control.

### Upgrade
```bash
curl -fsSL https://raw.githubusercontent.com/itskaitou/oma-use/main/install.sh | bash
```
Or from a local clone: `git pull && ./install.sh`.

### Compact Streaming Actions & Live Typing
- **Compact wire format (`[live] compact_actions = true`):** Replaced verbose JSON action wrappers with compact `«action!args»` commands (`«click!512,340»`, `«click_type!400,50,"query",submit»`), cutting per-step decode tokens ~3–5× while keeping full backwards compatibility with JSON replies.
- **Live SSE token-by-token typing (`[live] stream_actions = true`):** Long `type` and `click_type` actions stream characters straight into browser fields (`input`, `textarea`, `contenteditable`) and native Linux apps while the VLM is still decoding.
- **Instant mid-stream stop & safe partial handover:** Spoken `"stop"` or preemption halts live typing mid-sentence with zero post-stop keystrokes. If a reply is truncated or breaks off after live input has already gone out, `oma-use` no longer retries blindly against a stale screenshot — it hands back the exact partial streamed action so the next turn inspects what is actually in the field.
- **Keep-alive & parser hardening:** Drains SSE responses cleanly for HTTP/1.1 keep-alive reuse (eliminating HTTP 499 desyncs on every second request), preserves pre-stream visual diff baselines, and handles real-world model quirks (unescaped inner quotes, parenthesized `(x,y)` coordinates, trailing `»>`/`»»` delimiters, bracketed `[ID]` selects, JSON-style `,false`/`,noenter`/`,nosubmit` flags, post-note bare actions, and 2-turn debounce for transient `ticking` DOM elements). Also stopped truncating multi-part goal verification at 600 characters.

### Native Linux App Control & Turn Pipelining
- **Native turn pipelining (`NATIVE_LOOK_REUSE`):** Speculatively prefetches the AT-SPI2 accessibility tree during post-action `settle()` and reuses the settled screenshot + element tree on the next turn when the window is unchanged.
- **Honest AT-SPI2 control feedback & label-first clicks:** Prefers the actual AT-SPI2 element name under `(x, y)` over the model's claimed label in `PrevResult`, safety approval prompts, and `--show-only`, reporting mismatches with exact coordinates (e.g. `clicked 5 at (367,627) (not '4')`). Reordered compact native click prompts to label-first (`«click!"Save",X,Y»`) to prevent coordinate blending across turns.
- **Vague-button safety hardening:** Real vague buttons (`OK`, `Yes`, `Confirm`, etc.) are always checked against the dialog's title and text even if the model mislabels the button.

### On-Demand Model Server Wake & Fallback
- **Socket-activated `live_vision_url`:** Live browser and native runs can point at an on-demand sleeping model server — `oma-use` wakes it ahead of time and serves turns from `fast_vision_url` (or `base_url`) until it is up or while it responds with HTTP 503.

### Compiled Core, Lean `oma-use bg` & Swarm Memory Guards
- **Compiled core:** Added a small compiled core for `state`, `windows`, the layout watcher, and the hidden pointer for faster polling and lower CPU overhead.
- **Lean hidden displays (`oma-use bg`):** Starts Xwayland and AT-SPI2 on demand, uses leaner Chromium flags and low-memory defaults, releases idle frames, strips host `GDK_SCALE` bleed, waits for slow pages, and automatically cleans up stopped or idle displays without leaving stale files behind.
- **Swarm memory guard:** Waits for free memory before launching new slots and reserves 900 MB per newly opened browser to prevent OOM storms on low-RAM machines.

### Voice, MCP, Remote & Android
- **Native app fallback in live voice mode:** When no browser page is in front, live voice drives the focused native Linux app via AT-SPI2 + virtual input, yielding immediately on physical mouse/keyboard input or window switch and keeping password/keyring/privilege prompts blocked.
- **Lower-latency voice endpointing:** Keeps 500 ms of speech pre-roll, runs speculative understanding while trailing silence finishes, avoids false mid-word `"stop"` triggers (e.g. `"stock prices"`), and renders HUD notes/glyphs with Pango.
- **MCP actions, second-opinion safety & `--show-only`:** Added opt-in action tools in `oma-use mcp`, optional second-opinion checks on risky actions, and pointer-only `"just show me"` mode (`oma-use run --show-only`) that highlights controls without clicking.
- **Remote control & Android:** Added `oma-use remote` to watch, steer, and approve hidden sessions from a phone, plus Android control over ADB or a small companion app.
- **Display-asleep guard:** `oma-use shot` reports immediately when a display is asleep instead of hanging.

**Full Changelog:** https://github.com/itskaitou/oma-use/compare/3b4c5ee...v0.6.0

---

## v0.5.0 (2026-12-22)
- Live CDP minimal browser loop with `text_fast_lane` picture-free single-step execution, per-site world model learning, and safety approval gates.
- Continuous silent voice mode (`oma-use voice`) with LLM intent router (`oma_use_understand`), mid-flight replacement/queueing/pace steering, and `<100ms` stop preemption.
- `oma-use mcp` read-only desktop server and `oma-use doctor` diagnostics.
- Declarative 1-shot dwindle layout arranger (`oma-use arrange`) and fixed-cadence 60 fps `wf-recorder` capture (`oma-use record`).
- Natural `--window` query, `--workspace` capture, Hyprland offscreen `grim -T`, and `--peek` safety for `oma-use shot`.
