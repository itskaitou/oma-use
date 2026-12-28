# Design Doc & Slice Plan: Workspace-Scoped Skydive (`--workspaces`) & Supervisor Skill

- **Branch / Worktree:** `feat/workspace-skydive` (`/home/kaito/Projects/oma-use-ws-skydive`, branched off `main` @ `1099cd2`)
- **Status:** Proposal for review (no code changes yet; `BarWidget.qml` intentionally untouched)
- **Scope:** Public MIT `oma-use` architecture for zero-hijack, multi-workspace live desktop collaboration

---

## 1. Problem & Core Mental Model

Today, `oma-use` has two poles that leave a gap right where everyday human–agent collaboration actually happens:

1. **Hidden Background Display (`oma-use bg`):** Full isolation (own Wayland seat, cursor, keyboard, clipboard, fresh browser profile). Ideal for cleanroom QA, parallel swarms, and destructive tests — *not* for finishing work inside the user's already-open, logged-in desktop sessions.
2. **Live Desktop Control (`oma-use click/scroll/type`, `oma-use run --live`):**
   - `oma-use click/scroll/type` injects into Hyprland's single physical seat (`seat0`) via `zwlr_virtual_pointer_v1`, hijacking the user's real cursor and focus.
   - `oma-use run --live` (`lib/oma_use_runner.py:2878`) currently skips the fast zero-seat CDP loop (`oma_use_cdp_live.py`), which is only reached via `oma-use voice --live` and `oma-use mcp --allow-act`.
   - `oma_used_skydive.py` already models spatial scopes (`bg`, `half`, `monitor`, `window`, `box`, `full`) and an independent colored cursor overlay, **but has no `workspace:<N>` / `workspaces:<N,M>` scope** and no workspace-filtered cursor rendering.

### The Target Model: **Supervisor (Brain) + Skydive (Fast Hands) on Leased Workspaces**

A human thinks in **workspaces**, not single locked windows or invisible headless boxes:
> *"Go work on Workspace 8 (or Workspaces 6 and 8) — across whatever browser tabs, terminals, or apps you need — with your own colored cursor, while I keep using Workspace 1 or the left pane of Workspace 8 undisturbed."*

This splits cleanly into two tiers:

| Role | Who Runs It | Responsibility |
| :--- | :--- | :--- |
| **Supervisor (Brain)** | Any frontier coding agent the user is talking to (Claude, Gemini, Codex, etc.) via the `oma-use` skill | Understands user intent, breaks messy tasks into crisp bounded goals with explicit stop conditions (`--stop-before`), verifies the structured receipt + final screenshot, issues targeted corrections if needed, and reports back. |
| **Fast Hands (Motor Cortex)** | `oma-use` Skydive (`text_fast_lane` on fast local VLM + speculative decoding at ~35–75 ms/step, with single-frame VLM fallback) | Executes DOM/AT-SPI2/UI steps on leased workspace(s) with its own colored cursor, zero physical mouse/focus hijack, strict in-process safety gates, and returns a verifiable JSON receipt. |

---

## 1.5 Automatic Mode Selection (Supervisor Intent Routing)

Agents using `oma-use` choose between the three modes from one question — **does this task need something already open / logged-in on the live desktop, or is it isolated/testing/parallel work?**

| User Intent | Mode Fired Automatically | Why |
| :--- | :--- | :--- |
| Look, screenshot, tile, arrange, or point to a control | **Look & Arrange** (`shot`, `arrange`, `run --show-only`) | Read-only or 1-frame compositor layout; ~20 ms, zero input. |
| Act inside an already-open tab, logged-in app, or named workspace (`ws 8`) | **Live Workspace Skydive** (`run --workspaces N`) | Drives real desktop windows via zero-seat CDP / AT-SPI2 with a workspace-filtered colored cursor — never hijacks physical mouse/focus. |
| Test a newly built app, inspect a fresh URL, run cleanroom QA or parallel browser swarms | **Hidden Cleanroom** (`bg` / `swarm`) | Isolated Sway display + fresh browser profile; zero risk to live tabs/logins, supports N parallel slots. |

---

## 2. End-to-End UX

1. **User asks any agent:** *"Finish configuring that desktop on Workspace 8 — pick Noctua fan, US cable, black tiles, USB-C + USB-A cards, and stop before Add To Bag."*
2. **Supervisor invokes one command:**
   ```bash
   oma-use run --workspaces 8 \
     --agent "supervisor-1" \
     --stop-before "Add To Bag" \
     --json \
     "Select None for Secondary Storage, None for OS, Noctua NF-A12x25 for CPU Fan, US/CA Power Cable, Quick select Black Straight tiles, Quick select Expansion Cards. Stop before Add To Bag and return the final Est. Price."
   ```
