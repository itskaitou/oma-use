#!/usr/bin/env bash
# Zero-sudo user-space installer for oma-use (Omarchy Linux / Hyprland)
# Usage:
#   ./install.sh [--with-deps] [--no-plugin]
#   curl -fsSL https://raw.githubusercontent.com/itskaitou/oma-use/main/install.sh | bash
#   curl -fsSL https://raw.githubusercontent.com/itskaitou/oma-use/main/install.sh | bash -s -- --with-deps

set -euo pipefail

WITH_DEPS=false
WITH_PLUGIN=true
while [[ $# -gt 0 ]]; do
  case "$1" in
    --with-deps) WITH_DEPS=true; shift ;;
    --no-plugin) WITH_PLUGIN=false; shift ;;
    -h|--help)
      echo "Usage: install.sh [--with-deps] [--no-plugin]" >&2
      echo "  --with-deps  Also install missing optional packages (sway, wf-recorder, Pillow, PyGObject, gtk4-layer-shell, AT-SPI2)" >&2
      echo "  --no-plugin  Skip installing the Omarchy top-bar hover-peek plugin" >&2
      exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

REPO_URL="${OMA_USE_REPO_URL:-https://github.com/itskaitou/oma-use.git}"
BIN_DIR="${OMA_USE_BIN_DIR:-$HOME/.local/bin}"
LIB_DIR="${OMA_USE_LIB_DIR:-$HOME/.local/lib/oma-use}"
SKILL_DIR="${OMA_USE_SKILL_DIR:-$HOME/.agents/skills/oma-use}"

SRC_DIR=""
TMP_CLONE=""
cleanup() {
  if [[ -n $TMP_CLONE && -d $TMP_CLONE ]]; then
    rm -rf "$TMP_CLONE"
  fi
}
trap cleanup EXIT

if [[ -n ${BASH_SOURCE[0]:-} && -f "$(dirname -- "${BASH_SOURCE[0]}")/bin/oma-use" ]]; then
  SRC_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
else
  command -v git >/dev/null 2>&1 || { echo "oma-use install: git is required" >&2; exit 1; }
  TMP_CLONE=$(mktemp -d)
  git clone --depth 1 "$REPO_URL" "$TMP_CLONE"
  SRC_DIR="$TMP_CLONE"
fi

mkdir -p "$BIN_DIR" "$LIB_DIR" "$SKILL_DIR"

install -m 0755 "$SRC_DIR/bin/oma-use" "$BIN_DIR/oma-use"
install -m 0755 "$SRC_DIR/bin/oma-use-bg" "$BIN_DIR/oma-use-bg"
install -m 0755 "$SRC_DIR/bin/oma-used" "$BIN_DIR/oma-used"
for f in "$SRC_DIR"/bin/omarchy-hyprland-window-*; do
  install -m 0755 "$f" "$BIN_DIR/$(basename "$f")"
