-- oma-use-place.lua: puts a window an agent opens on the agent's workspace, before it is drawn.
--
-- Hyprland opens every new window on the focused workspace with focus. Moving it afterwards is too late: it has been seen
-- and has taken the keyboard. A window rule decides in time, but a rule can only name a class, and a browser that is
-- already running opens an agent's page with the same class and process as the user's own windows. So the decision is made
-- per window, on Hyprland's window.class event, which comes with the process id just before the window is mapped: a rule
-- for exactly that window is switched on, and off again as soon as it has opened.
--
-- Which windows, in this order:
--   1. one `oma-use launch --workspace N` is waiting for (expect), used up by the first window that fits
--   2. a further window of an app an agent opened: where that app is
--   3. with adopt on (oma_use_place.setup{ adopt = true } in hyprland.lua), a window of any other process an agent
--      started, however it was started (ssh, systemd-run, setsid): the workspace of the window it was started from, else
--      $OMA_USE_WORKSPACE, else where it was when an agent restarts it, else one with no window of the user's. Never
--      with focus.
-- Every other window is left alone. Loading this again keeps what it already knows.
local VERSION = 2 -- of what is kept between loads; also in oma_use_place.py
local before = rawget(_G, "oma_use_place")
local P = before
if not P or P.version ~= VERSION then -- an update over a running session: only the settings carry over
  P = { version = VERSION, waiting = {}, last = {}, pending = {}, slots = {}, opts = before and before.opts or {} }
  for _, subscription in ipairs(before and before.subscriptions or {}) do subscription:remove() end
end
_G.oma_use_place = P

local TAG = "oma-use-agent"
local RULE = "oma-use-place-"
local MARKERS = { "OMA_USE_AGENT", "CLAUDECODE", "CODEX_SANDBOX", "CODEX_THREAD_ID", "GEMINI_CLI", "CURSOR_AGENT", "OPENCODE", "AI_AGENT" }

local function read(path)
  local f = io.open(path, "rb")
  if not f then return nil end
  local s = f:read("*a")
  f:close()
  return s
end

local function parent(pid)
  local stat = read("/proc/" .. pid .. "/stat")
  return stat and tonumber(stat:match("^.*%)%s+%S+%s+(%d+)")) or nil
end

local function env_of(pid)
  local env = {}
  for key, value in (read("/proc/" .. pid .. "/environ") or ""):gmatch("([%w_]+)=([^%z]*)") do env[key] = value end
  return env
end

local function login_of(pid)
  return (read("/proc/" .. pid .. "/sessionid") or ""):match("%d+")
end

local function tagged(w)
  for _, tag in ipairs(type(w.tags) == "table" and w.tags or {}) do
    if tag:gsub("%*$", "") == TAG then return true end
  end
  return false
end

-- The name a rule takes for a workspace.
local function name_of(ws)
  if not ws then return nil end
  if ws.special then return ws.name end
  return ws.id and ws.id > 0 and tostring(ws.id) or ("name:" .. ws.name)
end

-- Where [pid]'s newest-focused window is, and whether an agent opened it.
local function home_of(pid)
  local best, agent
  for _, w in ipairs(hl.get_windows()) do
    if w.pid == pid and w.mapped and w.workspace then
      agent = agent or tagged(w)
      if not best or w.focus_history_id < best.focus_history_id then best = w end
    end
  end
  return best and name_of(best.workspace), agent
end

-- A workspace out of sight with nothing of the user's on it: one that holds only agents' windows, else the first empty one.
local function spare()
  local used, shared = {}, nil
  for _, ws in ipairs(hl.get_workspaces()) do
    if ws.id and (ws.windows > 0 or ws.visible) then used[ws.id] = true end
    if ws.id and ws.id > 0 and ws.windows > 0 and not ws.visible and not shared then
      shared = ws.id
      for _, w in ipairs(hl.get_workspace_windows(ws)) do
        if not tagged(w) then shared = nil end
      end
    end
  end
  if shared then return tostring(shared) end
  for id = 1, 99 do
    if not used[id] then return tostring(id) end
  end
end

-- `systemd-run` leaves a unit described as "[systemd-run] COMMAND". A Chromium or Electron app leaves that unit's cgroup
-- for one of its own, so the unit is also looked for by the program it runs.
local function by_systemd_run(pid)
  local dir = (os.getenv("XDG_RUNTIME_DIR") or "") .. "/systemd/transient/"
  local leaf = (read("/proc/" .. pid .. "/cgroup") or ""):match("([^/\n]+)\n?$") or ""
  if leaf == (read("/proc/self/cgroup") or ""):match("([^/\n]+)\n?$") then return false end -- the compositor's own
  if leaf:match("^app%-Hyprland%-") or leaf:match("^omarchy%-") then return false end
  if (read(dir .. leaf) or ""):find("\nDescription=[systemd-run] ", 1, true) then return true end
  if not leaf:match("^app%-.*%-" .. pid .. "%.scope$") then return false end
  local program = (read("/proc/" .. pid .. "/cmdline") or ""):match("^[^%z ]+")
  if not program or program:find("[^%w%./_+-]") then return false end
  local found = io.popen("grep -lsE '^Description=\\[systemd-run\\] ' " .. dir .. "*.service 2>/dev/null")
  if not found then return false end
  local units = found:read("*a")
  found:close()
  for unit in units:gmatch("[^\n]+") do
    if not unit:match("/omarchy%-[^/]*$") and (read(unit) or ""):find('"' .. program .. '"', 1, true) then return true end
  end
  return false
end