3. **Zero interruption to the user:**
   - The user's physical mouse never moves and keyboard focus never shifts — whether the user is on Workspace 6 or typing in a terminal on the left half of Workspace 8.
   - `oma-used` updates `~/.local/state/oma-use/bar-status.json` via `update_bar_status()` (`lib/oma_use_telemetry.py:69`) so the existing top-bar indicator lights up with active workspace + agent status.
   - **Workspace-filtered Skydive cursor:** When the user looks at Workspace 8, they see a smooth colored cursor + label badge (`Skydive`) clicking through the page at ~50–100 ms/step. When the user switches to Workspace 6, that cursor is hidden automatically so it never floats over unrelated windows.
   - **Per-window human yield:** If the user moves their own mouse into the *exact* window Skydive is driving and clicks, Skydive pauses and yields that window instead of fighting. Working in any *other* window or workspace never interrupts Skydive.
4. **Structured Supervisor Receipt:** Skydive exits with a compact JSON receipt:
   ```json
   {
     "ok": true,
     "status": "stopped_at_boundary",
     "workspaces": [8],
     "stopped_before": "Add To Bag",
     "steps": 6,
     "lane_breakdown": {"cdp_fast": 6, "vision": 0},
     "elapsed_ms": 1840,
     "windows_touched": ["0xaaab18667760"],
     "summary": "Selected None/None/Noctua/US-CA/Black tiles/USB-C+USB-A. Est. Price: $4,038.00.",
     "final_screenshot": "/run/user/1000/oma-use/receipts/ws8-final.png",
     "trace_path": "~/.local/state/oma-use/live.log"
   }
   ```
5. **Supervisor verifies & closes the loop:** The Supervisor inspects the receipt (and `final_screenshot` if needed). If a checkbox or dropdown was missed, it sends a 1-step corrective `oma-use run --workspaces 8` call before reporting done to the user.

---

## 3. System Architecture (Grounded in Current Codebase)

### 3.1 Workspace Scopes & Lease Locking (`lib/oma_used_skydive.py`, `bin/oma-used`)

Extend `ScopeLease` (`lib/oma_used_skydive.py:22`) and `ScopeManager.parse_and_set` (`L140-L185`):
- Add `workspaces: tuple[int, ...] = ()` and scope values `"workspace"` / `"workspaces"`:
  - Syntax: `workspace:8`, `workspaces:6,8`, or `unfocused` (any workspace not currently holding the user's focused window, or any window on the active workspace other than the user's focused window).
- **Per-workspace / per-tab lease lock in `oma-used`:**
  - Two concurrent agents cannot drive the same workspace or the same CDP tab simultaneously.
  - Default policy: `conflict="error"` returns `{"ok": false, "error": "lease.busy", "holder": "<agent_id>", "workspaces": [8]}` (optional `--wait` queues cleanly).
  - Leases auto-expire on client disconnect or configurable TTL so crashed agents never strand a workspace lock.
- **Lane router (`select_execution_lane`, `L422-L433`):**
  ```
  bg -> mpris -> cdp (browsers/web apps) -> atspi (unfocused native UI) -> oma_seat (Hyprland plugin) -> live_seat (last-resort opt-in only)
  ```
  Crucial invariant: **In `--workspaces` mode, `live_seat` (physical `seat0` mouse hijack) is disabled by default** (`--allow-seat-borrow` required to opt in). An agent either acts zero-seat or returns `cannot: no_zero_seat_lane` so it *never* silently hijacks the user's mouse.

### 3.2 Workspace-Filtered Skydive Cursor Stage (`bin/oma-used`, `lib/oma_used_hud.py`)

Currently `cursor.update` (`bin/oma-used:910`) paints on the live HUD regardless of which workspace is active.
- Add `workspace: int | None` to `cursor.update`, `annotate.show`, and `fence` payloads.
- Track active workspace per monitor from Hyprland's compositor state stream (`oma_used_compositor.py`).
- In `oma_used_hud.py`: render a cursor/fence/annotation **only on monitors whose active workspace matches `cursor.workspace`** (or `workspace is None` for global notices). When the user switches away from Workspace 8, Workspace 8's agent cursor vanishes in the same frame; when the user switches back, it reappears cleanly at the agent's live coordinates.