done
install -m 0644 "$SRC_DIR/lib/oma-use-hypr.sh" "$LIB_DIR/oma-use-hypr.sh"
install -m 0755 "$SRC_DIR/lib/oma-use-bg-pointer.py" "$LIB_DIR/oma-use-bg-pointer.py"
install -m 0755 "$SRC_DIR/lib/oma-use-bg-keys.py" "$LIB_DIR/oma-use-bg-keys.py"
install -m 0755 "$SRC_DIR/lib/oma-use-a11y.py" "$LIB_DIR/oma-use-a11y.py"
install -m 0755 "$SRC_DIR/lib/oma-use-layout.py" "$LIB_DIR/oma-use-layout.py"
install -m 0755 "$SRC_DIR/lib/oma-use-arrange.py" "$LIB_DIR/oma-use-arrange.py"
install -m 0755 "$SRC_DIR/lib/oma_used_wayland.py" "$LIB_DIR/oma_used_wayland.py"
install -m 0755 "$SRC_DIR/lib/oma_used_compositor.py" "$LIB_DIR/oma_used_compositor.py"
install -m 0755 "$SRC_DIR/lib/oma_used_hud.py" "$LIB_DIR/oma_used_hud.py"
install -m 0755 "$SRC_DIR/lib/oma_used_skydive.py" "$LIB_DIR/oma_used_skydive.py"
install -m 0755 "$SRC_DIR/lib/oma_use_act.py" "$LIB_DIR/oma_use_act.py"
install -m 0755 "$SRC_DIR/lib/oma_use_android.py" "$LIB_DIR/oma_use_android.py"
install -m 0755 "$SRC_DIR/lib/oma_use_approval.py" "$LIB_DIR/oma_use_approval.py"
install -m 0755 "$SRC_DIR/lib/oma_use_bg_ax.py" "$LIB_DIR/oma_use_bg_ax.py"
install -m 0755 "$SRC_DIR/lib/oma_use_bg_cdp.py" "$LIB_DIR/oma_use_bg_cdp.py"
install -m 0755 "$SRC_DIR/lib/oma_use_cdp_live.py" "$LIB_DIR/oma_use_cdp_live.py"
install -m 0755 "$SRC_DIR/lib/oma_use_compact.py" "$LIB_DIR/oma_use_compact.py"
install -m 0755 "$SRC_DIR/lib/oma_use_doctor.py" "$LIB_DIR/oma_use_doctor.py"
install -m 0755 "$SRC_DIR/lib/oma_use_endpoint.py" "$LIB_DIR/oma_use_endpoint.py"
install -m 0644 "$SRC_DIR/lib/oma-use-place.lua" "$LIB_DIR/oma-use-place.lua"
install -m 0755 "$SRC_DIR/lib/oma_use_place.py" "$LIB_DIR/oma_use_place.py"
install -m 0755 "$SRC_DIR/lib/oma_use_mcp.py" "$LIB_DIR/oma_use_mcp.py"
install -m 0755 "$SRC_DIR/lib/oma_use_native_live.py" "$LIB_DIR/oma_use_native_live.py"
install -m 0755 "$SRC_DIR/lib/oma_use_recorder.py" "$LIB_DIR/oma_use_recorder.py"
install -m 0755 "$SRC_DIR/lib/oma_use_remote.py" "$LIB_DIR/oma_use_remote.py"
install -m 0644 "$SRC_DIR/lib/oma_use_remote.html" "$LIB_DIR/oma_use_remote.html"
install -m 0755 "$SRC_DIR/lib/oma_use_runner.py" "$LIB_DIR/oma_use_runner.py"
install -m 0755 "$SRC_DIR/lib/oma_use_shots.py" "$LIB_DIR/oma_use_shots.py"
install -m 0755 "$SRC_DIR/lib/oma_use_second_opinion.py" "$LIB_DIR/oma_use_second_opinion.py"
install -m 0755 "$SRC_DIR/lib/oma_used_factory.py" "$LIB_DIR/oma_used_factory.py"
install -m 0755 "$SRC_DIR/lib/oma_use_factory_ui.py" "$LIB_DIR/oma_use_factory_ui.py"
install -m 0755 "$SRC_DIR/lib/oma_use_tile_ui.py" "$LIB_DIR/oma_use_tile_ui.py"
install -m 0755 "$SRC_DIR/lib/oma_use_telemetry.py" "$LIB_DIR/oma_use_telemetry.py"
install -m 0755 "$SRC_DIR/lib/oma_use_understand.py" "$LIB_DIR/oma_use_understand.py"
install -m 0755 "$SRC_DIR/lib/oma_use_turns.py" "$LIB_DIR/oma_use_turns.py"
install -m 0755 "$SRC_DIR/lib/oma_use_voice.py" "$LIB_DIR/oma_use_voice.py"
install -m 0755 "$SRC_DIR/lib/oma_use_world.py" "$LIB_DIR/oma_use_world.py"

# The compiled core: optional, the scripts do the same without it, only slower and with an interpreter that stays loaded.
# Moved into place in one step, because a running watcher or hidden display may be using the old one.
core_note=""
if cc=$(command -v cc || command -v gcc || command -v clang) &&
  "$cc" -std=c11 -O2 -o "$LIB_DIR/oma-use-core.new" "$SRC_DIR/src/oma-use-core.c" -lm 2>/dev/null; then
  mv -f "$LIB_DIR/oma-use-core.new" "$LIB_DIR/oma-use-core"
else
  rm -f "$LIB_DIR/oma-use-core.new" "$LIB_DIR/oma-use-core"  # never an old one next to newer scripts
  core_note="no working C compiler, so the slower scripts are used; for the fast core: omarchy pkg add base-devel, then run this again"
fi

install -m 0644 "$SRC_DIR/skill/SKILL.md" "$SKILL_DIR/SKILL.md"

# Wire the agent skill into any installed coding-agent harness skill directories
linked=()
real_skill=$(realpath -m -- "$SKILL_DIR" 2>/dev/null || printf '%s' "$SKILL_DIR")
for harness_skills in \
  "$HOME/.claude/skills" \
  "$HOME/.codex/skills" \
  "$HOME/.gemini/config/skills" \
  "$HOME/.config/opencode/skills"; do
  if [[ -d $harness_skills ]]; then
    target_link="$harness_skills/oma-use"
    real_target=$(realpath -m -- "$target_link" 2>/dev/null || printf '%s' "$target_link")
    [[ $real_target == "$real_skill" ]] && continue
    ln -sfn "$SKILL_DIR" "$target_link"
    linked+=("$target_link")
  fi
