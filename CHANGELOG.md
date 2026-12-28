# Changelog

All notable updates to `oma-use` are documented here so users and contributors can see what changed and why.

## Unreleased (since v0.5.0)

### Compact Streaming Actions & Live Typing (2026-12-26 – 2026-12-27)
- **Compact wire format (`[live] compact_actions = true`):** Replaced verbose JSON action wrappers with compact `«action!args»` commands (`«click!512,340»`, `«click_type!400,50,"query",submit»`), cutting per-step decode tokens roughly 3–5× while keeping full backwards compatibility with JSON replies.
- **Live SSE token-by-token typing (`[live] stream_actions = true`):** Long `type` and `click_type` actions now stream characters straight into browser fields (`input`, `textarea`, `contenteditable`) and native Linux apps while the VLM is still decoding, cutting time-to-first-character ~3–4×.
- **Instant mid-stream stop & safe partial handover:** Spoken `"stop"` or preemption halts live typing mid-sentence with zero post-stop keystrokes. If a reply is truncated or breaks off after live input has already gone out, `oma-use` no longer retries blindly against a stale screenshot — it hands back the exact partial streamed action so the next turn inspects what is actually in the field.
- **Keep-alive & parser hardening:** Properly drains SSE responses for HTTP/1.1 keep-alive reuse (eliminating HTTP 499 desyncs on every second request), preserves pre-stream visual diff baselines, and handles real-world model quirks (unescaped inner quotes, parenthesized `(x,y)` coordinates, trailing `»>`/`»»` delimiters, bracketed `[ID]` selects, JSON-style `,false`/`,noenter`/`,nosubmit` flags, post-note bare actions, and 2-turn debounce for transient `ticking` DOM elements). Also stopped truncating multi-part goal verification at 600 characters.

### Native Linux App Control & Turn Pipelining (2026-12-26 – 2026-12-27)
- **Native turn pipelining (`NATIVE_LOOK_REUSE`):** Speculatively prefetches the AT-SPI2 accessibility tree during post-action `settle()` and reuses the settled screenshot + element tree on the next turn when the window is unchanged, cutting per-step latency in multi-click native apps.
- **Honest AT-SPI2 control feedback & label-first clicks:** Prefers the actual AT-SPI2 element name under `(x, y)` over the model's claimed label in `PrevResult`, safety approval prompts, and `--show-only`, reporting mismatches with exact coordinates (e.g. `clicked 5 at (367,627) (not '4')`). Reordered compact native click prompts to label-first (`«click!"Save",X,Y»`) to prevent coordinate blending across turns.
- **Vague-button safety hardening:** Real vague buttons (`OK`, `Yes`, `Confirm`, etc.) are now always checked against the dialog's title and text even if the model mislabels the button.

### On-Demand Model Server Wake & Fallback (2026-12-27)
- **Socket-activated `live_vision_url`:** Live browser and native runs can point at an on-demand sleeping model server — `oma-use` wakes it ahead of time and serves turns from `fast_vision_url` (or `base_url`) until it is up or while it responds with HTTP 503.

### Compiled Core, Lean `oma-use bg` & Swarm Memory Guards (2026-12-27)
- **Compiled core:** Added a small compiled core for `state`, `windows`, the layout watcher, and the hidden pointer for faster polling and lower CPU overhead.
- **Lean hidden displays (`oma-use bg`):** Starts Xwayland and AT-SPI2 on demand, uses leaner Chromium flags and low-memory defaults, releases idle frames, strips host `GDK_SCALE` bleed, waits for slow pages, and automatically cleans up stopped or idle displays without leaving stale files behind.
- **Swarm memory guard:** Waits for free memory before launching new slots and reserves 900 MB per newly opened browser to prevent OOM storms on low-RAM machines.

### Voice, MCP, Remote & Android (2026-12-22 – 2026-12-24)
- **Native app fallback in live voice mode:** When no browser page is in front, live voice drives the focused native Linux app via AT-SPI2 + virtual input, yielding immediately on physical mouse/keyboard input or window switch and keeping password/keyring/privilege prompts blocked.
- **Lower-latency voice endpointing:** Keeps 500 ms of speech pre-roll, runs speculative understanding while trailing silence finishes, avoids false mid-word `"stop"` triggers (e.g. `"stock prices"`), and renders HUD notes/glyphs with Pango.
- **MCP actions, second-opinion safety & `--show-only`:** Added opt-in action tools in `oma-use mcp`, optional second-opinion checks on risky actions, and pointer-only `"just show me"` mode (`oma-use run --show-only`) that highlights controls without clicking.
- **Remote control & Android:** Added `oma-use remote` to watch, steer, and approve hidden sessions from a phone, plus Android control over ADB or a small companion app.
- **Display-asleep guard:** `oma-use shot` now reports immediately when a display is asleep instead of hanging.

---

## v0.5.0 (2026-12-22)
- Live CDP minimal browser loop with `text_fast_lane` picture-free single-step execution, per-site world model learning, and safety approval gates.
- Continuous silent voice mode (`oma-use voice`) with LLM intent router (`oma_use_understand`), mid-flight replacement/queueing/pace steering, and `<100ms` stop preemption.
- `oma-use mcp` read-only desktop server and `oma-use doctor` diagnostics.
- Declarative 1-shot dwindle layout arranger (`oma-use arrange`) and fixed-cadence 60 fps `wf-recorder` capture (`oma-use record`).
- Natural `--window` query, `--workspace` capture, Hyprland offscreen `grim -T`, and `--peek` safety for `oma-use shot`.