### 3.3 Unfocused-Workspace Zero-Seat CDP + Skydive `text_fast_lane` (`lib/oma_use_cdp_live.py`)

`oma_use_cdp_live.py` already implements:
- Zero-seat `Input.*` mouse/scroll/keyboard dispatch over loopback CDP (`127.0.0.1:9222` / `[::1]:9222`)
- `text_fast_lane` (`L2667`) + streaming SSE compact actions (~35–75 ms/step)
- `_window_workspace(w)` (`L410`) and tab-to-window resolution (`L354-L390`)

Three targeted changes unlock unfocused multi-workspace operation:
1. **Workspace filter in `find_live_cdp_tab` (`L426-L545`):** Accept `workspaces: set[int] | None`. When set, restrict candidates to browser windows whose `_window_workspace(w) in workspaces` (and reject windows on unleased workspaces even if focused).
2. **Fix hidden-workspace false `BEHIND` aborts (`L149`, `L337`, `L1421`, `L1693`):**
   - Currently `_STAMP_JS` (`L1421`) returns `""` and `is_hidden()` (`L1693`) triggers `BEHIND` whenever `document.visibilityState === "hidden"`.
   - On Wayland/Hyprland, a front tab in an unfocused workspace may report `visibilityState === "hidden"` even though it is still the active tab of its window.
   - When `allow_background_workspace=True`:
     - Enable `Emulation.setFocusEmulationEnabled({"enabled": True})` on the target CDP session for the duration of the run (restored on exit) so Chromium keeps timers/layout/React updates alive on hidden workspaces.
     - Detect actual tab-switch behind-another-tab by checking the window's Hyprland title against the target tab (or CDP `Target.getTargetInfo` / `attached` active-tab check) rather than blindly aborting on `visibilityState`.
     - Remove the `document.visibilityState !== 'visible'` bailout in `_STAMP_JS` when `allow_background_workspace=True`.
3. **Hard `--stop-before "<control>"` boundary:** Pass an optional stop matcher into `SafetyGuard` + the fast-lane prompt so the loop stops *before* clicking a matching control (e.g. `"Add To Bag"`, `"Checkout"`, `"Send"`) and returns `status: "stopped_at_boundary"` + final state.

### 3.4 Wiring `oma-use run --workspaces` & Direct Zero-Seat CLI Verbs (`lib/oma_use_runner.py`, `bin/oma-use`)

- Fix the routing gap at `lib/oma_use_runner.py:2878`: when `workspaces` is set (or `--live` targets a CDP browser window), dispatch into `oma_use_cdp_live.run_live_cdp_goal` (with `text_fast_lane`, `rpc_fn` for workspace-filtered Skydive cursor, and `SafetyGuard`) instead of falling through to the raw SHM/virtual-pointer loop.
- Support multi-window switching *inside* the leased workspace set:
  - Add a `switch_window` / `open_window` action scoped strictly to `workspaces`: launching an app uses `hyprctl dispatch exec "[workspace <N> silent] <cmd>"`, and `oma-use arrange --workspace <N>` tiles only inside leased workspaces.
- Expose deterministic zero-seat primitives for Supervisor overrides:
  - `oma-use --workspace 8 read|tree|click|type|scroll` routes through the exact same zero-seat lane (CDP for browsers, AT-SPI2 / `oma-seat` for native apps) and refuses to move `seat0`.

### 3.5 Unfocused Native Apps (Two Sub-Layers)

- **Layer A — Zero-Plugin AT-SPI2 Fast Lane (`lib/oma_use_native_live.py`):**
  - Read unfocused window accessibility tree via AT-SPI2, feed elements into the same `text_fast_lane` prompt, and invoke `Action.DoAction("click")` / `EditableText.setTextContents` / `Value` over D-Bus without touching `seat0` or Hyprland focus.
  - Use offscreen `grim -T <stableId>` (already in `oma-use shot --workspace N`) when `need_vision` triggers.
  - Animate the workspace-filtered Skydive cursor over the element's window-mapped coordinates.
