#!/usr/bin/env python3
"""AT-SPI2 semantic UI tree, text reader, wait, and Set-of-Mark / grid helper for oma-use.

Maps surface-local Wayland AT-SPI2 element extents onto exact compositor global
coordinates using Sway window rects, caches 1-based refs in refs.json, reads visible
app text without vision tokens, waits for UI elements to appear, and renders
Set-of-Mark (--som) or pixel ruler (--grid) overlays with PIL or stock ImageMagick.
"""

import argparse
import json
import os
import select
import shutil
import subprocess
import sys
import time
import warnings

warnings.filterwarnings("ignore", category=DeprecationWarning)

INTERACTIVE_ROLES = {
    "push button",
    "toggle button",
    "link",
    "entry",
    "password text",
    "combo box",
    "check box",
    "radio button",
    "menu item",
    "check menu item",
    "radio menu item",
    "menu",
    "page tab",
    "tab",
    "spin button",
    "slider",
    "switch",
    "list item",
    "tree item",
    "text",
}

CONTAINER_ROLES = {
    "document web",
    "document frame",
    "frame",
    "window",
    "dialog",
    "panel",
    "filler",
    "scroll pane",
    "grouping",
    "section",
    "root pane",
    "layered pane",
    "viewport",
    "application",
    "desktop frame",
}

TEXT_ROLES = {
    "heading",
    "paragraph",
    "label",
    "static",
    "text",
    "entry",
    "alert",
    "status bar",
    "notification",
    "table cell",
    "list item",
    "link",
    "push button",
    "caption",
    "description value",
}

ROLE_SHORT = {
    "push button": "button",
    "toggle button": "toggle",
    "password text": "password",
    "combo box": "select",
    "check box": "checkbox",
    "radio button": "radio",
    "menu item": "menuitem",
    "check menu item": "menuitem",
    "radio menu item": "menuitem",
    "page tab": "tab",
    "spin button": "spinbox",
    "list item": "item",
    "tree item": "treeitem",
}