done

# Seed status.json & bar-status.json so the bar plugin's FileViews watch them cleanly from boot (zero polling)
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/oma-use"
BG_STATE_DIR="${OMA_USE_BG_STATE_DIR:-$STATE_DIR/bg}"
mkdir -p "$BG_STATE_DIR"
if [[ ! -f "$BG_STATE_DIR/status.json" ]]; then
  printf '{"active":false,"totalWindows":0,"sessions":[],"updatedAt":0}\n' >"$BG_STATE_DIR/status.json"
fi
if [[ ! -f "$STATE_DIR/bar-status.json" ]]; then
  printf '{"voice":{"listening":false,"heard":""},"live":{"active":false},"swarm":{"active":false,"count":0,"tasks":[]},"safety":{"paused":false},"updatedAt":0}\n' >"$STATE_DIR/bar-status.json"
fi

# Install native Omarchy shell bar plugin (copied, never symlinked — per omarchy plugin validate)
PLUGIN_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/omarchy/plugins/itskaitou.oma-use"
if [[ $WITH_PLUGIN == true && -d "$SRC_DIR/plugin/itskaitou.oma-use" ]]; then
  # Up to 0.4 the plugin had another ID; left in place, the bar would show two widgets
  OLD_PLUGIN_ID="0xkaitou.oma-use"
  OLD_PLUGIN_DIR="$(dirname "$PLUGIN_DIR")/$OLD_PLUGIN_ID"
  if [[ -e $OLD_PLUGIN_DIR || -L $OLD_PLUGIN_DIR ]]; then
    if command -v omarchy >/dev/null 2>&1 && [[ -n ${WAYLAND_DISPLAY:-} ]]; then
      omarchy plugin disable "$OLD_PLUGIN_ID" >/dev/null 2>&1 || true
      omarchy bar remove "$OLD_PLUGIN_ID" >/dev/null 2>&1 || true
    fi
    rm -rf "$OLD_PLUGIN_DIR"
    echo "Removed the old bar plugin $OLD_PLUGIN_ID"
  fi
  rm -rf "$PLUGIN_DIR"
  mkdir -p "$(dirname "$PLUGIN_DIR")"
  cp -r "$SRC_DIR/plugin/itskaitou.oma-use" "$PLUGIN_DIR"
  echo "Installed Omarchy bar plugin into $PLUGIN_DIR"
  if command -v omarchy >/dev/null 2>&1 && [[ -n ${WAYLAND_DISPLAY:-} ]]; then
    # A freshly copied plugin is unknown to the running shell until it rescans,
    # and it lands disabled, so `bar put` alone would be a silent no-op.
    if command -v omarchy-shell >/dev/null 2>&1; then
      omarchy-shell shell rescanPlugins >/dev/null 2>&1 || true
    fi
    if ! omarchy plugin enable itskaitou.oma-use --section centerBegin >/dev/null 2>&1; then
      echo "Note: could not enable the bar widget automatically. Enable it with:"
      echo "  omarchy plugin enable itskaitou.oma-use --section centerBegin"
    fi
  fi
fi

echo "Installed oma-use into $BIN_DIR"
echo "Installed agent skill into $SKILL_DIR"
if [[ -n $core_note ]]; then echo "Note: $core_note"; fi
if (( ${#linked[@]} > 0 )); then
  printf 'Linked skill into: %s\n' "${linked[*]}"
fi

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *)
    echo ""
    echo "Note: $BIN_DIR is not on your PATH. Add this to ~/.bashrc or ~/.zshrc:"
    echo "  export PATH=\"$BIN_DIR:\$PATH\""
    ;;
esac

if [[ $WITH_DEPS == true ]] && command -v omarchy >/dev/null 2>&1; then
  for pkg in sway wf-recorder python-pillow python-gobject gtk4-layer-shell at-spi2-core; do
    if ! pacman -Qq "$pkg" >/dev/null 2>&1; then
      echo ""
      echo "Installing $pkg..."
      omarchy pkg add "$pkg" || true
    fi
  done
fi

if [[ -x "$BIN_DIR/oma-use" ]]; then
  echo ""
  "$BIN_DIR/oma-use" doctor || true
  if ! command -v sway >/dev/null 2>&1; then
    echo ""
    echo "Tip: For the isolated hidden display (oma-use bg), install sway once:"
    echo "  omarchy pkg add sway"
  fi
  if ! command -v wf-recorder >/dev/null 2>&1; then
    echo ""
    echo "Tip: For recording and the live peek window (oma-use record / bg peek / bar Pop Out), install wf-recorder once:"
    echo "  omarchy pkg add wf-recorder"
  fi
fi
