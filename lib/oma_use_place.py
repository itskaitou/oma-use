#!/usr/bin/env python3
"""Which workspace an agent works on, and having its windows open there (see oma-use-place.lua, which does it in Hyprland).

  oma_use_place.py where                              the caller's own workspace, or exit 1
  oma_use_place.py browser URL                        the command that opens URL in a new window of the default browser
  oma_use_place.py expect ID WORKSPACE SECONDS -- CMD  before CMD is started: if a running process will open its window
                                                      (a browser takes the page over), that window goes to WORKSPACE.
                                                      Prints that process's ids.
  oma_use_place.py forget ID
  oma_use_place.py ours PID -- CMD                    exit 0 when PID runs CMD's program
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
VERSION = 2  # of oma-use-place.lua: an older one still running in Hyprland is replaced
WORKSPACE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_-]{0,40}")
# Environment an agent's commands run with.
AGENT_MARKERS = ("OMA_USE_AGENT", "OMA_USE_WORKSPACE_CMD", "CLAUDECODE", "CODEX_SANDBOX", "CODEX_THREAD_ID", "GEMINI_CLI", "CURSOR_AGENT", "OPENCODE", "AI_AGENT")
# Desktop entry -> command. The entry's own Exec may be a wrapper that puts a link in a window the user has open.
BROWSERS = {
    "brave-browser": "brave", "brave-origin": "brave-origin", "chromium": "chromium", "google-chrome": "google-chrome-stable",
    "microsoft-edge": "microsoft-edge-stable", "vivaldi-stable": "vivaldi-stable", "vivaldi": "vivaldi", "helium": "helium",
    "firefox": "firefox", "librewolf": "librewolf", "zen": "zen-browser", "zen-browser": "zen-browser",
}
# Command -> profile folder under ~/.config, where a Chromium names its running process in SingletonLock.
PROFILES = {
    "brave": "BraveSoftware/Brave-Browser", "brave-browser": "BraveSoftware/Brave-Browser", "brave-origin": "BraveSoftware/Brave-Origin",
    "chromium": "chromium", "google-chrome": "google-chrome", "google-chrome-stable": "google-chrome",
    "microsoft-edge": "microsoft-edge", "microsoft-edge-stable": "microsoft-edge", "vivaldi": "vivaldi", "vivaldi-stable": "vivaldi", "helium": "helium",
}
WRAPPERS = {"env", "setsid", "nohup", "exec", "uwsm-app", "uwsm", "app", "--", "-f"}


def hyprctl(*args: str, timeout: float = 3) -> str:
    try:
        return subprocess.run(["hyprctl", *args], capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def clients() -> list[dict]:
    try:
        found = json.loads(hyprctl("clients", "-j"))
    except ValueError:
        return []
    return found if isinstance(found, list) else []


def parent(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return int(f.read().rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def rule_name(workspace: dict | None) -> str:
    """The name a window rule takes for a workspace of `hyprctl clients`."""
    workspace = workspace or {}
    number, name = workspace.get("id"), str(workspace.get("name") or "")
    if name.startswith("special"):
        return name
    return str(number) if isinstance(number, int) and number > 0 else f"name:{name}" if name else ""


def where() -> str:
    """The workspace the caller works on: what $OMA_USE_WORKSPACE_CMD prints (for an agent with no window of its own), else
    $OMA_USE_WORKSPACE, else the workspace of the terminal it runs in. "" when none of them says."""
    command = os.environ.get("OMA_USE_WORKSPACE_CMD")
    if command:
        try:
            said = subprocess.run(shlex.split(command), capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, ValueError, subprocess.SubprocessError):
            said = ""
        if WORKSPACE_RE.fullmatch(said):
            return said
    said = os.environ.get("OMA_USE_WORKSPACE", "")
    if WORKSPACE_RE.fullmatch(said):
        return said
    windows = {c.get("pid"): c for c in sorted(clients(), key=lambda c: -(c.get("focusHistoryID") or 0))}
    pid = os.getppid()
    while pid > 1:
        if pid in windows:
            return rule_name(windows[pid].get("workspace"))
        pid = parent(pid)
    return ""


def browser(url: str) -> str:
    entry = ""
    for ask in (["omarchy-cmd-default-browser"], ["xdg-settings", "get", "default-web-browser"]):
        try:
            entry = subprocess.run(ask, capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            entry = ""
        if entry:
            break
    command = BROWSERS.get(entry.removesuffix(".desktop"))
    return shlex.join([command, "--new-window", url] if command else ["xdg-open", url])


def words_of(command: str) -> list[str]:
    """[command] from its program on, without what only starts it."""
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    while words and (os.path.basename(words[0]) in WRAPPERS or re.match(r"[A-Za-z_]\w*=", words[0])):
        words = words[1:]
    return words


def program_of(pid: int) -> set[str]:
    """The names [pid]'s program goes by."""
    names = set()
    try:
        names.add(os.path.basename(os.readlink(f"/proc/{pid}/exe")))
    except OSError:
        pass
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            names.add(os.path.basename(re.split(rb"[\0 ]", f.read(4096), maxsplit=1)[0].decode(errors="replace")))
    except OSError:
        pass
    return names - {""}