- **Layer B — Universal Hyprland C++ Plugin (`plugin/oma-seat/`, optional follow-up):**
  - Verified in Hyprland 0.57 headers (`/usr/include/hyprland/src/managers/SeatManager.hpp:119`): `g_pSeatManager->seatResourceForClient(wl_client*)` exposes each client's `CWLSeatResource` (`m_pointers`, `m_keyboards`) to plugins.
  - Plugin maintains a per-workspace virtual cursor `(x, y)`, hit-tests against windows on Workspace `N`, and dispatches synthetic `wl_pointer`/`wl_keyboard` events directly to the target window's `wl_client` without modifying `g_pSeatManager->m_state` (physical cursor / active focus).
  - **Hybrid invariant:** Browsers ALWAYS stay on CDP even when `oma-seat` is loaded, preventing collisions when the user and agent drive two windows of the same browser process on different workspaces.

---

## 4. Edge Cases & Mitigations

| # | Edge Case | Failure Mode Without Guardrail | Mitigation |
| :--- | :--- | :--- | :--- |
| 1 | **Same-process multi-window browser** (user in Brave on ws 1, agent in Brave on ws 8) | Raw Wayland `wl_pointer` injection collides on the shared `wl_client` | Browsers **always** route through CDP (`Input.*`), which addresses tabs independently inside one process. |
| 2 | **Hidden-workspace Chromium throttling** | React/SPA pages pause timers or `visibilityState` returns `hidden`, causing `BEHIND` aborts or stale frames | `Emulation.setFocusEmulationEnabled(true)` during run + Hyprland-title active-tab check + real-SPA stress test on hidden workspaces. |
| 3 | **Human + Agent in the same window** | User clicks the same form Skydive is filling, causing race/fight — or conversely, user typing in another pane falsely kills Skydive | **Per-window yield:** only pause/yield if physical pointer enters/clicks or focuses the *exact window* Skydive is currently targeting; ignore activity in other windows/workspaces. |
| 4 | **Two agents on the same workspace** | Two chat threads spawn overlapping cursors fighting over one tab | `oma-used` holds a strict per-workspace / per-tab lease lock; second caller receives `lease.busy` (or waits if `--wait`). |
| 5 | **Shared live clipboard** | Agent `wl-copy` / `Ctrl+V` overwrites what the user copied on another workspace | Live workspace lanes **never** read or write the Wayland clipboard (use CDP `Input.insertText`, AT-SPI2 `EditableText`, or synthetic keystrokes). |
| 6 | **Popup / OAuth / file-picker focus steal** | Clicking a button opens a dialog or new window on the user's active workspace instead of ws 8 | App launches use `[workspace N silent]`; `oma-used` watches `openwindow` events from leased PIDs, moves non-auth child windows back silently, and pauses for the user on auth/file-picker dialogs. |
| 7 | **Unchecked Supervisor power / safety bypass** | Any coding agent invoking the skill might try to auto-approve checkout, auth, delete, or CAPTCHA | Safety gates (`auth`, `financial`, `publish`, `destructive`, `privilege`, CAPTCHA) live **inside `oma-use`** (`SafetyGuard` + `oma_use_second_opinion`) and cannot be bypassed by CLI flags without explicit user approval; `<15 ms` panic stop via bar pill / `Esc`. |

---

## 5. Ordered Slice Plan

Each slice is independently verifiable, committed on `feat/workspace-skydive`, and stress-tested before moving to the next. No tests may touch the user's live desktop or live browser `:9222` (all automated tests run against isolated nested/mocked compositors and loopback CDP test browsers).

### Slice 1 — Workspace Scopes, Lease Locks & Workspace-Filtered Skydive Cursor
- **Files:** `lib/oma_used_skydive.py`, `bin/oma-used`, `lib/oma_used_hud.py`, `test/test_workspace_scopes.py`
- **Deliverables:**
  - `ScopeManager` parses `workspace:N` and `workspaces:N,M` and enforces per-workspace exclusive leases with holder reporting & disconnect cleanup.
  - `cursor.update`, `annotate.show`, and `fence` accept `workspace: int`; HUD renders them strictly when the monitor's active workspace matches.
  - `update_bar_status` publishes active leased workspaces + agent label (no `BarWidget.qml` edits).
- **Verification:** Unit + daemon RPC stress tests: 8 concurrent agents contending for overlapping workspace leases, rapid workspace-switch HUD visibility filtering, stale-client lease reaping.