def get_sway_windows(swaysock: str | None) -> list[dict]:
    if not swaysock or not os.path.exists(swaysock):
        return []
    try:
        out = subprocess.check_output(
            ["swaymsg", "-s", swaysock, "-t", "get_tree"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        tree = json.loads(out)
    except Exception:
        return []

    wins = []

    def walk(node):
        if node.get("type") in ("con", "floating_con") and node.get("pid"):
            r = node.get("rect") or {}
            wins.append({
                "id": node.get("id"),
                "pid": node.get("pid"),
                "app_id": node.get("app_id") or (node.get("window_properties") or {}).get("class") or "",
                "title": node.get("name") or "",
                "focused": bool(node.get("focused")),
                "rect": [int(r.get("x", 0)), int(r.get("y", 0)), int(r.get("width", 0)), int(r.get("height", 0))],
            })
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            walk(child)

    walk(tree)
    return wins


def normalize_hyprland_clients(clients: list[dict], active_address: str = "") -> list[dict]:
    """Convert Hyprland `j/clients` (or oma-used state windows) into uniform window rects for AT-SPI2 mapping."""
    wins = []
    for c in clients or []:
        if "rect" in c and isinstance(c["rect"], list) and len(c["rect"]) == 4:
            rect = [int(v) for v in c["rect"]]
        else:
            at = c.get("at") or [0, 0]
            sz = c.get("size") or [0, 0]
            rect = [int(at[0]), int(at[1]), int(sz[0]), int(sz[1])]
        addr = c.get("address") or c.get("id") or ""
        wins.append({
            "id": addr,
            "pid": int(c.get("pid") or 0),
            "app_id": c.get("class") or c.get("app_id") or "",
            "title": c.get("title") or "",
            "focused": bool(c.get("focused") or (active_address and addr == active_address)),
            "rect": rect,
        })
    return wins


def get_hyprland_windows(clients: list[dict] | None = None) -> list[dict]:
    """Fetch Hyprland window rects via direct .socket.sock (or normalize pre-fetched clients)."""
    if clients is not None:
        return normalize_hyprland_clients(clients)
    import glob
    import socket

    rt = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
    if not sig:
        cands = sorted(glob.glob(os.path.join(rt, "hypr", "*")), key=os.path.getmtime, reverse=True)
        for c in cands:
            if os.path.exists(os.path.join(c, ".socket.sock")):
                sig = os.path.basename(c)
                break
    if not sig:
        return []
    sock_path = os.path.join(rt, "hypr", sig, ".socket.sock")
    if not os.path.exists(sock_path):
        return []

    def _req(cmd: str):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(0.8)
        try:
            s.connect(sock_path)
            s.sendall(cmd.encode("utf-8"))
            chunks = []
            while True:
                d = s.recv(65536)
                if not d:
                    break
                chunks.append(d)
            return json.loads(b"".join(chunks).decode("utf-8", "replace"))
        finally:
            s.close()

    try:
        raw_clients = _req("j/clients")
        active = _req("j/activewindow")
        active_addr = active.get("address", "") if isinstance(active, dict) else ""
        return normalize_hyprland_clients(raw_clients if isinstance(raw_clients, list) else [], active_addr)
    except Exception:
        return []


def resolve_compositor_windows(swaysock: str | None = None, windows: list[dict] | None = None) -> list[dict]:
    if windows is not None:
        return normalize_hyprland_clients(windows)
    if swaysock:
        return get_sway_windows(swaysock)
    return get_hyprland_windows()


def _ax_item_key(it: dict) -> tuple:
    return (
        it.get("app", ""),
        str(it.get("window_id", "")),
        it.get("role", ""),
        it.get("name", ""),
    )


def diff_ax_trees(prev_items: list[dict], curr_items: list[dict]) -> dict:
    """Compute a pruned incremental AX diff between two element snapshots."""
    prev_map: dict[tuple, list[dict]] = {}
    for it in prev_items or []:
        prev_map.setdefault(_ax_item_key(it), []).append(it)

    curr_map: dict[tuple, list[dict]] = {}
    for it in curr_items or []:
        curr_map.setdefault(_ax_item_key(it), []).append(it)

    added: list[dict] = []
    removed: list[dict] = []
    changed: list[dict] = []
    unchanged = 0

    all_keys = set(prev_map.keys()) | set(curr_map.keys())
    for k in all_keys:
        p_list = prev_map.get(k, [])
        c_list = curr_map.get(k, [])
        shared = min(len(p_list), len(c_list))
        for i in range(shared):
            p, c = p_list[i], c_list[i]
            if abs(p.get("cx", 0) - c.get("cx", 0)) <= 4 and abs(p.get("cy", 0) - c.get("cy", 0)) <= 4 and p.get("box") == c.get("box"):
                unchanged += 1
            else:
                changed.append({"before": p, "after": c})
        if len(c_list) > shared:
            added.extend(c_list[shared:])
        if len(p_list) > shared:
            removed.extend(p_list[shared:])

    added.sort(key=lambda it: it.get("ref", 0))
    removed.sort(key=lambda it: it.get("ref", 0))
    changed.sort(key=lambda pair: pair["after"].get("ref", 0))
    return {
        "has_changes": bool(added or removed or changed),
        "total": len(curr_items or []),
        "unchanged_count": unchanged,
        "added": added,
        "removed": removed,
        "changed": changed,
    }


def match_window_rect(app_name: str, frame_name: str, frame_w: int, frame_h: int, wins: list[dict]) -> dict | None:
    if not wins:
        return None
    fn = (frame_name or "").lower()
    an = (app_name or "").lower()

    best = None
    best_score = -1
    for w in wins:
        score = 0
        wt = (w.get("title") or "").lower()
        wa = (w.get("app_id") or "").lower()
        rx, ry, rw, rh = w["rect"]
        if fn and wt and (fn == wt or fn in wt or wt in fn):
            score += 50
        if an and wa and (an in wa or wa in an):
            score += 20
        if an in ("chromium", "chrome", "brave") and ("chrom" in wa or "brave" in wa):
            score += 20
        if frame_w > 0 and frame_h > 0:
            dw = abs(rw - frame_w)
            dh = abs(rh - frame_h)
            if dw <= 40 and dh <= 80:
                score += 15
        if w.get("focused"):
            score += 2
        if score > best_score:
            best_score = score
            best = w
    return best


def _verify_atspi_bus_reachable() -> None:
    """Pre-check AT-SPI2/D-Bus AF_UNIX socket before calling libatspi, which aborts (SIGABRT) via g_error if unreachable."""
    import socket

    addr = (os.environ.get("AT_SPI_BUS_ADDRESS") or "").strip()
    if not addr:
        addr = (os.environ.get("DBUS_SESSION_BUS_ADDRESS") or "").strip()
    if not addr:
        raise RuntimeError("AT-SPI2 bus unavailable (neither AT_SPI_BUS_ADDRESS nor DBUS_SESSION_BUS_ADDRESS is set)")

    # Parse D-Bus address entries (`unix:path=/run/...` or `unix:abstract=...`)
    checked_any = False
    for entry in addr.split(";"):
        entry = entry.strip()
        if not entry.startswith("unix:"):
            continue
        params = {}
        for part in entry[5:].split(","):
            if "=" in part:
                k, v = part.split("=", 1)
                params[k.strip()] = v.strip()
        target = None
        if "path" in params:
            p = params["path"]
            checked_any = True
            if not os.path.exists(p):
                continue
            target = p
        elif "abstract" in params:
            checked_any = True
            target = "\0" + params["abstract"]
        if target is not None:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(0.15)
            try:
                s.connect(target)
                return
            except OSError:
                continue
            finally:
                try:
                    s.close()
                except Exception:
                    pass
    if checked_any:
        raise RuntimeError(f"AT-SPI2 bus socket unreachable ({addr})")


def _load_atspi():
    try:
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
        return Atspi
    except Exception as exc:
        raise RuntimeError(f"AT-SPI2 Python bindings unavailable: {exc}")


_WAKER = None


def _waker():
    global _WAKER
    if _WAKER is None:
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        import oma_use_bg_ax
        _WAKER = oma_use_bg_ax.Waker()
    return _WAKER


def _page_ready(Atspi, pids: set[int]) -> bool:
    """Whether these browsers have built the tree of a page. A page without anything in it never says so."""
    left = set(pids)
    desktop = Atspi.get_desktop(0)

    def has_page(node, depth: int = 0) -> bool:
        if (node.get_role_name() or "") in ("document web", "document frame"):
            return node.get_child_count() > 0 and not node.get_state_set().contains(Atspi.StateType.BUSY)
        return depth < 14 and any(ch and has_page(ch, depth + 1)
                                  for ch in (node.get_child_at_index(i) for i in range(min(node.get_child_count(), 40))))
    for i in range(desktop.get_child_count()):
        try:
            app = desktop.get_child_at_index(i)
            if app and app.get_process_id() in left and has_page(app):
                left.discard(app.get_process_id())
        except Exception:
            continue
    return not left


def _with_pages(collect, swaysock: str | None, windows: list[dict] | None):
    """collect(windows), with the browsers of a hidden display awake (see oma_use_bg_ax)."""
    wins = resolve_compositor_windows(swaysock=swaysock, windows=windows)
    if not swaysock:
        return collect(wins)  # the desktop's own browser is not ours to switch
    pids = sorted({int(w["pid"]) for w in wins if w.get("pid")})
    fresh = _waker().wake(pids)
    if _waker().unreadable(pids):
        print("oma-use bg: a browser here cannot switch its accessibility tree on; start it with --force-renderer-accessibility "
              "to read its pages", file=sys.stderr)
    if not fresh:
        return collect(wins)
    Atspi = _load_atspi()
    end, asked = time.monotonic() + 1.5, False
    while not _page_ready(Atspi, set(fresh)):
        if time.monotonic() > end:
            if asked or not _waker().pages_to_come(fresh):
                if asked:
                    print("oma-use bg: the page is there but not readable yet, this machine is short of memory or busy; try again", file=sys.stderr)
                break  # else an empty page
            end, asked = time.monotonic() + 8.0, True  # a machine short of memory needs longer
        time.sleep(0.03)
    began = time.monotonic()
    got = collect(wins)
    for _ in range(8):  # a page can come in pieces: until two looks agree, or one took long enough by itself
        if got and time.monotonic() - began > 0.2:
            break
        time.sleep(0.05)
        more = collect(wins)
        if len(more) == len(got):
            return more
        got = more
    return got


def collect_tree(
    window_query: str = "",
    include_all: bool = False,
    swaysock: str | None = None,
    limit: int = 120,
    windows: list[dict] | None = None,
) -> list[dict]:
    _verify_atspi_bus_reachable()
    return _with_pages(lambda wins: _collect_tree(window_query, include_all, limit, wins), swaysock, windows)


def _collect_tree(window_query: str, include_all: bool, limit: int, wins: list[dict]) -> list[dict]:
    Atspi = _load_atspi()
    wq = window_query.lower().strip()
    desktop = Atspi.get_desktop(0)
    n_apps = desktop.get_child_count()
    if n_apps < 0:
        raise RuntimeError("AT-SPI2 desktop unreachable (is AT_SPI_BUS_ADDRESS running?)")

    items = []
    seen_keys = set()

    def walk(node, app_name: str, win_rect: list[int], win_title: str, win_id, depth: int = 0, inset: tuple[int, int] = (0, 0)):
        if depth > 22 or len(items) >= limit:
            return
        try:
            role = (node.get_role_name() or "").strip().lower()
            name = " ".join((node.get_name() or "").split())
            states = node.get_state_set()
            showing = states.contains(Atspi.StateType.SHOWING)
            visible = states.contains(Atspi.StateType.VISIBLE)
            editable = states.contains(Atspi.StateType.EDITABLE)
            focusable = states.contains(Atspi.StateType.FOCUSABLE)

            if role in ("frame", "window", "dialog") and depth <= 2:
                fw = fh = 0
                try:
                    comp = node.get_component_iface()
                    if comp:
                        ext = comp.get_extents(Atspi.CoordType.SCREEN)
                        fw, fh = ext.width, ext.height
                except Exception:
                    pass
                matched = match_window_rect(app_name, name, fw, fh, wins)
                if matched:
                    win_rect = matched["rect"]
                    win_title = matched["title"]
                    win_id = matched["id"]
                    if fw > 0 and fh > 0:  # a border makes the window larger than what the app draws, a shadow smaller
                        inset = ((win_rect[2] - fw) // 2, (win_rect[3] - fh) // 2)
                        inset = inset if max(map(abs, inset)) <= 60 else (0, 0)
                if wq:
                    hay = f"{app_name} {name} {win_title} {win_id or ''}".lower()
                    if wq not in hay:
                        return

            want = include_all or (role in INTERACTIVE_ROLES) or editable or (focusable and bool(name) and role not in CONTAINER_ROLES)
            if not include_all and (role in CONTAINER_ROLES or (role == "text" and not editable)):
                want = False

            if want and (name or editable) and (include_all or showing or visible):
                comp = node.get_component_iface()
                if comp:
                    ext = comp.get_extents(Atspi.CoordType.SCREEN)
                    ex, ey, ew, eh = int(ext.x), int(ext.y), int(ext.width), int(ext.height)
                    if ex == 0 and ey == 0 and win_rect[2] > 0:  # GTK 4 knows no screen positions on Wayland and says 0,0 for all
                        inside = comp.get_extents(Atspi.CoordType.WINDOW)
                        if inside.x or inside.y:
                            ex, ey = win_rect[0] + inset[0] + int(inside.x), win_rect[1] + inset[1] + int(inside.y)
                    if ew >= 4 and eh >= 4:
                        wx, wy, ww, wh = win_rect
                        gx, gy = ex, ey
                        if ww > 0 and wh > 0:
                            if not include_all:
                                in_local = (ex + ew > 2 and ey + eh > 2 and ex < ww - 2 and ey < wh - 2)
                                in_global = (ex + ew > wx + 2 and ey + eh > wy + 2 and ex < wx + ww - 2 and ey < wy + wh - 2)
                                if not (in_local or in_global):
                                    ew = 0
                            if ew > 0 and (wx > 0 or wy > 0):
                                if ex < wx - 4 or ey < wy - 4 or (ex < ww and ey < wh and not (ex >= wx and ey >= wy)):
                                    gx = ex + wx
                                    gy = ey + wy
                                if not include_all:
                                    if gx + ew <= wx + 2 or gy + eh <= wy + 2 or gx >= wx + ww - 2 or gy >= wy + wh - 2:
                                        ew = 0

                        if ew >= 4:
                            cx = gx + ew // 2
                            cy = gy + eh // 2
                            short_role = ROLE_SHORT.get(role, role)
                            dedup = (short_role, name[:60], cx // 6, cy // 6)
                            if dedup not in seen_keys:
                                seen_keys.add(dedup)
                                items.append({
                                    "role": short_role,
                                    "raw_role": role,
                                    "name": name[:120],
                                    "cx": cx,
                                    "cy": cy,
                                    "box": [gx, gy, ew, eh],
                                    "app": app_name,
                                    "window_id": win_id,
                                    "editable": bool(editable),
                                    "focused": bool(states.contains(Atspi.StateType.FOCUSED)),
                                })

            n_ch = node.get_child_count()
            for i in range(min(n_ch, 200)):
                ch = node.get_child_at_index(i)
                if ch:
                    walk(ch, app_name, win_rect, win_title, win_id, depth + 1, inset)
        except Exception:
            pass

    for i in range(n_apps):
        try:
            app = desktop.get_child_at_index(i)
            if not app:
                continue
            aname = (app.get_name() or "app").strip()
            default_win = match_window_rect(aname, "", 0, 0, wins)
            default_rect = default_win["rect"] if default_win else [0, 0, 0, 0]
            default_title = default_win["title"] if default_win else ""
            default_id = default_win["id"] if default_win else None
            walk(app, aname, default_rect, default_title, default_id, 0)
        except Exception:
            continue

    items.sort(key=lambda it: (it["cy"] // 16, it["cx"]))
    for idx, it in enumerate(items, 1):
        it["ref"] = idx
    return items


def read_text_iface(Atspi, node, max_chars: int = 2000) -> str:
    """Text of a node's AT-SPI2 Text interface, or "".

    get_text_iface() hands back the Accessible itself, whose own deprecated
    get_text() takes no range and shadows Atspi.Text.get_text(start, end), so the
    Text interface functions are called unbound on the node. A GTK3 TextView has
    no accessible name, so without this its text was never read.
    """
    try:
        if not node.get_text_iface():
            return ""
        n_chars = Atspi.Text.get_character_count(node)
        if not 0 < n_chars <= max_chars:
            return ""
        return Atspi.Text.get_text(node, 0, n_chars) or ""
    except Exception:
        return ""


def collect_text(
    window_query: str = "",
    swaysock: str | None = None,
    limit: int = 200,
    windows: list[dict] | None = None,
) -> list[dict]:
    """Read visible text directly from AT-SPI2 without taking screenshots."""
    _verify_atspi_bus_reachable()
    return _with_pages(lambda wins: _collect_text(window_query, limit, wins), swaysock, windows)


def _collect_text(window_query: str, limit: int, wins: list[dict]) -> list[dict]:
    Atspi = _load_atspi()
    wq = window_query.lower().strip()
    desktop = Atspi.get_desktop(0)
    n_apps = desktop.get_child_count()
    if n_apps < 0:
        raise RuntimeError("AT-SPI2 desktop unreachable (is AT_SPI_BUS_ADDRESS running?)")

    chunks = []
    seen = set()

    def walk(node, app_name: str, win_rect: list[int], win_title: str, depth: int = 0):
        if depth > 22 or len(chunks) >= limit:
            return
        try:
            role = (node.get_role_name() or "").strip().lower()
            name = " ".join((node.get_name() or "").split())
            states = node.get_state_set()
            showing = states.contains(Atspi.StateType.SHOWING)
            visible = states.contains(Atspi.StateType.VISIBLE)

            if role in ("frame", "window", "dialog") and depth <= 2:
                matched = match_window_rect(app_name, name, 0, 0, wins)
                if matched:
                    win_rect = matched["rect"]
                    win_title = matched["title"]
                if wq:
                    hay = f"{app_name} {name} {win_title}".lower()
                    if wq not in hay:
                        return

            if (showing or visible) and role in TEXT_ROLES:
                txt = ""
                raw = read_text_iface(Atspi, node)
                if raw:
                    # Strip object replacement characters Chromium emits for inline children
                    txt = " ".join(raw.replace("\ufffc", " ").split())
                if not txt:
                    txt = name

                if txt and len(txt) >= 1:
                    # Viewport check when bounds are known
                    in_view = True
                    wx, wy, ww, wh = win_rect
                    if ww > 0 and wh > 0:
                        try:
                            comp = node.get_component_iface()
                            if comp:
                                ext = comp.get_extents(Atspi.CoordType.SCREEN)
                                ex, ey, ew, eh = int(ext.x), int(ext.y), int(ext.width), int(ext.height)
                                if ew > 0 and eh > 0:
                                    in_local = (ex + ew > 0 and ey + eh > 0 and ex < ww and ey < wh)
                                    in_global = (ex + ew > wx and ey + eh > wy and ex < wx + ww and ey < wy + wh)
                                    in_view = in_local or in_global
                        except Exception:
                            pass
                    if in_view:
                        key = (win_title or app_name, txt)
                        if key not in seen:
                            seen.add(key)
                            chunks.append({
                                "app": app_name,
                                "window": win_title or app_name,
                                "role": ROLE_SHORT.get(role, role),
                                "text": txt,
                            })

            for i in range(min(node.get_child_count(), 200)):
                ch = node.get_child_at_index(i)
                if ch:
                    walk(ch, app_name, win_rect, win_title, depth + 1)
        except Exception:
            pass

    for i in range(n_apps):
        try:
            app = desktop.get_child_at_index(i)
            if not app:
                continue
            aname = (app.get_name() or "app").strip()
            dw = match_window_rect(aname, "", 0, 0, wins)
            walk(app, aname, dw["rect"] if dw else [0, 0, 0, 0], dw["title"] if dw else aname, 0)
        except Exception:
            continue

    return chunks


def ocr_image(img_path: str) -> str:
    if not shutil.which("tesseract"):
        return ""
    try:
        out = subprocess.check_output(
            ["tesseract", img_path, "stdout", "--psm", "6"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return "\n".join(line.strip() for line in out.splitlines() if line.strip())
    except Exception:
        return ""


def format_table(items: list[dict]) -> str:
    lines = []
    for it in items:
        label = it["name"] if it["name"] else "(unlabelled)"
        if len(label) > 44:
            label = label[:43] + "…"
        x, y, w, h = it["box"]
        lines.append(
            f"[{it['ref']:2d}] {it['role']:<10s} {label:<46s} ({it['cx']:4d},{it['cy']:4d})  [{x},{y},{w},{h}]  {it['app']}"
        )
    return "\n".join(lines)


def do_atspi_action(
    window_query: str,
    name: str,
    *,
    action_kind: str = "click",
    text: str = "",
    role: str = "",
    swaysock: str | None = None,
    windows: list[dict] | None = None,
) -> dict:
    """Zero-seat AT-SPI2 action (Action.DoAction or EditableText.set_text_contents) without moving the mouse or stealing focus."""
    q_name = " ".join(str(name or "").split()).casefold()
    q_role = str(role or "").strip().casefold()
    kind = str(action_kind or "click").strip().lower()
    if not q_name:
        return {"ok": False, "error": "control name is required"}
    try:
        _verify_atspi_bus_reachable()
        Atspi = _load_atspi()
    except Exception as exc:
        return {"ok": False, "error": f"atspi_unavailable: {exc}"}

    wins = resolve_compositor_windows(swaysock=swaysock, windows=windows)
    desktop = Atspi.get_desktop(0)
    if desktop is None:
        return {"ok": False, "error": "atspi desktop unavailable"}
    wq = str(window_query or "").strip().casefold()

    def _walk(node, depth: int = 0):
        if node is None or depth > 14:
            return None
        try:
            n_name = " ".join(str(node.get_name() or "").split())
            n_role = str(node.get_role_name() or "").casefold()
        except Exception:
            return None
        if n_name and (n_name.casefold() == q_name or q_name in n_name.casefold()):
            if not q_role or q_role in n_role:
                return node, n_name, n_role
        try:
            cnt = min(node.get_child_count(), 120)
        except Exception:
            cnt = 0
        for idx in range(cnt):
            try:
                ch = node.get_child_at_index(idx)
            except Exception:
                continue
            found = _walk(ch, depth + 1)
            if found is not None:
                return found
        return None

    matched = None
    matched_win = None
    for i in range(desktop.get_child_count()):
        try:
            app = desktop.get_child_at_index(i)
            app_name = str(app.get_name() or "")
        except Exception:
            continue
        for j in range(app.get_child_count()):
            try:
                frame = app.get_child_at_index(j)
                frame_name = str(frame.get_name() or "")
            except Exception:
                continue
            if wq and wq not in app_name.casefold() and wq not in frame_name.casefold():
                continue
            hit = _walk(frame, 0)
            if hit is not None:
                matched = hit
                matched_win = match_window_rect(app_name, frame_name, 0, 0, wins)
                break
        if matched is not None:
            break

    if matched is None:
        return {"ok": False, "error": f"control {name!r} not found via AT-SPI2"}

    node, n_name, n_role = matched
    box = [0, 0, 0, 0]
    try:
        comp = node.get_component_iface()
        if comp is not None:
            ext = comp.get_extents(Atspi.CoordType.SCREEN)
            box = [int(ext.x), int(ext.y), int(ext.width), int(ext.height)]
    except Exception:
        pass
    if box[2] <= 0 and isinstance(matched_win, dict):
        box = [int(matched_win.get("x", 0)), int(matched_win.get("y", 0)), int(matched_win.get("w", 0)), int(matched_win.get("h", 0))]
    cx = box[0] + box[2] // 2
    cy = box[1] + box[3] // 2

    if kind == "type":
        try:
            ed = node.get_editable_text_iface()
            if ed is None:
                return {"ok": False, "error": f"control {n_name!r} does not expose AT-SPI2 EditableText"}
            ok = bool(ed.set_text_contents(str(text)))
            return {"ok": ok, "lane": "atspi", "action": "type", "name": n_name, "role": n_role, "box": box, "cx": cx, "cy": cy}
        except Exception as exc:
            return {"ok": False, "error": f"atspi_type_failed: {exc}"}

    try:
        act = node.get_action_iface()
        if act is None or act.get_n_actions() <= 0:
            return {"ok": False, "error": f"control {n_name!r} does not expose AT-SPI2 Action"}
        chosen_idx = 0
        for idx in range(act.get_n_actions()):
            aname = str(act.get_action_name(idx) or "").casefold()
            if aname in ("click", "press", "activate", "toggle"):
                chosen_idx = idx
                break
        ok = bool(act.do_action(chosen_idx))
        return {"ok": ok, "lane": "atspi", "action": "click", "name": n_name, "role": n_role, "box": box, "cx": cx, "cy": cy}
    except Exception as exc:
        return {"ok": False, "error": f"atspi_click_failed: {exc}"}


def find_target(items: list[dict], ref: int | None, name: str | None, role: str | None) -> dict | None:
    if ref is not None:
        for it in items:
            if it["ref"] == ref:
                return it
        return None

    q = (name or "").strip().lower()
    rq = (role or "").strip().lower()
    if not q and not rq:
        return None

    def role_ok(it: dict) -> bool:
        if not rq:
            return True
        return rq in it["role"].lower() or rq in it.get("raw_role", "").lower()

    for matcher in (
        lambda it: it["name"].lower() == q,
        lambda it: it["name"].lower().startswith(q),
        lambda it: q in it["name"].lower(),
    ):
        hits = [it for it in items if role_ok(it) and matcher(it)]
        if hits:
            return hits[0]
    return None


def annotate_with_pil(in_png: str, out_png: str, grid_step: int, som_items: list[dict] | None):
    from PIL import Image, ImageDraw, ImageFont

    img = Image.open(in_png).convert("RGBA")
    W, H = img.size
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)

    font_path = None
    for cand in (
        "/usr/share/fonts/TTF/JetBrainsMonoNerdFont-Bold.ttf",
        "/usr/share/fonts/Adwaita/AdwaitaMono-Bold.ttf",
        "/usr/share/fonts/liberation/LiberationMono-Bold.ttf",
        "/usr/share/fonts/noto/NotoSans-Bold.ttf",
    ):
        if os.path.isfile(cand):
            font_path = cand
            break

    def load_font(sz: int):
        return ImageFont.truetype(font_path, sz) if font_path else ImageFont.load_default()

    if grid_step and grid_step > 0:
        f_grid = load_font(14)
        for x in range(grid_step, W, grid_step):
            d.line([(x, 0), (x, H)], fill=(52, 211, 153, 85), width=1)
            lbl = str(x)
            bb = d.textbbox((0, 0), lbl, font=f_grid)
            tw, th = bb[2] - bb[0], bb[3] - bb[1]
            d.rounded_rectangle([x - tw // 2 - 4, 4, x + tw // 2 + 4, 4 + th + 6], radius=4, fill=(9, 14, 23, 210))
            d.text((x - tw // 2, 6), lbl, font=f_grid, fill=(94, 234, 212, 245))
        for y in range(grid_step, H, grid_step):
            d.line([(0, y), (W, y)], fill=(52, 211, 153, 85), width=1)
            lbl = str(y)
            bb = d.textbbox((0, 0), lbl, font=f_grid)
            tw, th = bb[2] - bb[0], bb[3] - bb[1]
            d.rounded_rectangle([4, y - th // 2 - 3, 4 + tw + 8, y + th // 2 + 3], radius=4, fill=(9, 14, 23, 210))
            d.text((8, y - th // 2 - 2), lbl, font=f_grid, fill=(94, 234, 212, 245))

    if som_items:
        f_tag = load_font(13)
        for it in som_items:
            x, y, w, h = it["box"]
            if x + w < 0 or y + h < 0 or x > W or y > H:
                continue
            x0, y0 = max(0, x), max(0, y)
            x1, y1 = min(W - 1, x + w), min(H - 1, y + h)
            if x1 - x0 < 3 or y1 - y0 < 3:
                continue
            d.rectangle([x0, y0, x1, y1], outline=(52, 211, 153, 225), width=2)
            tag = str(it["ref"])
            bb = d.textbbox((0, 0), tag, font=f_tag)
            tw, th = bb[2] - bb[0], bb[3] - bb[1]
            tx0 = max(0, min(W - tw - 10, x0))
            ty0 = max(0, y0 - th - 6) if y0 >= th + 6 else y0
            d.rounded_rectangle([tx0, ty0, tx0 + tw + 8, ty0 + th + 5], radius=4, fill=(11, 17, 29, 238), outline=(52, 211, 153, 245), width=1)
            d.text((tx0 + 4, ty0 + 2), tag, font=f_tag, fill=(248, 250, 252, 255))

    img.alpha_composite(overlay)
    img.convert("RGB").save(out_png)


def annotate_with_magick(in_png: str, out_png: str, grid_step: int, som_items: list[dict] | None):
    """Zero-Python-dependency fallback using stock Omarchy ImageMagick (`magick`)."""
    magick = shutil.which("magick")
    if not magick:
        raise RuntimeError("Neither python-pillow (PIL) nor ImageMagick (magick) is installed")

    dims = subprocess.check_output([magick, "identify", "-format", "%w %h", in_png], text=True).strip().split()
    W, H = int(dims[0]), int(dims[1])
    cmd = [magick, in_png]

    if grid_step and grid_step > 0:
        draw_lines = []
        for x in range(grid_step, W, grid_step):
            draw_lines.append(f"line {x},0 {x},{H}")
        for y in range(grid_step, H, grid_step):
            draw_lines.append(f"line 0,{y} {W},{y}")
        if draw_lines:
            cmd += ["-stroke", "rgba(52,211,153,0.35)", "-strokewidth", "1", "-fill", "none", "-draw", " ".join(draw_lines)]
        cmd += ["-pointsize", "14", "-stroke", "none"]
        for x in range(grid_step, W, grid_step):
            cmd += ["-fill", "rgba(9,14,23,0.85)", "-draw", f"roundrectangle {x-20},4 {x+20},24 4,4"]
            cmd += ["-fill", "#5eead4", "-draw", f"text {x-14},19 '{x}'"]
        for y in range(grid_step, H, grid_step):
            cmd += ["-fill", "rgba(9,14,23,0.85)", "-draw", f"roundrectangle 4,{y-10} 46,{y+10} 4,4"]
            cmd += ["-fill", "#5eead4", "-draw", f"text 8,{y+5} '{y}'"]

    if som_items:
        boxes = []
        tags = []
        for it in som_items:
            x, y, w, h = it["box"]
            if x + w < 0 or y + h < 0 or x > W or y > H:
                continue
            x0, y0 = max(0, x), max(0, y)
            x1, y1 = min(W - 1, x + w), min(H - 1, y + h)
            if x1 - x0 < 3 or y1 - y0 < 3:
                continue
            boxes.append(f"rectangle {x0},{y0} {x1},{y1}")
            tag = str(it["ref"])
            tw = 8 * len(tag) + 10
            tx0 = max(0, min(W - tw - 2, x0))
            ty0 = max(0, y0 - 20) if y0 >= 20 else y0
            tags.append((tx0, ty0, tw, tag))
        if boxes:
            cmd += ["-stroke", "#34d399", "-strokewidth", "2", "-fill", "none", "-draw", " ".join(boxes)]
        cmd += ["-pointsize", "13"]
        for tx0, ty0, tw, tag in tags:
            cmd += [
                "-stroke", "#34d399", "-strokewidth", "1", "-fill", "rgba(11,17,29,0.92)",
                "-draw", f"roundrectangle {tx0},{ty0} {tx0+tw},{ty0+18} 4,4",
                "-stroke", "none", "-fill", "#f8fafc",
                "-draw", f"text {tx0+5},{ty0+14} '{tag}'",
            ]

    cmd.append(out_png)
    subprocess.run(cmd, check=True)


def annotate_image(in_png: str, out_png: str, grid_step: int = 0, som_items: list[dict] | None = None, backend: str = "auto"):
    if backend == "magick":
        annotate_with_magick(in_png, out_png, grid_step, som_items)
        return
    if backend == "pil":
        annotate_with_pil(in_png, out_png, grid_step, som_items)
        return
    try:
        annotate_with_pil(in_png, out_png, grid_step, som_items)
    except ImportError:
        annotate_with_magick(in_png, out_png, grid_step, som_items)


def main():
    ap = argparse.ArgumentParser(prog="oma-use-a11y")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_tree = sub.add_parser("tree")
    p_tree.add_argument("--window", default="")
    p_tree.add_argument("--all", action="store_true")
    p_tree.add_argument("--json", action="store_true")
    p_tree.add_argument("--swaysock", default=os.environ.get("SWAYSOCK", ""))
    p_tree.add_argument("--save-refs", default="")
    p_tree.add_argument("--limit", type=int, default=120)

    p_read = sub.add_parser("read")
    p_read.add_argument("--window", default="")
    p_read.add_argument("--json", action="store_true")
    p_read.add_argument("--swaysock", default=os.environ.get("SWAYSOCK", ""))
    p_read.add_argument("--limit", type=int, default=200)
    p_read.add_argument("--ocr-image", default="")

    p_wait = sub.add_parser("wait")
    p_wait.add_argument("--name", default="")
    p_wait.add_argument("--role", default="")
    p_wait.add_argument("--window", default="")
    p_wait.add_argument("--timeout", type=float, default=10.0)
    p_wait.add_argument("--interval", type=float, default=0.15)
    p_wait.add_argument("--swaysock", default=os.environ.get("SWAYSOCK", ""))
    p_wait.add_argument("--save-refs", default="")

    p_res = sub.add_parser("resolve")
    p_res.add_argument("--refs-file", default="")
    p_res.add_argument("--ref", type=int, default=None)
    p_res.add_argument("--name", default="")
    p_res.add_argument("--role", default="")
    p_res.add_argument("--window", default="")
    p_res.add_argument("--swaysock", default=os.environ.get("SWAYSOCK", ""))
    p_res.add_argument("--fresh", action="store_true")

    p_ann = sub.add_parser("annotate")
    p_ann.add_argument("--in", dest="in_png", required=True)
    p_ann.add_argument("--out", dest="out_png", required=True)
    p_ann.add_argument("--grid", type=int, default=0)
    p_ann.add_argument("--refs-file", default="")
    p_ann.add_argument("--backend", choices=["auto", "pil", "magick"], default="auto")

    p_srv = sub.add_parser("serve")
    p_srv.add_argument("--swaysock", default=os.environ.get("SWAYSOCK", ""))

    args = ap.parse_args()

    if args.cmd == "serve":
        # Persistent resident AT-SPI2 worker bound to one session's AT_SPI_BUS_ADDRESS.
        # Eliminates ~95ms Python + PyGObject startup overhead on every ax.tree / ax.text turn.
        _load_atspi()
        asked = open(sys.stdin.fileno(), "rb", buffering=0, closefd=False)  # unbuffered, or select() would miss a line already read
        while True:
            if _WAKER is not None and _WAKER.awake:  # nobody asked for a while: let the browsers rest
                if not select.select([asked], [], [], max(0.0, _WAKER.used + 30.0 - time.monotonic()))[0]:
                    _WAKER.rest()
                    continue
            line = asked.readline()
            if not line:
                break
            line = line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                req = json.loads(line)
                op = str(req.get("op") or "")
                wins = req.get("windows") if isinstance(req.get("windows"), list) else None
                if op == "ping":
                    resp = {"ok": True, "pong": True}
                elif op == "tree":
                    items = collect_tree(
                        window_query=str(req.get("window") or ""),
                        include_all=bool(req.get("all", False)),
                        swaysock=args.swaysock or None,
                        limit=int(req.get("limit") or 120),
                        windows=wins,
                    )
                    resp = {"ok": True, "items": items}
                elif op == "read":
                    items = collect_text(
                        window_query=str(req.get("window") or ""),
                        swaysock=args.swaysock or None,
                        limit=int(req.get("limit") or 200),
                        windows=wins,
                    )
                    resp = {"ok": True, "items": items}
                else:
                    resp = {"ok": False, "error": f"unknown_op:{op}"}
            except Exception as exc:
                resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
        return

    if args.cmd == "tree":
        items = collect_tree(args.window, args.all, args.swaysock, args.limit)
        if args.save_refs:
            os.makedirs(os.path.dirname(args.save_refs), exist_ok=True)
            with open(args.save_refs, "w") as f:
                json.dump(items, f, indent=2)
        if args.json:
            print(json.dumps(items, indent=2))
        else:
            print(format_table(items) if items else "(no accessible UI elements found — ensure app supports AT-SPI2)")
        return

    if args.cmd == "read":
        chunks = collect_text(args.window, args.swaysock, args.limit)
        source = "at-spi2"
        if not chunks and args.ocr_image and os.path.isfile(args.ocr_image):
            ocr_txt = ocr_image(args.ocr_image)
            if ocr_txt:
                source = "tesseract"
                chunks = [{"app": "ocr", "window": args.window or "screen", "role": "ocr", "text": line} for line in ocr_txt.splitlines()]
        if args.json:
            print(json.dumps({"source": source, "items": chunks}, indent=2))
        else:
            if not chunks:
                print("(no readable text found)")
            else:
                cur_win = None
                for c in chunks:
                    if c["window"] != cur_win:
                        cur_win = c["window"]
                        print(f"=== {cur_win} ===")
                    print(c["text"])
        return

    if args.cmd == "wait":
        if not args.name and not args.role:
            raise SystemExit("oma-use bg wait: specify --name QUERY or --role ROLE")
        deadline = time.monotonic() + max(0.2, args.timeout)
        while True:
            try:
                items = collect_tree(args.window, False, args.swaysock, 160)
                hit = find_target(items, None, args.name, args.role)
                if hit:
                    if args.save_refs:
                        os.makedirs(os.path.dirname(args.save_refs), exist_ok=True)
                        with open(args.save_refs, "w") as f:
                            json.dump(items, f, indent=2)
                    print(json.dumps(hit))
                    return
            except Exception:
                pass
            if time.monotonic() >= deadline:
                raise SystemExit(f"oma-use bg wait: timed out after {args.timeout:g}s waiting for name={args.name!r}")
            time.sleep(args.interval)

    if args.cmd == "resolve":
        items = None
        if not args.fresh and args.ref is not None and args.refs_file and os.path.isfile(args.refs_file):
            with open(args.refs_file) as f:
                items = json.load(f)
        if items is None:
            items = collect_tree(args.window, False, args.swaysock, 160)
            if args.refs_file:
                os.makedirs(os.path.dirname(args.refs_file), exist_ok=True)
                with open(args.refs_file, "w") as f:
                    json.dump(items, f, indent=2)
        target = find_target(items, args.ref, args.name, args.role)
        if not target:
            if args.ref is not None:
                raise SystemExit(f"oma-use bg: ref [{args.ref}] not found (run 'oma-use bg tree' to refresh)")
            raise SystemExit(f"oma-use bg: no UI element matched name={args.name!r}" + (f" role={args.role!r}" if args.role else ""))
        print(json.dumps(target))
        return

    if args.cmd == "annotate":
        som_items = None
        if args.refs_file and os.path.isfile(args.refs_file):
            with open(args.refs_file) as f:
                som_items = json.load(f)
        annotate_image(args.in_png, args.out_png, grid_step=args.grid, som_items=som_items, backend=args.backend)


if __name__ == "__main__":
    main()