def names_of(program: str) -> set[str]:
    return {program, program.removesuffix("client"), program.removesuffix("-stable")}


def takers(command: str, windows: list[dict] | None = None) -> set[int]:
    """The processes already running that may open [command]'s window instead of a new one."""
    words = words_of(command)
    if not words:
        return set()
    program, pids = os.path.basename(words[0]), set()
    profile = next((w.split("=", 1)[1] for w in words if w.startswith("--user-data-dir=")), "")
    if not profile and "--user-data-dir" in words[:-1]:
        profile = words[words.index("--user-data-dir") + 1]
    own_profile = bool(profile)
    if not profile and program in PROFILES:
        profile = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), PROFILES[program])
    if profile:
        try:
            pid = int(os.readlink(os.path.join(os.path.expanduser(profile), "SingletonLock")).rsplit("-", 1)[1])
            os.kill(pid, 0)
            pids.add(pid)
        except (OSError, ValueError, IndexError):
            pass
        if own_profile or program in PROFILES:
            return pids  # the lock says it exactly; another profile's browser takes nothing over
    aliases = names_of(program)
    for window in clients() if windows is None else windows:
        pid = window.get("pid")
        if isinstance(pid, int) and pid > 1 and program_of(pid) & aliases:
            pids.add(pid)
    return pids


def lua(text: str) -> str:
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'


def in_hyprland(call: str) -> bool:
    module = lua(os.path.join(HERE, "oma-use-place.lua"))
    return hyprctl("eval", f"if not (oma_use_place and oma_use_place.version == {VERSION}) then dofile({module}) end {call}").strip() == "ok"


def expect(name: str, workspace: str, pids: set[int], seconds: float, *, app: bool | None = None, once: bool = True) -> bool:
    """The next window of one of [pids] opens on [workspace] without focus; every one for [seconds] when not [once]."""
    if not pids or not WORKSPACE_RE.fullmatch(str(workspace)):
        return False
    options = f"id = {lua(name)}, workspace = {lua(workspace)}, pids = {{ {', '.join(str(int(p)) for p in sorted(pids))} }}, seconds = {int(seconds)}"
    options += f", once = {str(once).lower()}" + ("" if app is None else f", app = {str(app).lower()}")
    return in_hyprland(f"oma_use_place.forget({lua(name)}) oma_use_place.expect({{ {options} }})")


def forget(name: str) -> None:
    hyprctl("eval", f"if oma_use_place then oma_use_place.forget({lua(name)}) end")


def main(argv: list[str]) -> int:
    if argv[:1] == ["where"]:
        found = where()
        if found:
            print(found)
        elif "--agent" in argv and not any(os.environ.get(key) for key in (*AGENT_MARKERS, "SSH_CONNECTION")):
            return 3  # a person's own shell: nothing to keep out of the way of. Over ssh nobody sees which one is in front
        return 0 if found else 1
    if argv[:1] == ["browser"] and len(argv) == 2:
        print(browser(argv[1]))
        return 0
    if argv[:1] == ["forget"] and len(argv) == 2:
        forget(argv[1])
        return 0
    if argv[:1] == ["ours"] and len(argv) > 3 and argv[2] == "--" and argv[1].isdigit():
        words = words_of(" ".join(argv[3:]))
        return 0 if words and program_of(int(argv[1])) & names_of(os.path.basename(words[0])) else 1
    if argv[:1] == ["expect"] and len(argv) > 5 and argv[4] == "--":
        command = " ".join(argv[5:])
        pids = takers(command)
        words = words_of(command)
        app = any(w.startswith("--app=") for w in words) if words and os.path.basename(words[0]) in PROFILES else None
        if pids and not expect(argv[1], argv[2], pids, float(argv[3]), app=app):
            return 1
        print(" ".join(map(str, sorted(pids))))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