### Slice 2 — Unfocused-Workspace Zero-Seat CDP + Skydive `text_fast_lane`
- **Files:** `lib/oma_use_cdp_live.py`, `test/test_workspace_cdp.py`
- **Deliverables:**
  - `find_live_cdp_tab(..., workspaces={...})` strictly scopes to browser windows in leased workspaces.
  - Background-workspace support (`allow_background_workspace=True`, `Emulation.setFocusEmulationEnabled(true)`, fixed `_STAMP_JS` / active-tab detection so unfocused workspaces don't false-abort with `BEHIND`).
  - `--stop-before "<control>"` boundary enforcement in `SafetyGuard` + prompt.
  - Zero clipboard access assertion.
- **Verification:** Heavyweight test with multi-window headless Chromium across 2 mocked workspaces (including dynamic SPA DOM updates while hidden, tab-switch `BEHIND` detection, and same-process concurrent tab control).

### Slice 3 — CLI, `run_goal` Wiring & Supervisor Receipt Contract
- **Files:** `lib/oma_use_runner.py`, `bin/oma-use`, `lib/oma_use_act.py`, `test/test_workspace_runner.py`
- **Deliverables:**
  - Wire `oma-use run --workspaces 8 [--stop-before ...] [--json] "<goal>"` through `oma_use_cdp_live` (`text_fast_lane`) + workspace-filtered Skydive cursor — never falling back to physical `seat0` virtual pointer unless explicitly opted in.
  - Emit the standardized **Supervisor Receipt JSON** (steps, lane counts, summary, stopped boundary, `final_screenshot`, `windows_touched`).
  - Add direct zero-seat verbs `oma-use --workspace N read|tree|click|type|scroll` for deterministic Supervisor follow-ups.
- **Verification:** End-to-end CLI tests verifying zero `zwlr_virtual_pointer_v1` calls, accurate receipt schema, and `--stop-before` halts.

### Slice 4 — Multi-Workspace Window Hygiene & Per-Window Human Yield
- **Files:** `lib/oma_used_skydive.py`, `bin/oma-used`, `lib/oma_use_cdp_live.py`, `test/test_workspace_hygiene.py`
- **Deliverables:**
  - Silent window launching (`[workspace N silent]`) and multi-workspace switching (`workspaces:6,8`) inside the run loop.
  - Child-window / popup watcher pinning non-auth child windows of leased PIDs to the leased workspace; immediate pause + Supervisor notification on auth/file-picker dialogs.
  - Per-window human yield (only pause when the user interacts with the *specific* target window, never on mouse/key activity in other panes or workspaces).
- **Verification:** Simulated concurrent human activity in sibling pane & other workspace (must NOT abort), plus click inside active target window (must yield within `<50 ms`).

### Slice 5 — Universal Supervisor Skill & Heavyweight Stress Gauntlet
- **Files:** `skill/SKILL.md`, `README.md`, `test/stress_workspace_skydive.py`
- **Deliverables:**
  - Update `skill/SKILL.md` with clear Supervisor rules: when to use `oma-use run --workspaces ...` vs `oma-use bg` vs `oma-use shot`, how to write crisp bounded goals with `--stop-before`, and how to verify receipts.
  - Heavyweight stress gauntlet: 20-step rapid `text_fast_lane` workflow across 2 hidden workspaces, same-process multi-window browser load, concurrent-agent lease storm, safety gate refusal (financial/auth/CAPTCHA), and zero-leak cleanup check.
- **Verification:** Full `test/run.sh` + stress gauntlet pass with zero live-desktop touches.

### Slice 6 — Unfocused Native Apps (Layer A: AT-SPI2 Fast Lane → Layer B: `oma-seat` Hyprland Plugin)
- **Slice 6a (Zero-Plugin AT-SPI2):** Extend `oma_use_native_live.py` with zero-seat AT-SPI2 `DoAction`/`EditableText`/`Value` + offscreen `grim -T` vision fallback + Skydive cursor for unfocused GTK/Qt/native windows.
- **Slice 6b (`plugin/oma-seat/`, optional):** Prototype & stress-test the Hyprland 0.57 C++ plugin using `CSeatManager::seatResourceForClient(wl_client*)` for custom-rendered native windows without AT-SPI2/CDP, keeping browsers strictly on CDP.

---

## 6. Approved Design Defaults

1. **Default `--live` scope for coding agents:** Require explicit `--workspaces` (or `--window`); voice mode continues to allow current-workspace-unfocused steering.
2. **Same-window human yield behavior:** Pause and yield control back to the Supervisor immediately when the user clicks or focuses the exact window Skydive is driving (never auto-resume blindly).
3. **Slice 6b (`oma-seat` Hyprland C++ plugin) priority:** Ship Slices 1–5 + Slice 6a (CDP + AT-SPI2, zero Hyprland C++ plugin maintenance) first and evaluate in daily use before deciding whether Slice 6b is needed.