-- Whether an agent started [pid], and the workspace it says or shows it belongs to.
local function agent_origin(pid)
  local at, marked, said, near = pid, false, nil, nil
  local own = { [login_of("self") or ""] = true, [login_of(os.getenv("MANAGERPID") or "self") or ""] = true }
  local login = login_of(pid)
  local away = login and not own[login]
  local compositor = tonumber((read("/proc/self/stat") or ""):match("^%d+")) -- how Hyprland itself was started says nothing
  for _ = 1, 12 do
    if not at or at <= 1 or at == compositor then break end
    if at ~= pid and not near then near = home_of(at) end
    local env = env_of(at)
    said = said or env.OMA_USE_WORKSPACE
    for _, list in ipairs({ MARKERS, P.opts.markers or {} }) do
      for _, key in ipairs(list) do marked = marked or (env[key] or "") ~= "" end
    end
    if near then break end
    at = parent(at)
  end
  if not (marked or away or by_systemd_run(pid)) then return false end
  if said and not said:match("^[%w][%w:_-]*$") then said = nil end
  return true, near or said
end

local function app_window(class)
  return class:match("^[%a-]+%-.+%-Default$") or class:match("^[%a-]+%-.+%-Profile_%d+$") or class:match("^crx_")
end

local function expected(w)
  local now = os.time()
  for i = #P.waiting, 1, -1 do
    if P.waiting[i].till < now then table.remove(P.waiting, i) end
  end
  for i, e in ipairs(P.waiting) do
    if e.pids[w.pid] and (e.app == nil or e.app == (app_window(w.class) ~= nil)) then
      if e.once then table.remove(P.waiting, i) end
      return e
    end
  end
end

-- Switches on a rule for the one window about to open: its exact class, until it has.
local function arm(w, workspace, sticky)
  local slot = 1
  while P.slots[slot] do slot = slot + 1 end
  local class = "^" .. w.class:gsub("[%^%$%(%)%%%.%[%]%*%+%-%?%{%}%|\\]", "\\%0") .. "$"
  P.slots[slot] = w.address
  P.pending[w.address] = { slot = slot, workspace = workspace, sticky = sticky, class = class, at = os.time() }
  hl.window_rule({ name = RULE .. slot, enabled = true, match = { class = class }, workspace = workspace .. " silent", no_initial_focus = true })
end

local function disarm(address)
  local p = P.pending[address]
  if not p then return nil end
  P.pending[address], P.slots[p.slot] = nil, nil
  hl.window_rule({ name = RULE .. p.slot, enabled = false, match = { class = p.class }, workspace = p.workspace .. " silent", no_initial_focus = true })
  return p
end

-- An app an agent closes and starts again belongs where it was. The user's own last terminal says nothing about an agent's
-- next one, so a window of theirs counts only when it closed just now, and never for a workspace they are looking at.
local function came_from(class)
  local last = P.last[class]
  if not last then return nil end
  if last.agent then return last.workspace end
  if os.time() - last.at > 60 then return nil end
  for _, monitor in ipairs(hl.get_monitors()) do
    if name_of(monitor.active_workspace) == last.workspace or name_of(monitor.active_special_workspace) == last.workspace then return nil end
  end
  return last.workspace
end

local function on_class(w)
  if not w or w.mapped or not w.class or w.class == "" or P.pending[w.address] then return end
  for address, p in pairs(P.pending) do
    if os.time() - p.at > 10 then disarm(address) end -- it never opened
  end
  local e = expected(w)
  if e then return arm(w, e.workspace, e.sticky) end
  local home, agents = home_of(w.pid)
  if agents then return arm(w, home, true) end
  if home or not P.opts.adopt then return end
  local agent, workspace = agent_origin(w.pid)
  if agent then arm(w, workspace or came_from(w.class) or spare() or "1", true) end
end

local function on_open(w)
  local p = w and disarm(w.address)
  if not p then return end
  if p.sticky then hl.dispatch(hl.dsp.window.tag({ tag = "+" .. TAG, window = w })) end
  -- Two windows of one class for two workspaces at the same moment: the later rule won both. Put this one right.
  if name_of(w.workspace) ~= p.workspace and not p.workspace:match("^special") then
    local before = hl.get_active_window()
    hl.dispatch(hl.dsp.window.move({ workspace = p.workspace, follow = false, window = w }))
    if before and before.address ~= w.address then hl.dispatch(hl.dsp.focus({ window = before })) end
  end
end

local function on_close(w)
  if not w then return end
  disarm(w.address)
  if w.class and w.workspace then P.last[w.class] = { workspace = name_of(w.workspace), agent = tagged(w), at = os.time() } end
end

-- The next window of one of [pids] opens on [workspace]. app: true for a browser's --app window, false for a plain one, nil
-- for either. once = false keeps it up for `seconds`. Returns nothing; forget(id) ends it.
function P.expect(e)
  local pids = {}
  for _, pid in ipairs(e.pids) do pids[pid] = true end
  table.insert(P.waiting, { id = e.id, workspace = tostring(e.workspace), pids = pids, app = e.app, once = e.once ~= false, sticky = e.sticky, till = os.time() + (e.seconds or 10) })
end

function P.forget(id)
  for i = #P.waiting, 1, -1 do
    if P.waiting[i].id == id then table.remove(P.waiting, i) end
  end
end

function P.setup(opts)
  P.opts = opts or {}
end

-- A fault here must never reach the user as a config error, nor stop a window from opening.
for _, subscription in ipairs(P.subscriptions or {}) do subscription:remove() end
P.subscriptions = {}
for event, handler in pairs({ ["window.class"] = on_class, ["window.open"] = on_open, ["window.close"] = on_close }) do
  P.subscriptions[#P.subscriptions + 1] = hl.on(event, function(w)
    local ok, problem = pcall(handler, w)
    if not ok then P.problem = tostring(problem) end
  end)
end
return P
