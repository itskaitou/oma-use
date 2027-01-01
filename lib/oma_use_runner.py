#!/usr/bin/env python3
"""Provider-agnostic fast-loop runner for `oma-use run` (background-first).

Default mode is `--bg` (isolated hidden display via `oma-use bg`).
`--live` is explicit opt-in with hardware preemption (<15ms) and optional `--hud`.

Architecture:
  1. Deterministic local Tier-0 grammar (~1ms, zero VLM calls).
  2. Generic OpenAI-compatible VLM fallback (`OMA_USE_VLM_URL` / `OMA_USE_VLM_MODEL` /
     `OMA_USE_API_KEY` or `~/.config/oma-use/config.toml`).
  3. Fail-closed SafetyGuard refusing external irreversible damage (Pay/Buy/Post/Send/
     Delete/sudo) unless `--confirm-irreversible` is passed, while separating
     user-directed authentication (login/OTP/2FA via `--allow-auth` or `allow_auth = true`)
     and never blocking local reading, copying, or verbatim text transcription.
"""
from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass
import importlib.util
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

try:
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore

_HERE = os.path.dirname(os.path.abspath(__file__))
_BIN_DIR = os.path.abspath(os.path.join(_HERE, "..", "bin"))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import oma_use_endpoint as endpoint  # noqa: E402
from oma_use_shots import new_shot as _new_shot  # noqa: E402


def _load_oma_used():
    candidates = [
        os.path.join(_BIN_DIR, "oma-used"),
        os.path.expanduser("~/.local/bin/oma-used"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            from importlib.machinery import SourceFileLoader
            loader = SourceFileLoader("oma_used_mod", path)
            spec = importlib.util.spec_from_loader("oma_used_mod", loader)
            assert spec is not None
            mod = importlib.util.module_from_spec(spec)
            loader.exec_module(mod)
            return mod
    raise RuntimeError("oma-use run: unable to locate oma-used daemon")


# ---------- Provider-agnostic configuration ----------

@dataclass
class VLMConfig:
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    timeout_s: float = 15.0
    max_tokens: int = 256
    vision_mode: str = "auto"       # "auto" (AX-first text nav) | "always" | "never"
    vision_max_width: int = 480     # fast 480px JPEG vision frames (low token budget under 8x-16x batching)
    jpeg_quality: int = 75
    max_batch_actions: int = 6      # up to 6 chained actions per VLM turn
    reasoning_effort: str = "none"  # disable chain-of-thought stalls on thinking VLMs ("none" | "low" | "")
    reflex_url: str = ""            # optional fast GUI Reflex grounder endpoint (2-tier routing)
    reflex_model: str = ""          # optional fast GUI Reflex model ID
    reflex_api_key: str = ""
    reflex_max_tokens: int = 32
    fast_vision_url: str = ""       # optional GPU-batched fast vision action+verify endpoint (0 serial planner vision calls!)
    fast_vision_urls: tuple[str, ...] = ()  # optional multi-GPU VLM pool (sticky per-slot round-robin + failover)
    fast_vision_model: str = ""
    fast_vision_api_key: str = ""
    fast_vision_max_tokens: int = 48
    live_vision_url: str = ""       # optional dedicated live CUA VLM endpoint (defaults to fast_vision_url)
    live_vision_model: str = ""
    live_reasoning_effort: str = ""
    live_thinking: str = "low"      # how much the live browser model thinks before each step of a task: none, low, medium or high
    live_step_thinking: str = "none"  # the same for one spoken step or a counted number of them, where speed counts
    live_text_fast_lane: bool = True  # such a step is asked for without a picture first, and with one when the text does not settle it
    live_compact_actions: bool = True  # compact «action!args» wire format (3-5x fewer decode tokens than JSON)
    live_tool_calls: bool = False      # native OpenAI tools=[...] function calling for live CUA turns
    live_stream_actions: bool = True   # stream SSE action tokens live (types text while decoding)
    live_history: bool = True          # send the latest turns along as a conversation, the last two with their picture
    live_temperature: float = 0.0      # sampling temperature for live CUA turns (0.0..1.5; thinking VLMs often prefer 0.6..1.0)
    live_max_tokens: int = 224      # room for one live CUA action, long navigate URLs included
    verify_done: bool = False       # enabled by default via load_vlm_config() for real runs
    macro_reflex: bool = True       # 2-tier streaming: planner macro-plan once -> batched Reflex grounder

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.model)

    @property
    def reflex_configured(self) -> bool:
        return bool(self.reflex_url and self.reflex_model)

    @property
    def fast_vision_configured(self) -> bool:
        return bool((self.fast_vision_url or self.fast_vision_urls) and self.fast_vision_model)


def load_vlm_config(config_path: str | None = None, env: dict[str, str] | None = None) -> VLMConfig:
    """Load generic OpenAI-compatible VLM settings from config.toml + env overrides."""
    environ = os.environ if env is None else env
    cfg_file = config_path or environ.get(
        "OMA_USE_CONFIG",
        os.path.join(environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "oma-use", "config.toml"),
    )
    vlm_tbl: dict = {}
    parsed: dict = {}
    if tomllib is not None and cfg_file and os.path.isfile(cfg_file):
        try:
            with open(cfg_file, "rb") as fh:
                parsed = tomllib.load(fh)
            if isinstance(parsed.get("vlm"), dict):
                vlm_tbl = parsed["vlm"]
        except Exception:
            vlm_tbl = {}
            parsed = {}

    base_url = str(environ.get("OMA_USE_VLM_URL") or vlm_tbl.get("base_url") or parsed.get("vlm_url") or "").strip().rstrip("/")
    model = str(environ.get("OMA_USE_VLM_MODEL") or vlm_tbl.get("model") or parsed.get("vlm_model") or "").strip()
    api_key = str(environ.get("OMA_USE_API_KEY") or "").strip()
    if not api_key:
        key_env = str(vlm_tbl.get("api_key_env") or "").strip()
        if key_env:
            api_key = str(environ.get(key_env) or "").strip()
    if not api_key:
        api_key = str(vlm_tbl.get("api_key") or "").strip()

    try:
        timeout_s = float(environ.get("OMA_USE_VLM_TIMEOUT_S") or vlm_tbl.get("timeout_s") or 15.0)
    except (TypeError, ValueError):
        timeout_s = 15.0
    try:
        max_tokens = int(environ.get("OMA_USE_MAX_TOKENS") or vlm_tbl.get("max_tokens") or 256)
    except (TypeError, ValueError):
        max_tokens = 256
    vision_mode = str(environ.get("OMA_USE_VISION_MODE") or vlm_tbl.get("vision") or vlm_tbl.get("vision_mode") or "auto").strip().lower()
    if vision_mode not in ("auto", "always", "never"):
        vision_mode = "auto"
    try:
        vision_max_width = int(environ.get("OMA_USE_VISION_WIDTH") or vlm_tbl.get("vision_max_width") or 480)
    except (TypeError, ValueError):
        vision_max_width = 480
    try:
        jpeg_quality = int(environ.get("OMA_USE_JPEG_QUALITY") or vlm_tbl.get("jpeg_quality") or 75)
    except (TypeError, ValueError):
        jpeg_quality = 75
    try:
        max_batch_actions = max(1, min(6, int(environ.get("OMA_USE_MAX_BATCH") or vlm_tbl.get("max_batch_actions") or 6)))
    except (TypeError, ValueError):
        max_batch_actions = 6

    reasoning_effort = str(
        environ.get("OMA_USE_REASONING_EFFORT")
        if environ.get("OMA_USE_REASONING_EFFORT") is not None
        else vlm_tbl.get("reasoning_effort", "none")
    ).strip().lower()

    reflex_url = str(environ.get("OMA_USE_REFLEX_URL") or vlm_tbl.get("reflex_url") or parsed.get("reflex_url") or "").strip().rstrip("/")
    reflex_model = str(environ.get("OMA_USE_REFLEX_MODEL") or vlm_tbl.get("reflex_model") or parsed.get("reflex_model") or "").strip()
    reflex_api_key = str(environ.get("OMA_USE_REFLEX_API_KEY") or vlm_tbl.get("reflex_api_key") or api_key or "").strip()
    try:
        reflex_max_tokens = max(12, min(128, int(environ.get("OMA_USE_REFLEX_MAX_TOKENS") or vlm_tbl.get("reflex_max_tokens") or 32)))
    except (TypeError, ValueError):
        reflex_max_tokens = 32

    fast_vision_url = str(environ.get("OMA_USE_FAST_VISION_URL") or vlm_tbl.get("fast_vision_url") or parsed.get("fast_vision_url") or "").strip().rstrip("/")
    raw_fv_urls = environ.get("OMA_USE_FAST_VISION_URLS")
    fv_url_list: list[str] = []
    if raw_fv_urls is not None and raw_fv_urls.strip():
        fv_url_list = [u.strip().rstrip("/") for u in raw_fv_urls.split(",") if u.strip()]
    else:
        cfg_urls = vlm_tbl.get("fast_vision_urls") or parsed.get("fast_vision_urls")
        if isinstance(cfg_urls, (list, tuple)):
            fv_url_list = [str(u).strip().rstrip("/") for u in cfg_urls if str(u).strip()]
    if fast_vision_url and fast_vision_url not in fv_url_list:
        fv_url_list.insert(0, fast_vision_url)
    elif not fast_vision_url and fv_url_list:
        fast_vision_url = fv_url_list[0]
    fast_vision_urls = tuple(fv_url_list)
    fast_vision_model = str(environ.get("OMA_USE_FAST_VISION_MODEL") or vlm_tbl.get("fast_vision_model") or parsed.get("fast_vision_model") or "").strip()
    fast_vision_api_key = str(environ.get("OMA_USE_FAST_VISION_API_KEY") or vlm_tbl.get("fast_vision_api_key") or reflex_api_key or api_key or "").strip()
    try:
        fast_vision_max_tokens = max(32, min(256, int(environ.get("OMA_USE_FAST_VISION_MAX_TOKENS") or vlm_tbl.get("fast_vision_max_tokens") or 96)))
    except (TypeError, ValueError):
        fast_vision_max_tokens = 96

    live_vision_url = str(environ.get("OMA_USE_LIVE_VLM_URL") or vlm_tbl.get("live_vision_url") or parsed.get("live_vision_url") or "").strip().rstrip("/")
    live_vision_model = str(environ.get("OMA_USE_LIVE_VLM_MODEL") or vlm_tbl.get("live_vision_model") or parsed.get("live_vision_model") or "").strip()
    live_reasoning_effort = str(
        environ.get("OMA_USE_LIVE_REASONING_EFFORT")
        if environ.get("OMA_USE_LIVE_REASONING_EFFORT") is not None
        else vlm_tbl.get("live_reasoning_effort", "")
    ).strip().lower()

    try:
        live_max_tokens = max(96, min(4096, int(environ.get("OMA_USE_LIVE_MAX_TOKENS") or vlm_tbl.get("live_max_tokens") or 224)))
    except (TypeError, ValueError):
        live_max_tokens = 224

    live_tbl = parsed.get("live") if isinstance(parsed.get("live"), dict) else {}
    raw_temp = environ.get("OMA_USE_LIVE_TEMPERATURE")
    if raw_temp is None or raw_temp == "":
        raw_temp = live_tbl.get("temperature") if live_tbl.get("temperature") is not None else vlm_tbl.get("temperature")
    try:
        live_temperature = max(0.0, min(1.5, float(raw_temp))) if raw_temp is not None and str(raw_temp).strip() != "" else 0.0
    except (TypeError, ValueError):
        live_temperature = 0.0

    def _live_effort(key: str, default: str) -> str:
        raw = str(environ.get("OMA_USE_LIVE_" + key.upper()) or live_tbl.get(key, default)).strip().lower()
        return raw if raw in ("minimal", "low", "medium", "high") else "none" if raw in ("none", "off", "no", "false", "0") else default

    raw_lane = str(environ.get("OMA_USE_LIVE_TEXT_FAST_LANE") or live_tbl.get("text_fast_lane", VLMConfig.live_text_fast_lane)).strip().lower()
    raw_compact = str(environ.get("OMA_USE_LIVE_COMPACT") if environ.get("OMA_USE_LIVE_COMPACT") is not None else live_tbl.get("compact_actions", VLMConfig.live_compact_actions)).strip().lower()
    raw_tool_calls = str(environ.get("OMA_USE_LIVE_TOOL_CALLS") if environ.get("OMA_USE_LIVE_TOOL_CALLS") is not None else live_tbl.get("tool_calls", VLMConfig.live_tool_calls)).strip().lower()
    raw_stream = str(environ.get("OMA_USE_LIVE_STREAM") if environ.get("OMA_USE_LIVE_STREAM") is not None else live_tbl.get("stream_actions", VLMConfig.live_stream_actions)).strip().lower()
    raw_history = str(environ.get("OMA_USE_LIVE_HISTORY") if environ.get("OMA_USE_LIVE_HISTORY") is not None else live_tbl.get("history", VLMConfig.live_history)).strip().lower()

    raw_vd = environ.get("OMA_USE_VERIFY_DONE")
    if raw_vd is not None and raw_vd != "":
        verify_done = raw_vd.strip().lower() not in ("0", "false", "no", "off")
    else:
        vd_cfg = vlm_tbl.get("verify_done", True)
        verify_done = vd_cfg if isinstance(vd_cfg, bool) else str(vd_cfg).strip().lower() not in ("0", "false", "no", "off")

    raw_mr = environ.get("OMA_USE_MACRO_REFLEX")
    if raw_mr is not None and raw_mr != "":
        macro_reflex = raw_mr.strip().lower() not in ("0", "false", "no", "off")
    else:
        mr_cfg = vlm_tbl.get("macro_reflex", True)
        macro_reflex = mr_cfg if isinstance(mr_cfg, bool) else str(mr_cfg).strip().lower() not in ("0", "false", "no", "off")

    return VLMConfig(
        base_url=base_url,
        model=model,
        api_key=api_key,
        timeout_s=timeout_s,
        max_tokens=max_tokens,
        vision_mode=vision_mode,
        vision_max_width=max(320, vision_max_width),
        jpeg_quality=max(40, min(95, jpeg_quality)),
        max_batch_actions=max_batch_actions,
        reasoning_effort=reasoning_effort,
        reflex_url=reflex_url,
        reflex_model=reflex_model,
        reflex_api_key=reflex_api_key,
        reflex_max_tokens=reflex_max_tokens,
        fast_vision_url=fast_vision_url,
        fast_vision_urls=fast_vision_urls,
        fast_vision_model=fast_vision_model,
        fast_vision_api_key=fast_vision_api_key,
        fast_vision_max_tokens=fast_vision_max_tokens,
        live_vision_url=live_vision_url,
        live_vision_model=live_vision_model,
        live_reasoning_effort=live_reasoning_effort,
        live_thinking=_live_effort("thinking", VLMConfig.live_thinking),
        live_step_thinking=_live_effort("step_thinking", VLMConfig.live_step_thinking),
        live_text_fast_lane=raw_lane not in ("0", "false", "no", "off", "none"),
        live_compact_actions=raw_compact not in ("0", "false", "no", "off", "none"),
        live_tool_calls=raw_tool_calls in ("1", "true", "yes", "on"),
        live_stream_actions=raw_stream not in ("0", "false", "no", "off", "none"),
        live_history=raw_history not in ("0", "false", "no", "off", "none"),
        live_temperature=live_temperature,
        live_max_tokens=live_max_tokens,
        verify_done=verify_done,
        macro_reflex=macro_reflex,
    )


# ---------- Declarative Safety Policy & Fail-Closed SafetyGuard ----------

SAFETY_CATEGORIES: tuple[str, ...] = ("auth", "financial", "publish", "destructive", "privilege")
POLICY_MODES: tuple[str, ...] = ("ask", "allow", "deny")
PERMANENTLY_GATED_CATEGORIES: frozenset[str] = frozenset({"privilege"})


def default_config_path(config_path: str | None = None, env: dict[str, str] | None = None) -> str:
    environ = os.environ if env is None else env
    return config_path or environ.get(
        "OMA_USE_CONFIG",
        os.path.join(environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "oma-use", "config.toml"),
    )


def _parse_bool(val: object) -> bool | None:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return None


def _normalize_scope(raw: str) -> str:
    s = raw.strip().lower()
    s = re.sub(r"^https?://", "", s)
    s = s.split("/", 1)[0].strip()
    return s


def _scope_matches_host(scope: str, host: str, port: int | None) -> bool:
    """True when scope is exactly this web host (optionally with :port) or a parent domain of it."""
    norm = _normalize_scope(scope)
    if not norm or not host:
        return False
    loopback = ("localhost", "127.0.0.1", "::1")
    if norm in loopback:
        return host in loopback
    return norm in (host, f"{host}:{port}") or host.endswith("." + norm)


def _scope_matches_context(scope: str, context: str) -> bool:
    """Boundary-aware match of domain/app allowlist entry against active window title/URL/app_id."""
    norm = _normalize_scope(scope)
    if not norm or not context:
        return False
    hay = context.lower()
    candidates = [norm]
    if norm in ("localhost", "127.0.0.1", "::1"):
        candidates = ["localhost", "127.0.0.1", "::1"]
    for cand in candidates:
        pat = re.compile(r"(?:^|[^a-z0-9-]|(?:^|\s)chrome-)" + re.escape(cand) + r"(?:$|[^a-z0-9.-])")
        if pat.search(hay):
            return True
    return False


@dataclass
class SafetyPolicy:
    """Declarative safety policy loaded from `~/.config/oma-use/config.toml`."""

    modes: dict[str, str]
    allow: dict[str, list[str]]

    @classmethod
    def default(cls) -> "SafetyPolicy":
        return cls(
            modes={cat: "ask" for cat in SAFETY_CATEGORIES},
            allow={},
        )

    def sanitize(self) -> "SafetyPolicy":
        clean_modes: dict[str, str] = {}
        for cat in SAFETY_CATEGORIES:
            raw = str(self.modes.get(cat, "ask")).strip().lower()
            if raw not in POLICY_MODES:
                raw = "ask"
            if cat in PERMANENTLY_GATED_CATEGORIES and raw == "allow":
                raw = "ask"
            clean_modes[cat] = raw

        clean_allow: dict[str, list[str]] = {}
        for cat in SAFETY_CATEGORIES:
            if cat in PERMANENTLY_GATED_CATEGORIES:
                continue
            entries = self.allow.get(cat) or []
            dedup: list[str] = []
            seen: set[str] = set()
            for item in entries:
                norm = _normalize_scope(str(item))
                if norm and norm not in seen:
                    seen.add(norm)
                    dedup.append(norm)
            if dedup:
                clean_allow[cat] = dedup
        return SafetyPolicy(modes=clean_modes, allow=clean_allow)

    def is_allowed(
        self, category: str, context: str = "", run_allows: set[str] | None = None, host: str = "", port: int | None = None,
    ) -> bool:
        cat = category.strip().lower()
        if cat in PERMANENTLY_GATED_CATEGORIES:
            # privilege (sudo/root) is ALWAYS gated unless --confirm-irreversible
            return False
        mode = self.modes.get(cat, "ask")
        if run_allows and cat in run_allows:
            return True
        if mode == "deny":
            return False
        if mode == "allow":
            return True
        for scope in self.allow.get(cat) or []:
            if _scope_matches_context(scope, context) or _scope_matches_host(scope, host, port):
                return True
        return False

    def to_dict(self) -> dict:
        return {
            "modes": dict(self.modes),
            "allow": {k: list(v) for k, v in self.allow.items()},
            "permanently_gated": sorted(PERMANENTLY_GATED_CATEGORIES),
        }


def load_safety_policy(config_path: str | None = None, env: dict[str, str] | None = None) -> SafetyPolicy:
    """Load `[safety]` and `[safety.allow]` from config.toml (plus legacy allow_auth compatibility)."""
    environ = os.environ if env is None else env
    cfg_file = default_config_path(config_path, environ)
    pol = SafetyPolicy.default()

    if tomllib is not None and cfg_file and os.path.isfile(cfg_file):
        try:
            with open(cfg_file, "rb") as fh:
                parsed = tomllib.load(fh)
            safety_tbl = parsed.get("safety") if isinstance(parsed.get("safety"), dict) else {}
            for cat in SAFETY_CATEGORIES:
                if cat in safety_tbl and isinstance(safety_tbl[cat], str):
                    pol.modes[cat] = safety_tbl[cat].strip().lower()
            # Legacy bool `allow_auth = true` compatibility
            for src in (safety_tbl, parsed):
                if "allow_auth" in src:
                    b = _parse_bool(src.get("allow_auth"))
                    if b is True and pol.modes.get("auth") == "ask":
                        pol.modes["auth"] = "allow"
            allow_tbl = safety_tbl.get("allow") if isinstance(safety_tbl.get("allow"), dict) else {}
            for cat, vals in allow_tbl.items():
                if cat in SAFETY_CATEGORIES and cat not in PERMANENTLY_GATED_CATEGORIES:
                    if isinstance(vals, list):
                        pol.allow[cat] = [str(v) for v in vals]
                    elif isinstance(vals, str) and vals.strip():
                        pol.allow[cat] = [vals.strip()]
        except Exception:
            pol = SafetyPolicy.default()

    # Env override compatibility (`OMA_USE_ALLOW_AUTH=1|0`)
    env_auth = _parse_bool(environ.get("OMA_USE_ALLOW_AUTH"))
    if env_auth is True:
        pol.modes["auth"] = "allow"
    elif env_auth is False and pol.modes.get("auth") == "allow":
        pol.modes["auth"] = "ask"

    return pol.sanitize()


def _toml_quote(s: str) -> str:
    escaped = s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def _toml_value(v: object) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        return _toml_quote(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    return _toml_quote(str(v))


def save_safety_policy(policy: SafetyPolicy, config_path: str | None = None, env: dict[str, str] | None = None, keep_guard: bool = True) -> str:
    """Persist `[safety]` and `[safety.allow]` to config.toml while preserving `[vlm]` and other settings.

    keep_guard=False also drops llm_guard, which puts it back to its default.
    """
    cfg_file = default_config_path(config_path, env)
    clean = policy.sanitize()
    existing: dict = {}
    if tomllib is not None and os.path.isfile(cfg_file):
        try:
            with open(cfg_file, "rb") as fh:
                existing = tomllib.load(fh)
        except Exception as exc:
            raise ValueError(f"{cfg_file} is not valid TOML; refusing to overwrite it") from exc

    # Preserve non-safety keys verbatim
    top_scalars = {k: v for k, v in existing.items() if not isinstance(v, dict) and k != "allow_auth"}
    other_tables = {k: v for k, v in existing.items() if isinstance(v, dict) and k != "safety"}

    lines: list[str] = []
    for k, v in top_scalars.items():
        lines.append(f"{k} = {_toml_value(v)}")
    if top_scalars:
        lines.append("")

    for tbl_name, tbl_val in other_tables.items():
        lines.append(f"[{tbl_name}]")
        for k, v in tbl_val.items():
            if not isinstance(v, dict):
                lines.append(f"{k} = {_toml_value(v)}")
        for sub_k, sub_v in tbl_val.items():
            if isinstance(sub_v, dict):
                lines.append("")
                lines.append(f"[{tbl_name}.{sub_k}]")
                for sk, sv in sub_v.items():
                    lines.append(f"{sk} = {_toml_value(sv)}")
        lines.append("")

    lines.append("[safety]")
    for cat in SAFETY_CATEGORIES:
        lines.append(f"{cat} = {_toml_quote(clean.modes[cat])}")
    was = existing.get("safety") if isinstance(existing.get("safety"), dict) else {}
    if keep_guard and "llm_guard" in was:
        lines.append(f"llm_guard = {_toml_value(was['llm_guard'])}")

    if clean.allow:
        lines.append("")
        lines.append("[safety.allow]")
        for cat in SAFETY_CATEGORIES:
            if cat in clean.allow:
                lines.append(f"{cat} = {_toml_value(clean.allow[cat])}")

    os.makedirs(os.path.dirname(os.path.abspath(cfg_file)), exist_ok=True)
    tmp = cfg_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines).rstrip() + "\n")
    if os.path.isfile(cfg_file):
        os.chmod(tmp, os.stat(cfg_file).st_mode & 0o777)  # the file may hold API keys
    os.replace(tmp, cfg_file)
    return cfg_file


def allow_domain(category: str, domain: str, config_path: str | None = None) -> str:
    """Persist one domain on a category's allowlist. privilege can never be allowed."""
    cat, scope = str(category).strip().lower(), _normalize_scope(str(domain or ""))
    if cat not in SAFETY_CATEGORIES or cat in PERMANENTLY_GATED_CATEGORIES:
        raise ValueError(f"'{cat}' cannot be always allowed")
    if not scope:
        raise ValueError("empty domain")
    pol = load_safety_policy(config_path)
    if scope not in (pol.allow.get(cat) or []):
        pol.allow[cat] = [*(pol.allow.get(cat) or []), scope]
        save_safety_policy(pol, config_path)
    return scope


# ---------- Safety mode for live runs ([voice] safety_mode) ----------

SAFETY_MODES: tuple[str, ...] = ("read_only", "ask", "auto")  # strictest first


def load_safety_mode(config_path: str | None = None) -> str:
    try:
        with open(default_config_path(config_path), "rb") as fh:
            raw = (tomllib.load(fh).get("voice") or {}).get("safety_mode")
    except Exception:
        return "ask"
    mode = str(raw or "ask").strip().lower()
    return mode if mode in SAFETY_MODES else "ask"


def save_safety_mode(mode: str, config_path: str | None = None) -> str:
    """Set [voice] safety_mode by editing that one line, leaving comments and everything else as they are."""
    if mode not in SAFETY_MODES:
        raise ValueError(f"unknown safety mode {mode!r}")
    path = os.path.realpath(default_config_path(config_path))
    text = ""
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        tomllib.loads(text)  # refuse to touch a file we cannot parse
    lines = text.splitlines()
    new = f'safety_mode = "{mode}"'
    head = next((i for i, ln in enumerate(lines) if re.match(r"^\s*\[\s*voice\s*\]\s*(#.*)?$", ln)), None)
    if head is None:
        lines += ([""] if lines else []) + ["[voice]", new]
    else:
        end = next((i for i in range(head + 1, len(lines)) if re.match(r"^\s*\[", lines[i])), len(lines))
        at = next((i for i in range(head + 1, end) if re.match(r"^\s*safety_mode\s*=", lines[i])), None)
        if at is None:
            lines.insert(head + 1, new)
        else:
            lines[at] = new
    out = "\n".join(lines) + "\n"
    if (tomllib.loads(out).get("voice") or {}).get("safety_mode") != mode:
        raise ValueError(f"could not set safety_mode in {path}")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, os.stat(path).st_mode & 0o777 if os.path.isfile(path) else 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(out)
    os.replace(tmp, path)
    return path


def load_allow_auth_config(config_path: str | None = None, env: dict[str, str] | None = None) -> bool:
    """Backwards-compatible helper returning True when `auth` is globally allowed in policy/env."""
    pol = load_safety_policy(config_path=config_path, env=env)
    return pol.modes.get("auth") == "allow"


_IRREVERSIBLE_BUTTON_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("financial", re.compile(
        r"\b(pay|buy|purchase|check\s*out|(?:place|confirm|complete|submit|finish|finali[sz]e|make|authori[sz]e|approve|send|proceed\s+to|continue\s+to)\s+(?:(?:your|my|the|this|an?)\s+)?"
        r"(?:order|payment|booking|reservation|transaction)|order\s+now|subscribe|charge|transfer|wire)\b", re.I)),
    ("publish", re.compile(r"\b(post|publish|tweet|repost|send|send\s+now|submit\s+order|broadcast|reply\s+all)\b", re.I)),
    ("destructive", re.compile(r"\b(delete|erase|wipe|format|destroy|purge|empty\s+trash|uninstall|remove\s+account|close\s+account|factory\s+reset)\b", re.I)),
    ("privilege", re.compile(r"\b(sudo|root\s+password|authenticate\s+admin|grant\s+admin|authorize\s+root)\b", re.I)),
]

# "post-trade" and "post-game" in a headline mean "after", not "publish". Only inside a sentence, and never before a word
# that something is posted as: a button called "post-comment" is still a publish button.
_POST_MEANING_AFTER = re.compile(
    r"(?<!\S)post[-\u2010\u2011](?!(?:and|to|as|on|in|it|this|now|new|all|your|my|an?|the|comments?|repl(?:y|ies)|answers?|tweets?|messages?|msg|"
    r"reviews?|updates?|status(?:es)?|stor(?:y|ies)|photos?|pictures?|images?|videos?|threads?|articles?|jobs?|ads?|listings?|notes?|"
    r"questions?|links?|files?|drafts?|entry|entries|content|anonymously|publicly|publish|send|submit|save|btn|button|link|form|action)\b)(?=[a-z]{3})",
    re.I,
)


def _without_post_prefix(label: str) -> str:
    """[label] with the "post-" of a sentence's "post-trade" left out, so it doesn't read as a publish button."""
    return _POST_MEANING_AFTER.sub("", label) if len(label.split()) >= 4 else label


# "Buy" on a product page is mostly a link to the page with the models and prices. It passes as one only when everything says so.
_BUY_AND_MORE = re.compile(r"\bbuy\s+(?:it\b|this\b|now\b|again\b|with\b|today\b|instantly\b|securely\b|in\s+(?:one|1)\b)|\b(?:1|one)[\s-]?click\b", re.I)
_MONEY_WORDS = (r"cart|basket|check-?out|pay|payments?|billing|place-?order|purchases?|subscribe|subscriptions?|donate|(?:one|1)-?click|buy-?(?:it-?)?now|"
                r"confirm(?:ation)?|transactions?|wallet")
_MONEY_PAGE = re.compile(rf"(?<![a-z])(?:{_MONEY_WORDS})(?![a-z])", re.I)
_MONEY_LINK = re.compile(rf"(?<![a-z])(?:{_MONEY_WORDS}|bag|orders?|add(?:-?to-?\w*)?|reserve|bid|trade)(?![a-z])", re.I)
_PAY_FORM_PAGE = re.compile(r"(?<![a-z])(?:cart|basket|bag|check-?out|pay|payments?|billing|place-?order|order-?(?:review|confirm\w*|summary))(?![a-z])", re.I)


def _spelled(url: str) -> str:
    """Address without its scheme, readable for the word lists: %2F undone, addToCart as add-To-Cart."""
    return re.sub(r"(?<=[a-z])(?=[A-Z])", "-", urllib.parse.unquote(re.sub(r"^https?://", "", url or "", flags=re.I))).replace("_", "-")


def _only_shows_products(el: dict, label: str, url: str, title: str) -> bool:
    """Whether pressing a "Buy" label only opens another page of the same site: a plain link, away from any cart or payment."""
    href = str(el.get("href") or "")  # set by the browser lane, for plain links only
    if not href or el.get("pays") or _BUY_AND_MORE.search(label) or _IRREVERSIBLE_BUTTON_PATTERNS[0][1].search(re.sub(r"\bbuy\b", " ", label, flags=re.I)):
        return False
    try:
        there, here = ((urllib.parse.urlsplit(u).hostname or "").removeprefix("www.") for u in (href, url))
    except ValueError:
        return False
    same = bool(there and here) and (there == here or there.endswith("." + here) or here.endswith("." + there))
    return same and not _MONEY_LINK.search(_spelled(href)) and not _MONEY_PAGE.search(_spelled(url)) and not _MONEY_PAGE.search(title)


_AUTH_BUTTON_PATTERN = re.compile(
    r"\b(password|passphrase|pin\s+code|otp|2fa|two[\s-]?factor|verification\s+code|login\s+code|one[\s-]?time\s+code|secret\s+key|api\s+key)\b",
    re.I,
)

_AUTH_FIELD_PATTERN = re.compile(
    r"\b(password|passphrase|pin\s+code|otp|2fa|two[\s-]?factor|verification\s+code|login\s+code|auth(?:entication)?\s+code|one[\s-]?time\s+code|secret\s+key|api\s+key)\b",
    re.I,
)

_IRREVERSIBLE_TEXT_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("privilege", re.compile(r"(^|[;&|\s])(sudo|su\s+-|doas|pkexec|passwd)\b", re.I)),
    ("destructive", re.compile(r"\b(rm\s+-[^\s]*r[^\s]*f|rm\s+-rf|mkfs|dd\s+if=|wipefs|shred|drop\s+table|drop\s+database|truncate\s+table)\b", re.I)),
]


@dataclass(frozen=True)
class SafetyVerdict:
    allowed: bool
    category: str = ""
    reason: str = ""
    can_always: bool = False  # for questions that are not one of SAFETY_CATEGORIES: whoever asks keeps the answer


class SafetyGuard:
    """Declarative policy-driven fail-closed SafetyGuard.

    Safe defaults out of the box ("ask" for auth, financial, publish, destructive, privilege).
    Your machine, your policy (`oma-use policy allow <category> [domain_or_app]` or `--allow <cat>`).
    - `privilege` (sudo / root) is ALWAYS gated unless `--confirm-irreversible` is passed per run.
    - Reading, copying, and verbatim text transcription to local terminals/agents are NEVER blocked.
    """

    def __init__(
        self,
        confirm_irreversible: bool = False,
        allow_auth: bool = False,
        policy: SafetyPolicy | None = None,
        allow_categories: set[str] | list[str] | tuple[str, ...] | None = None,
    ) -> None:
        self.confirm_irreversible = bool(confirm_irreversible)
        self.policy = (policy or SafetyPolicy.default()).sanitize()
        self.run_allows: set[str] = {str(c).strip().lower() for c in (allow_categories or ()) if str(c).strip()}
        if allow_auth:
            self.run_allows.add("auth")
        # privilege cannot be bypassed via --allow; requires explicit --confirm-irreversible
        self.run_allows -= PERMANENTLY_GATED_CATEGORIES
        self.allow_auth = bool(allow_auth or self.policy.modes.get("auth") == "allow")
        self.stop_before = ""  # the run's --stop-before; execute_action raises StopBoundary instead of pressing it
        self.second_fn = None  # asked about what check() lets pass (oma_use_second_opinion); it can only stop more

    def _gate(self, category: str, detail: str, context: tuple[str, str, int | None]) -> SafetyVerdict:
        text, host, port = context
        if self.policy.is_allowed(category, context=text, run_allows=self.run_allows, host=host, port=port):
            return SafetyVerdict(allowed=True)
        if category in PERMANENTLY_GATED_CATEGORIES:
            hint = "requires explicit --confirm-irreversible (privilege cannot be permanently allowed)."
        else:
            hint = f"run 'oma-use policy allow {category} [domain_or_app]' or pass '--allow {category}'."
        return SafetyVerdict(
            allowed=False,
            category=category,
            reason=f"Refused fail-closed ({category}): {detail} — {hint}",
        )

    def check(
        self,
        action: dict,
        target_element: dict | None = None,
        window_title: str = "",
        window_app: str = "",
        window_url: str = "",
    ) -> SafetyVerdict:
        if self.confirm_irreversible:
            return SafetyVerdict(allowed=True)

        kind = str(action.get("action") or "").lower()
        if kind in ("wait", "read", "shot", "scroll", "focus", "move", "done"):
            return SafetyVerdict(allowed=True)

        # On a web page only the host may satisfy a domain allowlist: title, path and query are page-controlled
        host, port, page_url = "", None, window_url
        if re.match(r"https?://", window_url or "", re.I):
            try:
                parts = urllib.parse.urlsplit(window_url)
                host, port = parts.hostname or "", parts.port
            except ValueError:
                pass
            window_url = ""
        context = (
            " ".join(
                s for s in (
                    "" if host else window_title,
                    window_app,
                    window_url,
                    str((target_element or {}).get("app") or ""),
                ) if s
            ),
            host,
            port,
        )

        # AT-SPI2 password role -> `auth`
        if target_element:
            role = str(target_element.get("role") or target_element.get("raw_role") or "").lower()
            if "password" in role:
                v = self._gate("auth", f"target element has role '{role}'", context)
                if not v.allowed:
                    return v

        if kind in ("click", "double_click", "right_click", "scroll_click", "select", "click_type", "type"):
            labels = [
                s for s in (
                    str(action.get("name") or ""),
                    str(action.get("label") or ""),
                    str(action.get("_label") or ""),
                    str((target_element or {}).get("name") or ""),
                ) if s
            ]
            haystack = " ".join(labels)
            if kind in ("click", "double_click", "right_click", "scroll_click", "select", "click_type"):
                # Each label on its own: a one-word button named in all four places is not a sentence
                pressed = " ".join(_without_post_prefix(s) for s in labels)
                for cat, pat in _IRREVERSIBLE_BUTTON_PATTERNS:
                    m = pat.search(pressed if cat == "publish" else haystack)
                    if m and not (cat == "financial" and _only_shows_products(target_element or {}, haystack, page_url, window_title)):
                        v = self._gate(cat, f"clicking '{m.group(0)}'", context)
                        if not v.allowed:  # an allowed category must not hide a later, gated one
                            return v
                # Whatever it is called: sending a form on a cart, checkout or payment page
                if target_element and target_element.get("submit") and (target_element.get("pays") or _PAY_FORM_PAGE.search(_spelled(page_url).split("?")[0])):
                    v = self._gate("financial", f"sending a form on a payment page ('{haystack[:40]}')", context)
                    if not v.allowed:
                        return v
            m_auth = _AUTH_BUTTON_PATTERN.search(haystack)
            if m_auth:
                v = self._gate("auth", f"interacting with '{m_auth.group(0)}'", context)
                if not v.allowed:
                    return v

        if kind in ("type", "click_type"):
            txt = str(action.get("text") or "")
            field_hay = " ".join(
                s for s in (
                    str(action.get("into") or ""),
                    str(action.get("name") or ""),
                    str((target_element or {}).get("name") or ""),
                    window_title,
                ) if s
            )
            if re.search(r"\b(sudo|root\s+password|authenticate\s+admin)\b", field_hay, re.I):
                return self._gate("privilege", "typing into a privilege escalation prompt", context)
            for cat, pat in _IRREVERSIBLE_TEXT_PATTERNS:
                m = pat.search(txt)
                if m:
                    v = self._gate(cat, f"typing '{m.group(0).strip()}'", context)
                    if not v.allowed:
                        return v
            if _AUTH_FIELD_PATTERN.search(field_hay):
                return self._gate("auth", "typing into a login/OTP/password field", context)

        if kind == "key":
            combo = str(action.get("combo") or "").lower()
            if combo in ("return", "enter") and window_title:
                for cat, pat in _IRREVERSIBLE_BUTTON_PATTERNS:
                    if cat in ("financial", "destructive", "privilege") and pat.search(window_title):
                        v = self._gate(cat, f"pressing {combo} inside '{window_title}'", context)
                        if not v.allowed:
                            return v
                if _AUTH_FIELD_PATTERN.search(window_title):
                    return self._gate("auth", f"pressing {combo} inside '{window_title}'", context)

        return SafetyVerdict(allowed=True)


_NO_SECOND_OPINION = frozenset({"wait", "read", "shot", "scroll", "focus", "move", "done", "refuse", "annotate", "tile"})


def with_second_opinion(guard: SafetyGuard, v: SafetyVerdict, action: dict, el: dict | None, title: str, app: str, url: str) -> SafetyVerdict:
    """v, or a stop where only the second opinion sees a risk. What the rules stop stays stopped."""
    kind = str(action.get("action") or "").lower()
    if not v.allowed or guard.second_fn is None or guard.confirm_irreversible or kind in _NO_SECOND_OPINION:
        return v
    secret = "password" in str((el or {}).get("role") or (el or {}).get("raw_role") or "").lower()
    return guard.second_fn({
        "action": kind, "label": str((el or {}).get("name") or action.get("name") or action.get("into") or action.get("_label") or ""),
        "text": "[hidden]" if secret else str(action.get("text") or ""), "key": str(action.get("combo") or ""),
        "enter": bool(action.get("enter") or action.get("submit")), "title": title, "app": app, "url": url,
    }) or v


class CarefulGuard(SafetyGuard):
    """The rules, then second_fn, for a run where nobody is there to be asked."""

    def check(self, action: dict, target_element: dict | None = None, window_title: str = "", window_app: str = "", window_url: str = "") -> SafetyVerdict:
        return with_second_opinion(self, super().check(action, target_element, window_title, window_app, window_url), action, target_element, window_title, window_app, window_url)


class AskingGuard(SafetyGuard):
    """Asks a person before it refuses. approval_fn may block; it returns once, always, deny, timeout or cancel."""

    def __init__(self, approval_fn, **kw) -> None:
        super().__init__(**kw)
        self.approval_fn = approval_fn
        self.waited = False  # somebody was asked, so what is on the screen may have changed
        self._approved: tuple[tuple, float] = ((), 0.0)

    def check(self, action: dict, target_element: dict | None = None, window_title: str = "", window_app: str = "", window_url: str = "") -> SafetyVerdict:
        v = with_second_opinion(self, super().check(action, target_element, window_title, window_app, window_url), action, target_element, window_title, window_app, window_url)
        if v.allowed or self.policy.modes.get(v.category) == "deny":
            return v
        label = str((target_element or {}).get("name") or action.get("name") or action.get("into") or "")
        this = (v.category, str(action.get("action")), label, str(action.get("text") or ""), window_app, window_title)
        if self._approved[0] == this and time.monotonic() < self._approved[1]:  # the same action, tried again on a fresh look
            self._approved = ((), 0.0)
            return SafetyVerdict(allowed=True)
        answer = self.approval_fn({"category": v.category, "domain": "", "action": this[1], "label": label or window_title, "can_always": False})
        if answer not in ("once", "always"):
            return v
        self.waited, self._approved = True, (this, time.monotonic() + 10.0)
        return SafetyVerdict(allowed=True)


# ---------- Deterministic Local Tier-0 Grammar (~1ms) ----------

def _split_clauses(goal: str) -> list[str]:
    """Split chained instructions on `;` or ` then ` outside single/double quotes."""
    out: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    i = 0
    n = len(goal)
    while i < n:
        ch = goal[i]
        if quote:
            cur.append(ch)
            if ch == quote and (i == 0 or goal[i - 1] != "\\"):
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            cur.append(ch)
            i += 1
            continue
        if ch == ";":
            seg = "".join(cur).strip()
            if seg:
                out.append(seg)
            cur = []
            i += 1
            continue
        # Match `, then ` or ` then ` or ` and then `
        m = re.match(r"(?:,\s*|\s+and\s+|\s+)then\s+", goal[i:], re.I)
        if m:
            seg = "".join(cur).strip()
            if seg:
                out.append(seg)
            cur = []
            i += m.end()
            continue
        cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        out.append(tail)
    return out


def _unquote(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        return s[1:-1]
    return s


def parse_tier0_clause(clause: str) -> list[dict] | None:
    """Parse one deterministic imperative clause into 1+ actions, or None if open-ended."""
    c = clause.strip()
    if not c:
        return None

    # wait <N>s | wait <N>ms | wait for "<name>" | wait idle
    m = re.fullmatch(r"wait\s+(\d+(?:\.\d+)?)\s*(ms|s|sec|secs|seconds?)?", c, re.I)
    if m:
        val = float(m.group(1))
        unit = (m.group(2) or "s").lower()
        secs = val / 1000.0 if unit == "ms" else val
        return [{"action": "wait", "seconds": min(30.0, max(0.01, secs))}]

    m = re.fullmatch(r"wait\s+(?:for\s+)?([\"'].+?[\"']|\S.*)", c, re.I)
    if m and not c.lower().startswith("wait idle"):
        return [{"action": "wait", "name": _unquote(m.group(1)), "timeout": 5.0}]

    if re.fullmatch(r"wait\s+idle", c, re.I):
        return [{"action": "wait", "idle": True, "timeout": 5.0}]

    # focus <window> / switch to <window>
    m = re.fullmatch(r"(?:focus|switch\s+to|activate)\s+(.+)", c, re.I)
    if m:
        return [{"action": "focus", "window": _unquote(m.group(1))}]

    # scroll up|down [N] [at X Y]
    m = re.fullmatch(r"scroll\s+(up|down)(?:\s+(\d+))?(?:\s+(?:at\s+)?(\d+)[\s,]+(\d+))?", c, re.I)
    if m:
        direction = m.group(1).lower()
        n = int(m.group(2) or 3)
        notches = -n if direction == "up" else n
        act: dict = {"action": "scroll", "notches": notches}
        if m.group(3) and m.group(4):
            act["x"] = int(m.group(3))
            act["y"] = int(m.group(4))
        return [act]

    # click / double click / right click coords, ref, or name
    m = re.fullmatch(r"(double[- ]click|right[- ]click|click)\s+(?:at\s+)?(\d+)[\s,]+(\d+)", c, re.I)
    if m:
        verb = m.group(1).lower()
        return [{
            "action": "double_click" if "double" in verb else ("right_click" if "right" in verb else "click"),
            "x": int(m.group(2)),
            "y": int(m.group(3)),
            "button": "right" if "right" in verb else "left",
            "double": "double" in verb,
        }]

    m = re.fullmatch(r"(double[- ]click|right[- ]click|click)\s+(?:ref\s+#?|#)?\[?(\d+)\]?", c, re.I)
    if m:
        verb = m.group(1).lower()
        return [{
            "action": "double_click" if "double" in verb else ("right_click" if "right" in verb else "click"),
            "ref": int(m.group(2)),
            "button": "right" if "right" in verb else "left",
            "double": "double" in verb,
        }]

    m = re.fullmatch(r"(double[- ]click|right[- ]click|click)\s+(?:on\s+)?(.+)", c, re.I)
    if m:
        verb = m.group(1).lower()
        raw_t = m.group(2).strip()
        is_quoted = len(raw_t) >= 2 and raw_t[0] == raw_t[-1] and raw_t[0] in ('"', "'")
        target = _unquote(raw_t)
        if target and (is_quoted or (len(target.split()) <= 5 and not re.search(r"\b(?:so\s+the|so\s+that|for\s+the|to\s+open)\b", target, re.I))):
            return [{
                "action": "double_click" if "double" in verb else ("right_click" if "right" in verb else "click"),
                "name": target,
                "button": "right" if "right" in verb else "left",
                "double": "double" in verb,
            }]

    # type "<text>" [into "<field>"] [and press Return|Enter]
    m = re.fullmatch(
        r"type\s+(\"[^\"]*\"|'[^']*'|.+?)(?:\s+(?:into|in)\s+(\"[^\"]+\"|'[^']+'|\S+))?(?:\s+and\s+(?:press\s+)?(enter|return))?$",
        c,
        re.I,
    )
    if m:
        text = _unquote(m.group(1))
        into = _unquote(m.group(2)) if m.group(2) else ""
        enter = bool(m.group(3))
        actions: list[dict] = []
        if into:
            actions.append({"action": "click", "name": into})
        actions.append({"action": "type", "text": text, **({"into": into} if into else {})})
        if enter:
            actions.append({"action": "key", "combo": "Return"})
        return actions

    # press <key> / key <combo>
    m = re.fullmatch(r"(?:press|key|hotkey)\s+(\S+)", c, re.I)
    if m:
        return [{"action": "key", "combo": _unquote(m.group(1))}]

    # read [window] / shot [path]
    m = re.fullmatch(r"read(?:\s+(.+))?", c, re.I)
    if m:
        return [{"action": "read", "window": _unquote(m.group(1)) if m.group(1) else ""}]

    m = re.fullmatch(r"(?:shot|screenshot)(?:\s+(.+))?", c, re.I)
    if m:
        return [{"action": "shot", "out_path": _unquote(m.group(1)) if m.group(1) else ""}]

    return None


def parse_tier0(goal: str) -> list[dict] | None:
    """Parse a full goal deterministically in <1ms; return None if VLM reasoning is needed."""
    if re.search(r"\b(return\s+done|verify\s+|once\s+|submit\s*:|with\s+submit)\b", goal or "", re.I):
        return None
    clauses = _split_clauses(goal)
    if not clauses:
        return None
    plan: list[dict] = []
    for cl in clauses:
        parsed = parse_tier0_clause(cl)
        if not parsed:
            return None
        plan.extend(parsed)
    return plan


# ---------- Generic OpenAI-Compatible VLM Client ----------

_VISUAL_CANVAS_RE = re.compile(
    r"\b(pinta|gimp|inkscape|krita|blender|paint|draw|canvas|pdf|signed|chess|lichess|desmos|graph|"
    r"maps|openstreetmap|2048|figma|excalidraw)\b",
    re.I,
)


def should_use_vision(
    state: dict,
    ax_items: list[dict],
    vision_mode: str = "auto",
    force_vision: bool = False,
) -> bool:
    """AX-first routing: skip vision encoder when rich AX tree suffices for non-canvas windows."""
    mode = (vision_mode or "auto").strip().lower()
    if mode == "never":
        return False
    if mode == "always" or force_vision:
        return True
    win_title, win_app, win_url = _active_window_info(state)
    hay = f"{win_title} {win_app} {win_url}"
    if _VISUAL_CANVAS_RE.search(hay):
        return True
    rich_count = sum(1 for it in (ax_items or []) if (it.get("name") or "").strip() and it.get("cx") is not None)
    return rich_count < 4


def parse_vlm_actions(parsed: dict, max_batch: int = 6) -> tuple[list[dict], str]:
    """Accept either single `{"action": ...}` or multi-action `{"actions": [...], "memo": ...}`."""
    memo = str(parsed.get("memo") or "").strip()
    vlm_ms = parsed.get("_vlm_ms")
    raw_list = parsed.get("actions")
    if isinstance(raw_list, list) and raw_list:
        acts = [dict(a) for a in raw_list[: max(1, max_batch)] if isinstance(a, dict) and a.get("action")]
        if acts:
            if memo and not acts[0].get("memo"):
                acts[0]["memo"] = memo
            if vlm_ms is not None:
                acts[0]["_vlm_ms"] = vlm_ms
            return acts, memo
    if parsed.get("action"):
        return [dict(parsed)], memo
    return [], memo


_VLM_SYSTEM_PROMPT = """You are a fast, fluid Wayland desktop automation controller.
Given the user goal, screen dimensions (screen.w x screen.h pixels), current window state, compact accessibility elements (with [ref] and center x,y),
and an optional screenshot (omitted in fast ax_mode='text_only'), output ONLY valid JSON describing either ONE action OR a fluid micro-batch of up to 6 sequential actions:
- Single: {"action": "click", "ref": 4}
- Micro-batch (PREFERRED whenever 2-6 predictable steps can run back-to-back continuously!):
  {"actions": [{"action": "drag", "x1": 420, "y1": 500, "x2": 720, "y2": 500, "steps": 10}, {"action": "drag", "x1": 420, "y1": 500, "x2": 420, "y2": 300, "steps": 10}], "memo": "drawing base"}
Allowed action objects:
- {"action": "click", "ref": 4} or {"action": "click", "x": 640, "y": 400, "button": "left", "double": false}
- {"action": "drag", "x1": 300, "y1": 300, "x2": 500, "y2": 400, "steps": 10}
- {"action": "type", "text": "hello", "into": "Search", "enter": false} or {"action": "type", "text": "hello", "x": 500, "y": 300, "enter": true}
- {"action": "key", "combo": "Return"} ("ctrl+s", "ctrl+a", "Left", "Right", "Up", "Down", "Tab", "Escape")
- {"action": "scroll", "direction": "down", "notches": 5, "x": 640, "y": 400}
- {"action": "focus", "window": "AppName"}
- {"action": "annotate", "text": "short note", "box": [100, 120, 240, 48], "point": [220, 144], "ttl": 5}
- {"action": "wait", "seconds": 0.5}
- {"action": "need_vision"} (only when ax_mode='text_only' and you need a screenshot to see pixels)
- {"action": "done", "summary": "brief concrete result with extracted values or saved file path"}
- {"action": "refuse", "reason": "why unsafe or impossible"}
Chain predictable actions into "actions": [...] (e.g. drawing multiple strokes, filling multiple form fields/equations, moving 5 arrow keys, clicking+typing+saving) so motion is continuous!
MODAL & DIALOG DISCIPLINE: If ANY blocking modal, popup, tip dialog, cookie consent wall, or donation overlay is open (e.g. LibreOffice "Tip of the Day", Pinta "New Image", Wikipedia donation/reminder popup), dismiss or confirm it FIRST (click its OK / Close / x / Accept button directly, or press Return/Escape — NEVER call focus on the main window behind the dialog first!). On Wikipedia donation banners, click the x/Close icon — NEVER click "Maybe later" (which opens a second reminder modal).
ACCURACY: For calculators (e.g. omacalc), prefer typing the expression via keyboard (`{"action":"type","text":"2026*12","enter":true}` or `{"action":"key","combo":"Escape"}` to clear first) and verify the exact sign and digits displayed before calling done. For drawing/editing apps (e.g. Pinta, Calc), confirm any startup dialog first, actually draw strokes or type cells visibly on the canvas/sheet, and verify before calling done.
NEVER append a {"action": "wait"} after scroll or click unless waiting for a slow page navigation — scroll/click already settles automatically.
For reading/research/browsing goals, inspect 2-4 screenfuls and as soon as you see the requested facts (or reach the end of the page) with NO blocking modals open, IMMEDIATELY return {"action": "done", "summary": "<concise 1-2 sentence factual answer <= 180 chars>"}.
You may attach "memo": "fact to remember" (persists in history across tabs/steps).
Never repeat the exact same action/coordinates if the previous step had no visible effect.
Coordinates x,y are in screen.w x screen.h logical pixel space even if the image is downscaled. Return ONLY valid JSON."""

_DONE_VERIFY_PROMPT = """You are a strict visual QA verifier for a Wayland desktop automation agent.
Inspect the LIVE screenshot carefully against the user's goal and the agent's claimed summary.
Return ONLY strict JSON: {"verified": true} OR {"verified": false, "issue": "<specific visible defect <= 120 chars>"}.
Set "verified": false if ANY of these are visibly true in the screenshot:
1. A blocking modal, dialog, tip window, or popup is still open over the workspace (e.g. "Tip of the Day", "New Image", "How would you like to be reminded?", cookie consent overlay).
2. A calculator or numeric result has the WRONG sign or WRONG value compared to the goal (e.g. negative when positive was requested, or wrong answer).
3. A drawing/sketch/typing/search goal was NOT actually completed visibly on screen (e.g. blank canvas with no strokes drawn, dialog never confirmed, target search never executed).
Otherwise set "verified": true. Return ONLY valid JSON."""

_MACRO_PLAN_SYSTEM_PROMPT = """You are a fast symbolic macro-planner for a 2-tier Wayland desktop agent.
A separate ultra-fast vision grounder executes every `click_target` step in parallel across all tiles, while `type`/`key`/`scroll` execute immediately with zero VLM delay.
Given the user goal, current window state, and initial screenshot, emit ONE concise JSON plan `{"steps": [...]}` (2 to 8 steps max):
Allowed symbolic steps:
- {"action": "click_target", "target": "<short unambiguous visual target description>"}
- {"action": "type", "text": "<text>", "submit": true}  (optional "target": "<input box description>" to click first!)
- {"action": "key", "combo": "Return"}  ("Escape", "Tab", "ctrl+a", "ctrl+s", etc.)
- {"action": "scroll", "direction": "down", "notches": 5}
- {"action": "done", "summary": "<concise expected result <= 160 chars>"}
- {"action": "refuse", "reason": "<why unsafe or impossible>"}
Rules:
1. MODAL DISCIPLINE: If a blocking dialog/popup/tip/banner is visible right now (e.g. LibreOffice "Tip of the Day", Pinta "New Image", Wikipedia donation banner, cookie wall), make step 1 dismiss/confirm it (`click_target` on OK/Close/x — NEVER "Maybe later"!).
2. CALCULATOR / TERMINAL: For calculators (e.g. omacalc), emit `{"action":"key","combo":"Escape"}` then `{"action":"type","text":"<expr>","submit":true}` then `{"action":"done",...}`. For terminals (`foot`), emit `{"action":"type","text":"<cmd>","submit":true}` then `{"action":"done",...}`.
3. SEARCH / BROWSE: Emit `click_target` on search input -> `type` query with `submit:true` -> `scroll` down (or `click_target` first result -> `scroll`) -> `done`.
4. DESMOS: Click expression box 1 -> `type` equation 1 with `submit:true` -> `type` equation 2 with `submit:true` -> `done`.
5. Keep target descriptions crisp and visual (e.g. "Wikipedia search input box", "first trending repository link", "OK button on Tip of the Day").
Return ONLY valid JSON."""

_MACRO_ALLOWED_ACTIONS: frozenset[str] = frozenset({
    "click_target", "click", "double_click", "right_click",
    "type", "key", "scroll", "drag", "focus", "wait", "done", "refuse",
})


def parse_macro_plan(parsed: dict, max_items: int = 8) -> list[dict] | None:
    """Extract a validated symbolic `steps` list from a macro-plan response, or None if direct action."""
    if not isinstance(parsed, dict):
        return None
    raw_steps = parsed.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        return None
    out: list[dict] = []
    for item in raw_steps[: max(1, int(max_items))]:
        if not isinstance(item, dict):
            continue
        act = str(item.get("action") or "").strip().lower()
        if act not in _MACRO_ALLOWED_ACTIONS:
            continue
        norm = dict(item)
        norm["action"] = act
        if act == "scroll" and "dy" in norm and "notches" not in norm:
            try:
                dy = float(norm["dy"])
                norm["direction"] = "down" if dy >= 0 else "up"
                norm["notches"] = max(2, min(10, int(round(abs(dy) / 90.0))))
            except Exception:
                norm["notches"] = 4
        out.append(norm)
    return out or None


def extract_json_object(raw: str) -> dict | None:
    txt = (raw or "").strip()
    if "<think>" in txt:
        txt = re.sub(r"<think>.*?</think>", "", txt, flags=re.S).strip()
    if txt.startswith("</think>"):
        txt = txt[len("</think>") :].strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt)
    try:
        obj = json.loads(txt)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    m = re.search(r"\{.*\}", txt, re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            return obj if isinstance(obj, dict) else None
        except Exception:
            pass
        # A complete object followed by junk, such as the stray "}" some models append
        try:
            return json.JSONDecoder().raw_decode(m.group(0))[0]
        except Exception:
            pass
    # Salvage truncated `{"actions": [{...}, {...}, ...` when VLM hits max_tokens mid-batch or mid-memo
    if '"actions"' in txt:
        m_arr = re.search(r'"actions"\s*:\s*\[', txt)
        if m_arr:
            rest = txt[m_arr.end():]
            salvaged_acts: list[dict] = []
            dec = json.JSONDecoder()
            pos = 0
            while pos < len(rest):
                while pos < len(rest) and rest[pos] in " \t\r\n,":
                    pos += 1
                if pos >= len(rest) or rest[pos] != "{":
                    break
                try:
                    obj, end_idx = dec.raw_decode(rest, pos)
                    if isinstance(obj, dict) and obj.get("action"):
                        salvaged_acts.append(obj)
                    pos = end_idx
                except Exception:
                    break
            if salvaged_acts:
                return {"actions": salvaged_acts}
    # Salvage truncated `{"action": "done", "summary": "...` when VLM hits max_tokens mid-summary
    if re.search(r'"action"\s*:\s*"done"', txt):
        ms = re.search(r'"summary"\s*:\s*"((?:\\.|[^"\\])*)', txt, re.S)
        summary = ms.group(1).replace('\\"', '"').replace("\\n", " ").strip() if ms else "Completed"
        return {"action": "done", "summary": summary[:240] or "Completed"}
    return None


class OpenAIVLMClient:
    """Provider-agnostic OpenAI Chat Completions vision client (stdlib urllib only)."""

    def __init__(self, config: VLMConfig) -> None:
        self.config = config

    def next_action(
        self,
        goal: str,
        step_index: int,
        state: dict,
        ax_items: list[dict],
        history: list[dict],
        image_path: str = "",
        page_text: str = "",
        max_steps: int = 12,
        hint: str = "",
    ) -> dict:
        if not self.config.configured:
            raise RuntimeError(
                "VLM endpoint not configured. Set OMA_USE_VLM_URL + OMA_USE_VLM_MODEL "
                "(or ~/.config/oma-use/config.toml [vlm])."
            )
        base = self.config.base_url.rstrip("/")
        url = base if base.endswith("/chat/completions") else (base + "/chat/completions" if base.endswith("/v1") else base + "/v1/chat/completions")

        compact_wins = [
            {"id": w.get("id"), "class": w.get("class") or w.get("app_id"), "title": (w.get("title") or "")[:80], "focused": w.get("focused")}
            for w in (state.get("windows") or [])[:12]
        ]
        compact_ax = [
            {"ref": it.get("ref"), "role": it.get("role"), "name": (it.get("name") or "")[:60], "cx": it.get("cx"), "cy": it.get("cy")}
            for it in (ax_items or [])[:60]
        ]
        mons = state.get("monitors") or []
        active_mon = next((m for m in mons if m.get("focused")), mons[0] if mons else {})
        scr_w = int(active_mon.get("width") or 1280)
        scr_h = int(active_mon.get("height") or 720)
        compact_hist = []
        for h in history[-8:]:
            r = h.get("result") or {}
            entry: dict = {"step": h.get("step"), "action": h.get("action"), "ok": r.get("ok")}
            if r.get("error"):
                entry["error"] = r.get("error")
            if r.get("status"):
                entry["status"] = r.get("status")
            compact_hist.append(entry)
        has_img = bool(image_path and os.path.isfile(image_path))
        user_payload: dict = {
            "goal": goal,
            "step": step_index,
            "max_steps": int(max_steps),
            "ax_mode": "vision" if has_img else "text_only",
            "screen": {"w": scr_w, "h": scr_h},
            "windows": compact_wins,
            "ax": compact_ax,
            "history": compact_hist,
        }
        if hint:
            user_payload["hint"] = hint
        if page_text and not has_img:
            user_payload["text"] = page_text
        user_text = json.dumps(user_payload)

        content: list[dict] = []
        if has_img:
            with open(image_path, "rb") as fh:
                b64 = base64.b64encode(fh.read()).decode("ascii")
            mime = "image/jpeg" if image_path.lower().endswith((".jpg", ".jpeg")) else "image/png"
            content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
        content.append({"type": "text", "text": user_text})

        body: dict = {
            "model": self.config.model,
            "temperature": 0.0,
            "max_tokens": self.config.max_tokens,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _VLM_SYSTEM_PROMPT},
                {"role": "user", "content": content},
            ],
        }
        if self.config.reasoning_effort:
            body["reasoning_effort"] = self.config.reasoning_effort
        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"

        t0 = time.monotonic()
        raw = None
        last_exc: Exception | None = None
        for attempt in range(2):
            req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.config.timeout_s) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                last_exc = exc
                if exc.code == 400 and ("reasoning_effort" in body or "response_format" in body) and attempt == 0:
                    body.pop("reasoning_effort", None)
                    body.pop("response_format", None)
                    continue
                if exc.code in (429, 502, 503, 504) and attempt == 0:
                    time.sleep(0.5)
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionResetError, OSError) as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.5)
                    continue
                raise
        if raw is None:
            assert last_exc is not None
            raise last_exc
        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
        msg = ((raw.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        parsed = extract_json_object(msg)
        if not parsed:
            raise RuntimeError(f"VLM returned non-JSON action: {msg[:200]!r}")
        parsed["_vlm_ms"] = latency_ms
        return parsed

    def verify_done(self, goal: str, summary: str, image_path: str, state: dict) -> dict:
        """Strictly verify a claimed `done` against the current live screenshot (catches stuck modals & wrong values)."""
        if not self.config.configured or not image_path or not os.path.isfile(image_path):
            return {"verified": True, "issue": "", "_verify_ms": 0.0}
        base = self.config.base_url.rstrip("/")
        url = base if base.endswith("/chat/completions") else (base + "/chat/completions" if base.endswith("/v1") else base + "/v1/chat/completions")
        with open(image_path, "rb") as fh:
            b64 = base64.b64encode(fh.read()).decode("ascii")
        mime = "image/jpeg" if image_path.lower().endswith((".jpg", ".jpeg")) else "image/png"
        wins = [(w.get("title") or w.get("class") or "")[:60] for w in (state.get("windows") or [])[:6]]
        body: dict = {
            "model": self.config.model,
            "temperature": 0.0,
            "max_tokens": 96,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _DONE_VERIFY_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                        {"type": "text", "text": json.dumps({"goal": goal, "claimed_summary": summary, "windows": wins})},
                    ],
                },
            ],
        }
        if self.config.reasoning_effort:
            body["reasoning_effort"] = self.config.reasoning_effort
        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        t0 = time.monotonic()
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=min(self.config.timeout_s, 10.0)) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except Exception:
            return {"verified": True, "issue": "", "_verify_ms": round((time.monotonic() - t0) * 1000.0, 2)}
        ms = round((time.monotonic() - t0) * 1000.0, 2)
        msg = ((raw.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        parsed = extract_json_object(msg)
        if not isinstance(parsed, dict) or "verified" not in parsed:
            return {"verified": True, "issue": "", "_verify_ms": ms}
        return {
            "verified": bool(parsed.get("verified")),
            "issue": str(parsed.get("issue") or "").strip()[:160],
            "_verify_ms": ms,
        }

    def plan_macro(
        self,
        goal: str,
        state: dict,
        ax_items: list[dict] | None = None,
        image_path: str = "",
        max_steps: int = 8,
        hint: str = "",
    ) -> dict:
        """Emit a short symbolic multi-step plan once so batched Reflex executes every click in parallel."""
        if not self.config.configured:
            raise RuntimeError("VLM endpoint not configured for macro planning.")
        base = self.config.base_url.rstrip("/")
        url = base if base.endswith("/chat/completions") else (base + "/chat/completions" if base.endswith("/v1") else base + "/v1/chat/completions")
        compact_wins = [
            {"id": w.get("id"), "class": w.get("class") or w.get("app_id"), "title": (w.get("title") or "")[:80], "focused": w.get("focused")}
            for w in (state.get("windows") or [])[:8]
        ]
        payload: dict = {
            "goal": goal,
            "max_steps": int(max_steps),
            "windows": compact_wins,
        }
        if hint:
            payload["hint"] = hint
        if ax_items:
            payload["ax_sample"] = [
                {"role": it.get("role"), "name": (it.get("name") or "")[:50]}
                for it in ax_items[:20]
                if (it.get("name") or "").strip()
            ]
        content: list[dict] = []
        if image_path and os.path.isfile(image_path):
            with open(image_path, "rb") as fh:
                b64 = base64.b64encode(fh.read()).decode("ascii")
            mime = "image/jpeg" if image_path.lower().endswith((".jpg", ".jpeg")) else "image/png"
            content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
        content.append({"type": "text", "text": json.dumps(payload)})
        body: dict = {
            "model": self.config.model,
            "temperature": 0.0,
            "max_tokens": min(320, max(192, int(self.config.max_tokens))),
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _MACRO_PLAN_SYSTEM_PROMPT},
                {"role": "user", "content": content},
            ],
        }
        if self.config.reasoning_effort:
            body["reasoning_effort"] = self.config.reasoning_effort
        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"

        t0 = time.monotonic()
        raw = None
        last_exc: Exception | None = None
        for attempt in range(2):
            req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.config.timeout_s) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                last_exc = exc
                if exc.code == 400 and ("reasoning_effort" in body or "response_format" in body) and attempt == 0:
                    body.pop("reasoning_effort", None)
                    body.pop("response_format", None)
                    continue
                if exc.code in (429, 502, 503, 504) and attempt == 0:
                    time.sleep(0.4)
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionResetError, OSError) as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.4)
                    continue
                raise
        if raw is None:
            assert last_exc is not None
            raise last_exc
        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
        msg = ((raw.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        parsed = extract_json_object(msg)
        if not parsed:
            raise RuntimeError(f"Macro planner returned non-JSON: {msg[:180]!r}")
        parsed["_vlm_ms"] = latency_ms
        return parsed


_REFLEX_SYSTEM_PROMPT = 'Return ONLY valid JSON {"x":int,"y":int} in 0-1000 normalized screen coordinates.'
_REFLEX_GOAL_RE = re.compile(r"^(?:click|tap|press|select|hit|choose)\s+.+", re.I)
_MULTI_STEP_HINT_RE = re.compile(
    r"\b(?:then|and\s+then|after\s+that|extract|summarize|compare|fill|draw|sign|verify|type|search|find|check|navigate|browse)\b|;",
    re.I,
)


def is_reflex_goal(goal: str) -> bool:
    """Return True when a goal is a direct visual click/grounding reflex suitable for the fast Reflex tier."""
    g = " ".join((goal or "").split()).strip()
    if not g or len(g) > 120:
        return False
    if _MULTI_STEP_HINT_RE.search(g):
        return False
    return bool(_REFLEX_GOAL_RE.match(g))


class ReflexGrounderClient:
    """Ultra-fast provider-agnostic GUI Reflex grounder (`0-1000` normalized coords -> logical screen pixels).

    Uses persistent HTTP/1.1 keep-alive connections (`http.client`) to eliminate TCP handshake overhead
    and returns compact `{"action": "click", "x": px, "y": py}` dicts with zero verbose thoughts.
    """

    def __init__(self, config: VLMConfig) -> None:
        self.config = config
        self._local = threading.local()

    def _endpoint_parts(self) -> tuple[str, str, int, str]:
        import urllib.parse
        base = self.config.reflex_url.rstrip("/")
        url = base if base.endswith("/chat/completions") else (base + "/chat/completions" if base.endswith("/v1") else base + "/v1/chat/completions")
        parsed = urllib.parse.urlparse(url)
        scheme = (parsed.scheme or "http").lower()
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/v1/chat/completions"
        if parsed.query:
            path += "?" + parsed.query
        return scheme, host, port, path

    def _get_conn(self, scheme: str, host: str, port: int):
        import http.client
        conn = getattr(self._local, "conn", None)
        key = getattr(self._local, "key", None)
        if conn is not None and key == (scheme, host, port):
            return conn
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        conn = (
            http.client.HTTPSConnection(host, port, timeout=self.config.timeout_s)
            if scheme == "https"
            else http.client.HTTPConnection(host, port, timeout=self.config.timeout_s)
        )
        self._local.conn = conn
        self._local.key = (scheme, host, port)
        return conn

    def ground_click(self, goal: str, image_path: str, scr_w: int, scr_h: int) -> dict:
        """Ground a target from a JPEG/PNG screenshot to logical pixel coordinates `(x, y)`."""
        if not self.config.reflex_configured:
            raise RuntimeError("Reflex grounder not configured (set [vlm].reflex_url and [vlm].reflex_model)")
        with open(image_path, "rb") as fh:
            b64 = base64.b64encode(fh.read()).decode("ascii")
        mime = "image/jpeg" if image_path.lower().endswith((".jpg", ".jpeg")) else "image/png"
        body: dict = {
            "model": self.config.reflex_model,
            "temperature": 0.0,
            "max_tokens": self.config.reflex_max_tokens,
            "messages": [
                {"role": "system", "content": _REFLEX_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                        {"type": "text", "text": goal},
                    ],
                },
            ],
        }
        payload = json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json", "Connection": "keep-alive"}
        if self.config.reflex_api_key:
            headers["Authorization"] = f"Bearer {self.config.reflex_api_key}"

        scheme, host, port, path = self._endpoint_parts()
        t0 = time.monotonic()
        raw = None
        last_exc: Exception | None = None
        for attempt in range(2):
            conn = self._get_conn(scheme, host, port)
            try:
                conn.request("POST", path, body=payload, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
                if resp.status >= 400:
                    raise RuntimeError(f"HTTP {resp.status}: {data[:200]!r}")
                raw = json.loads(data.decode("utf-8"))
                break
            except Exception as exc:
                last_exc = exc
                try:
                    conn.close()
                except Exception:
                    pass
                self._local.conn = None
                if attempt == 0:
                    continue
                raise
        if raw is None:
            assert last_exc is not None
            raise last_exc
        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
        msg = ((raw.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        parsed = extract_json_object(msg)
        if not parsed:
            raise RuntimeError(f"Reflex returned non-JSON: {msg[:160]!r}")
        if parsed.get("action"):
            parsed["_vlm_ms"] = latency_ms
            parsed["_tier"] = "reflex"
            return parsed
        if parsed.get("x") is None or parsed.get("y") is None:
            raise RuntimeError(f"Reflex missing x/y coordinates: {parsed!r}")
        nx = max(0.0, min(1000.0, float(parsed["x"])))
        ny = max(0.0, min(1000.0, float(parsed["y"])))
        px = int(round(nx * max(1, int(scr_w)) / 1000.0))
        py = int(round(ny * max(1, int(scr_h)) / 1000.0))
        return {
            "action": "click",
            "x": px,
            "y": py,
            "norm": [round(nx, 1), round(ny, 1)],
            "_vlm_ms": latency_ms,
            "_tier": "reflex",
        }


_FAST_VISION_SYSTEM_PROMPT = (
    'Fast GUI controller. x,y are 0-1000 ints of target element. Output ONLY ONE short JSON object: '
    '{"action":"click_type","x":X,"y":Y,"text":"q","submit":true} | {"action":"click","x":X,"y":Y} | '
    '{"action":"scroll_click","id":ID} | {"action":"type","text":"q","submit":true} | '
    '{"action":"scroll","direction":"down","notches":5} | {"action":"key","combo":"Return"} | '
    '{"action":"wait","until":"change","seconds":15} | {"action":"done","summary":"<short result>"}. '
    'Dismiss blocking popups first. For visible on-screen elements listed in UI, use click with their exact (x,y). '
    'For off-screen elements listed in Offscreen ([ID]Name), use {"action":"scroll_click","id":ID} to smoothly wheel-scroll to that element and click it in ONE step instead of blind scrolling! '
    'On web pages, ALWAYS use click_type with the input box x,y to search or type (use bare type ONLY in focused terminals/calculators like foot or omacalc). '
    'Use wait (until:"change", seconds:5..60) when monitoring or waiting for a page/status/value to change (0 GPU cost while waiting). '
    'Check Visited history to avoid revisiting pages or looping. '
    'If you accidentally leave the intended website or hit a dead-end, use {"action":"key","combo":"alt+Left"} to go back. '
    'NEVER return done on an intermediate page — ONLY return done when the current page/window H1 or title clearly matches the final requested destination/goal; '
    'the moment that target page loads at the top, return done immediately without scrolling down (unless a specific lower section was requested).'
)

_FAST_VERIFY_SYSTEM_PROMPT = (
    'Visual QA verifier. Compare the screenshot against the user goal. '
    'Return {"verified":true} ONLY if the goal is visibly achieved on screen (correct target article/page/search results/section, calculation, or terminal output shown, and no blocking popup/error). '
    'Return {"verified":false,"issue":"<brief reason>"} if still on the starting/wrong page, search was not submitted, requested section/result is not reached, or a blocking popup/error covers the screen.'
)


def _is_blank_frame(image_path: str, min_stddev: float = 5.0) -> bool:
    """Fast deterministic blank/solid-color screen detector (crops outer Sway gap border so solid-blue loading windows are caught)."""
    try:
        from PIL import Image, ImageStat
        with Image.open(image_path) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            if w >= 64 and h >= 64:
                mx, my = int(w * 0.08), int(h * 0.08)
                rgb = rgb.crop((mx, my, w - mx, h - my))
            st = ImageStat.Stat(rgb)
            return max(st.stddev) < min_stddev
    except Exception:
        return False

_INTERACTIVE_GOAL_RE = re.compile(
    r"\b(search|type|plot|calculat|compute|run\s+|echo\s+|python|uname|click|open\s+|comment|repo|equation|desmos|omacalc|foot|terminal|article|section|topic|chapter|model|thread|link)\b",
    re.I,
)
_NATIVE_TYPE_APP_RE = re.compile(
    r"\b(omacalc|calculator|foot|alacritty|kitty|ghostty|gnome-calculator|qalculate|galculator)\b",
    re.I,
)


def _rescale_norm_action(act: dict, scr_w: int, scr_h: int) -> dict:
    """Convert 0-1000 normalized coordinates emitted by fast-vision VLMs into logical screen pixels."""
    out = dict(act)
    w = max(1, int(scr_w or 1280))
    h = max(1, int(scr_h or 720))
    # Support compact key alias `"key": "Return"` -> `"combo": "Return"`
    if out.get("action") == "key" and out.get("key") and not out.get("combo"):
        out["combo"] = str(out["key"])
    # Models sometimes wrap numbers in lists: "notches": [5], or "x": [500, 300] for the pair
    for k in ("notches", "seconds", "id", "tab"):
        if k in out:
            try:
                v = out[k][0] if isinstance(out[k], (list, tuple)) else out[k]
                out[k] = v if isinstance(v, (int, float)) and math.isfinite(v) else float(v) if k == "seconds" else int(float(v))
            except (TypeError, ValueError, IndexError, OverflowError):
                out.pop(k)
    for xk, yk in (("x", "y"), ("x1", "y1"), ("x2", "y2")):
        if isinstance(out.get(xk), (list, tuple)) and len(out[xk]) == 2 and out.get(yk) is None:
            out[xk], out[yk] = out[xk]
        if out.get(xk) is None and out.get(yk) is None:
            out.pop(xk, None)
            out.pop(yk, None)
            continue
        try:
            vx = out[xk][0] if isinstance(out[xk], (list, tuple)) else out[xk]
            vy = out[yk][0] if isinstance(out[yk], (list, tuple)) else out[yk]
            nx = max(0.0, min(1000.0, float(vx)))
            ny = max(0.0, min(1000.0, float(vy)))
            out[xk] = int(round(nx * w / 1000.0))
            out[yk] = int(round(ny * h / 1000.0))
        except (KeyError, TypeError, ValueError, IndexError):
            out.pop(xk, None)
            out.pop(yk, None)
            out["_bad_xy"] = True
    if isinstance(out.get("actions"), list):
        out["actions"] = [_rescale_norm_action(a, w, h) for a in out["actions"] if isinstance(a, dict)]
    return out


def _cdp_eval(target: str, js: str, timeout: float = 0.45):
    """Evaluate a JS expression in an isolated swarm slot's loopback Chromium CDP page (<6ms)."""
    if not re.match(r"^bg:factory-slot-\d+$", str(target or "").strip()):  # elsewhere the browser may be beside the app that is meant
        return None
    from oma_use_bg_cdp import session_port
    port = session_port(target[3:])
    if not port:
        return None
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=min(timeout, 0.25)) as resp:
            targets = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    page = next((t for t in (targets or []) if isinstance(t, dict) and t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
    if not page:
        return None
    import socket as _sock
    import struct as _struct
    import urllib.parse as _up
    parsed = _up.urlparse(str(page["webSocketDebuggerUrl"]))
    host = parsed.hostname or "127.0.0.1"
    if host not in ("127.0.0.1", "localhost", "::1"):
        return None
    ws_port = parsed.port or port
    path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    sock = None
    try:
        sock = _sock.create_connection((host, ws_port), timeout=timeout)
        sock.settimeout(timeout)
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\nHost: {host}:{ws_port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {ws_key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                return None
            buf += chunk
        rest = buf.split(b"\r\n\r\n", 1)[1]
        payload = json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {"expression": js, "returnByValue": True}}).encode("utf-8")
        mask = os.urandom(4)
        n = len(payload)
        hdr = bytearray([0x81])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(_struct.pack("!H", n))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(_struct.pack("!Q", n))
        hdr.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        sock.sendall(bytes(hdr) + masked)

        def _read_exact(cnt: int) -> bytes:
            nonlocal rest
            while len(rest) < cnt:
                chunk = sock.recv(65536)
                if not chunk:
                    raise EOFError
                rest += chunk
            out, rest = rest[:cnt], rest[cnt:]
            return out

        for _ in range(8):
            b0, b1 = _read_exact(2)
            ln = b1 & 0x7F
            if ln == 126:
                ln = _struct.unpack("!H", _read_exact(2))[0]
            elif ln == 127:
                ln = _struct.unpack("!Q", _read_exact(8))[0]
            frame = _read_exact(ln)
            if (b0 & 0x0F) != 1:
                continue
            msg = json.loads(frame.decode("utf-8"))
            if msg.get("id") == 1:
                return ((msg.get("result") or {}).get("result") or {}).get("value")
    except Exception:
        return None
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
    return None


def _window_origin(state: dict) -> tuple[float, float]:
    for w in (state.get("windows") or []):
        if w.get("focused") and isinstance(w.get("rect"), list) and len(w["rect"]) >= 2:
            return float(w["rect"][0] or 0), float(w["rect"][1] or 0)
    return 0.0, 0.0


def _cdp_page_map(target: str, state: dict, timeout: float = 0.45) -> dict:
    """Full-page interactive DOM map (on-screen + off-screen readable elements) via isolated loopback CDP (<6ms)."""
    js = r"""(() => {
      const vw = window.innerWidth || 1, vh = window.innerHeight || 1;
      const seen = new Set();
      const inputs = [], mainLinks = [], other = [], offscreenAll = [];
      let hasBigCanvas = false;
      for (const cv of document.querySelectorAll('canvas, iframe, embed, object')) {
        const cr = cv.getBoundingClientRect();
        if (cr.width >= 300 && cr.height >= 200) { hasBigCanvas = true; break; }
      }
      const els = document.querySelectorAll('input:not([type=hidden]), textarea, select, button, a[href], [role="button"], [role="link"]');
      let nextId = 1;
      for (const el of els) {
        if (el.closest('.mw-editsection, #vector-toc, .vector-toc, .navbox-styles, .navbox, .mw-collapsed, .reflist, .references, .authority-control, .catlinks, footer, #footer, .mw-footer, [hidden], [aria-hidden="true"]')) continue;
        if (el.offsetParent === null && getComputedStyle(el).position !== 'fixed') continue;
        const rects = el.getClientRects();
        if (!rects || rects.length === 0) continue;
        const r = rects[0];
        if (r.width < 8 || r.height < 8) continue;
        const st = getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') < 0.05) continue;
        const tag = el.tagName.toLowerCase();
        if (tag === 'a' && !el.innerText.trim() && !el.getAttribute('aria-label') && el.querySelector('img')) continue;
        let txt = (tag === 'input' || tag === 'textarea')
          ? (el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.name || 'Input')
          : (el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || '');
        txt = txt.replace(/\s+/g, ' ').trim();
        if (!txt || /^\[[\d\w]+\]$/.test(txt) || txt.length > 48) continue;
        const isExt = (tag === 'a' && !!el.hostname && el.hostname !== location.hostname);
        if (isExt) {
          txt = txt.slice(0, 42) + '[ext]';
        }
        const key = txt.toLowerCase();
        if (seen.has(key)) continue;
        seen.add(key);
        const cx = Math.round((r.left + r.right) / 2);
        const cy = Math.round((r.top + r.bottom) / 2);
        const inView = (cy >= 16 && cy <= vh - 16 && cx >= 8 && cx <= vw - 8);
        const isMain = !!el.closest('main, article, #mw-content-text, .athing, .titleline, #content');
        if (!isMain && tag !== 'input' && tag !== 'textarea' && tag !== 'button') continue;
        const role = (tag === 'input' && (el.type || '').toLowerCase() === 'password') ? 'password' : tag;
        if (inView) {
          const id = nextId++;
          el.setAttribute('data-oma-id', String(id));
          const item = {id, name: txt, role, in_view: true, cx, cy};
          if (tag === 'input' || tag === 'textarea' || tag === 'select') inputs.push(item);
          else if (isMain) mainLinks.push(item);
          else other.push(item);
        } else if (!isExt && r.right > 4 && r.left < vw - 4) {
          const id = nextId++;
          el.setAttribute('data-oma-id', String(id));
          const dy = Math.round(cy - vh / 2);
          offscreenAll.push({id, name: txt, role, dy});
        }
        if (inputs.length + mainLinks.length + other.length >= 220 && offscreenAll.length >= 600) break;
      }
      const items = [...inputs.slice(0, 10), ...mainLinks.slice(0, 145), ...other.slice(0, 15)].slice(0, 165);
      let offscreen = offscreenAll;
      if (offscreenAll.length > 90) {
        const head = offscreenAll.slice(0, 45);
        const tail = offscreenAll.slice(45);
        const stride = tail.length / 45.0;
        const sampled = [];
        for (let i = 0; i < 45; i++) {
          const idx = Math.min(tail.length - 1, Math.floor(i * stride));
          sampled.push(tail[idx]);
        }
        offscreen = [...head, ...sampled];
      }
      const h1 = (document.querySelector('h1')?.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 90);
      const scrollY = Math.round(window.scrollY || document.documentElement.scrollTop || 0);
      const maxScrollY = Math.max(0, Math.round((document.documentElement.scrollHeight || 0) - vh));
      const historyLen = Math.max(1, Number(window.history.length || 1));
      return {
        url: String(location.href || '').slice(0, 180),
        title: String(document.title || '').slice(0, 120),
        h1,
        scroll_y: scrollY,
        max_scroll_y: maxScrollY,
        history_len: historyLen,
        has_big_canvas: hasBigCanvas,
        items,
        offscreen,
      };
    })()"""
    val = _cdp_eval(target, js, timeout=timeout)
    if not isinstance(val, dict):
        return {}
    ox, oy = _window_origin(state)
    for it in (val.get("items") or []):
        if isinstance(it, dict):
            it["cx"] = int(round(float(it.get("cx", 0)) + ox))
            it["cy"] = int(round(float(it.get("cy", 0)) + oy))
    return val


def _cdp_locate_el(target: str, el_id: int) -> dict | None:
    """Return live viewport geometry of [data-oma-id=el_id] via loopback CDP (<4ms)."""
    js = (
        f"(() => {{"
        f"  const el = document.querySelector('[data-oma-id=\"{int(el_id)}\"]');"
        f"  if (!el) return null;"
        f"  if (el.offsetParent === null && getComputedStyle(el).position !== 'fixed') return null;"
        f"  const rects = el.getClientRects();"
        f"  if (!rects || !rects.length) return null;"
        f"  const r = rects[0];"
        f"  const vw = window.innerWidth || 1, vh = window.innerHeight || 1;"
        f"  const cx = Math.round((r.left + r.right) / 2);"
        f"  const cy = Math.round((r.top + r.bottom) / 2);"
        f"  const dy = Math.round(cy - vh / 2);"
        f"  const inView = (r.top >= 48 && r.bottom <= vh - 48 && r.left >= 4 && r.right <= vw - 4);"
        f"  const lbl = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('placeholder') || '').replace(/\\s+/g, ' ').trim().slice(0, 32);"
        f"  const sy = Math.round(window.scrollY || document.documentElement.scrollTop || 0);"
        f"  const maxSy = Math.max(0, Math.round((document.documentElement.scrollHeight || 0) - vh));"
        f"  return {{in_view: inView, rw: Math.round(r.width), rh: Math.round(r.height), vw, vh, cx, cy, dy, sy, max_sy: maxSy, label: lbl}};"
        f"}})()"
    )
    res = _cdp_eval(target, js, timeout=0.35)
    return res if isinstance(res, dict) else None


def _cdp_wheel_scroll_to_el(
    rpc_fn: Callable[[str, dict], dict],
    target: str,
    el_id: int,
    state: dict,
    smooth_cursor: bool = True,
    cancel_event: threading.Event | None = None,
) -> tuple[int | None, int | None, str, bool]:
    """Smoothly wheel-scroll via real Wayland input.scroll until [data-oma-id=el_id] is cleanly visible.

    Returns (screen_x, screen_y, label, did_scroll). Never teleports via JS scrollIntoView and never clicks
    blindly if the element cannot be scrolled into the visible viewport.
    """
    loc = _cdp_locate_el(target, el_id)
    if not isinstance(loc, dict) or int(loc.get("rw") or 0) < 6 or int(loc.get("rh") or 0) < 6:
        return None, None, "", False
    mons = state.get("monitors") or []
    amon = next((m for m in mons if m.get("focused")), mons[0] if mons else {})
    mid_x = int(amon.get("width") or loc.get("vw") or 1280) // 2
    mid_y = int(amon.get("height") or loc.get("vh") or 800) // 2
    px_per_notch = 80.0
    did_scroll = False
    for _ in range(5):
        if cancel_event is not None and cancel_event.is_set():
            return None, None, str(loc.get("label") or ""), did_scroll
        if loc.get("in_view"):
            break
        dy = int(loc.get("dy") or 0)
        if abs(dy) < 24:
            break
        notches = int(round(dy / max(25.0, px_per_notch)))
        if notches == 0:
            notches = 1 if dy > 0 else -1
        notches = max(-28, min(28, notches))
        dur = min(220.0, max(95.0, abs(notches) * 11.0))
        prev_sy = int(loc.get("sy") or 0)
        st_f = rpc_fn("state", {"target": target, "hud": False})
        fence = (st_f.get("fence") if st_f.get("ok") else state.get("fence")) or None
        rpc_fn(
            "input.scroll",
            {
                "target": target,
                "notches": notches,
                "x": mid_x,
                "y": mid_y,
                "smooth": bool(smooth_cursor),
                "duration_ms": dur,
                "fence": fence,
            },
        )
        did_scroll = True
        if cancel_event is not None:
            if cancel_event.wait(timeout=0.055):
                return None, None, str(loc.get("label") or ""), did_scroll
        else:
            time.sleep(0.055)
        loc2 = _cdp_locate_el(target, el_id)
        if not isinstance(loc2, dict):
            return None, None, str(loc.get("label") or ""), did_scroll
        delta_sy = int(loc2.get("sy") or 0) - prev_sy
        if abs(delta_sy) < 4:
            loc = loc2
            break
        px_per_notch = max(25.0, min(240.0, abs(delta_sy) / max(1, abs(notches))))
        loc = loc2
    if did_scroll:
        # Wait briefly until Chromium's smooth-scroll inertia stops coasting so the click lands dead-center
        prev_sy_wait = int(loc.get("sy") or 0)
        for _ in range(6):
            if cancel_event is not None:
                if cancel_event.wait(timeout=0.03):
                    return None, None, str(loc.get("label") or ""), did_scroll
            else:
                time.sleep(0.03)
            loc_w = _cdp_locate_el(target, el_id)
            if not isinstance(loc_w, dict):
                break
            cur_sy_wait = int(loc_w.get("sy") or 0)
            loc = loc_w
            if abs(cur_sy_wait - prev_sy_wait) <= 1:
                break
            prev_sy_wait = cur_sy_wait
    vw = int(loc.get("vw") or 1280)
    vh = int(loc.get("vh") or 800)
    cx = int(loc.get("cx") or -1)
    cy = int(loc.get("cy") or -1)
    lbl = str(loc.get("label") or "")
    if int(loc.get("rw") or 0) < 6 or int(loc.get("rh") or 0) < 6:
        return None, None, lbl, did_scroll
    if cx < 8 or cx > vw - 8 or cy < 16 or cy > vh - 16:
        return None, None, lbl, did_scroll
    ox, oy = _window_origin(state)
    return int(round(cx + ox)), int(round(cy + oy)), lbl, did_scroll


def _cdp_visible_ui(target: str, state: dict, timeout: float = 0.45) -> list[dict]:
    pm = _cdp_page_map(target, state, timeout=timeout)
    return list(pm.get("items") or []) if isinstance(pm, dict) else []


def _adaptive_vision_budget(cfg: VLMConfig, active_slots: int) -> tuple[int, int, int, int]:
    """Preserve readable vision resolution & full DOM hint coverage across 1-8+ slots.

    Empirically verified via 8-way A/B: shrinking tiles to 512px q65 degraded visual text reading
    (0/8 vs 7/8 at native 848-1024px), so keep crisp configured resolution + 85/90 hints; scale
    8+ slot throughput via multi-GPU `fast_vision_urls` pooling instead of blurring frames.
    """
    cfg_w = max(768, int(cfg.vision_max_width))
    cfg_q = max(68, min(95, int(cfg.jpeg_quality)))
    return cfg_w, cfg_q, 85, 90


class FastVisionClient:
    """GPU-batched fast vision action + verify_done client (persistent HTTP/1.1 keep-alive + multi-GPU pool)."""

    def __init__(self, config: VLMConfig, slot_index: int = 0) -> None:
        self.config = config
        self._local = threading.local()
        urls = list(config.fast_vision_urls) if config.fast_vision_urls else ([config.fast_vision_url] if config.fast_vision_url else [])
        urls = [u.strip().rstrip("/") for u in urls if u and u.strip()]
        if len(urls) > 1:
            rot = int(slot_index) % len(urls)
            urls = urls[rot:] + urls[:rot]
        self._urls: list[str] = urls or [""]

    @staticmethod
    def _parse_url_parts(base_url: str) -> tuple[str, str, int, str]:
        import urllib.parse
        base = base_url.rstrip("/")
        url = base if base.endswith("/chat/completions") else (base + "/chat/completions" if base.endswith("/v1") else base + "/v1/chat/completions")
        parsed = urllib.parse.urlparse(url)
        scheme = (parsed.scheme or "http").lower()
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/v1/chat/completions"
        if parsed.query:
            path += "?" + parsed.query
        return scheme, host, port, path

    def _endpoint_parts(self) -> tuple[str, str, int, str]:
        return self._parse_url_parts(self._urls[0])

    def _get_conn(self, scheme: str, host: str, port: int):
        import http.client
        conn = getattr(self._local, "conn", None)
        key = getattr(self._local, "key", None)
        if conn is not None and key == (scheme, host, port):
            return conn
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        conn = (
            http.client.HTTPSConnection(host, port, timeout=self.config.timeout_s)
            if scheme == "https"
            else http.client.HTTPConnection(host, port, timeout=self.config.timeout_s)
        )
        self._local.conn = conn
        self._local.key = (scheme, host, port)
        return conn

    def _post_chat(self, body: dict) -> tuple[dict, float]:
        payload = json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json", "Connection": "keep-alive"}
        if self.config.fast_vision_api_key:
            headers["Authorization"] = f"Bearer {self.config.fast_vision_api_key}"
        t0 = time.monotonic()
        last_exc: Exception | None = None
        url_seq = self._urls if len(self._urls) > 1 else [self._urls[0], self._urls[0]]
        for idx_u, base_u in enumerate(url_seq):
            scheme, host, port, path = self._parse_url_parts(base_u)
            conn = self._get_conn(scheme, host, port)
            try:
                conn.request("POST", path, body=payload, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
                if resp.status >= 400:
                    raise RuntimeError(f"HTTP {resp.status}: {data[:200]!r}")
                raw = json.loads(data.decode("utf-8"))
                return raw, round((time.monotonic() - t0) * 1000.0, 2)
            except Exception as exc:
                last_exc = exc
                try:
                    conn.close()
                except Exception:
                    pass
                self._local.conn = None
                if idx_u + 1 < len(url_seq):
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def next_action(
        self,
        goal: str,
        step_index: int,
        state: dict,
        history: list[dict],
        image_path: str,
        scr_w: int,
        scr_h: int,
        max_steps: int = 0,
        hint: str = "",
        ax_items: list[dict] | None = None,
        visited: list[str] | None = None,
        use_vision: bool = True,
        page_url: str = "",
        page_h1: str = "",
        offscreen_items: list[dict] | None = None,
        max_ui_hints: int = 85,
        max_offscreen_hints: int = 90,
    ) -> dict:
        win_title, win_app, _ = _active_window_info(state)
        recent = []
        for h in history[-6:]:
            a = h.get("action") or {}
            r = h.get("result") or {}
            lbl = str(a.get("_label") or "").strip()
            xy_s = ""
            if lbl:
                xy_s = f"({lbl})"
            elif a.get("x") is not None and a.get("y") is not None:
                nx = int(round(float(a["x"]) * 1000.0 / max(1, scr_w)))
                ny = int(round(float(a["y"]) * 1000.0 / max(1, scr_h)))
                xy_s = f"@({nx},{ny})"
            chg = "" if r.get("changed", True) else ":NO_CHANGE"
            arg = a.get("text") or a.get("combo") or a.get("direction") or (f"{a.get('seconds')}s" if a.get("action") == "wait" else "")
            recent.append(f"{a.get('action')}{xy_s}{(':' + str(arg)) if arg else ''}:{'ok' if r.get('ok') else 'err'}{chg}")
        step_s = f"Step: {step_index}/{max_steps}" if max_steps > 0 else f"Step: {step_index}"
        prompt_parts = [f"Goal: {goal}", step_s, f"App: {win_app} ({win_title[:64]})"]
        if page_url:
            prompt_parts.append(f"URL: {page_url[:120]}")
        if page_h1:
            prompt_parts.append(f"H1: {page_h1[:80]}")
        if visited:
            prompt_parts.append("Visited: " + " -> ".join(v[:32] for v in visited[-10:]))
        if ax_items:
            el_hints = []
            for it in ax_items:
                nm = " ".join(str(it.get("name") or "").split())[:30]
                if not nm or it.get("cx") is None or it.get("cy") is None:
                    continue
                nx = max(0, min(1000, int(round(float(it["cx"]) * 1000.0 / max(1, scr_w)))))
                ny = max(0, min(1000, int(round(float(it["cy"]) * 1000.0 / max(1, scr_h)))))
                el_hints.append(f"{nm}({nx},{ny})")
                if len(el_hints) >= max(20, int(max_ui_hints)):
                    break
            if el_hints:
                prompt_parts.append("UI: " + ", ".join(el_hints))
        if offscreen_items:
            off_hints = []
            for it in offscreen_items:
                nm = " ".join(str(it.get("name") or "").split())[:26]
                eid = it.get("id")
                if not nm or eid is None:
                    continue
                off_hints.append(f"[{int(eid)}]{nm}")
                if len(off_hints) >= max(20, int(max_offscreen_hints)):
                    break
            if off_hints:
                prompt_parts.append("Offscreen: " + ", ".join(off_hints))
        if recent:
            prompt_parts.append("Prev: " + "; ".join(recent))
        if hint:
            prompt_parts.append("Note: " + hint)
        text_prompt = " | ".join(prompt_parts)
        if use_vision and image_path and os.path.isfile(image_path):
            with open(image_path, "rb") as fh:
                b64 = base64.b64encode(fh.read()).decode("ascii")
            mime = "image/jpeg" if image_path.lower().endswith((".jpg", ".jpeg")) else "image/png"
            user_content: object = [
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                {"type": "text", "text": text_prompt},
            ]
        else:
            user_content = text_prompt
        body = {
            "model": self.config.fast_vision_model,
            "temperature": 0.0,
            "max_tokens": max(64, int(self.config.fast_vision_max_tokens)),
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _FAST_VISION_SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
        }
        if self.config.reasoning_effort:
            body["reasoning_effort"] = self.config.reasoning_effort
            if self.config.reasoning_effort == "none":
                body["chat_template_kwargs"] = {"enable_thinking": False}
        try:
            raw, latency_ms = self._post_chat(body)
        except Exception:
            body.pop("response_format", None)
            raw, latency_ms = self._post_chat(body)
        msg = ((raw.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        parsed = extract_json_object(msg)
        if not parsed:
            # One clean retry reminding strict JSON instead of crashing the whole job on stray prose
            retry_body = dict(body)
            retry_body["messages"] = list(body["messages"]) + [
                {"role": "assistant", "content": msg[:120]},
                {"role": "user", "content": "Output ONLY the valid JSON object starting with { and ending with }. No prose."},
            ]
            raw2, ms2 = self._post_chat(retry_body)
            latency_ms = round(latency_ms + ms2, 2)
            msg = ((raw2.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            parsed = extract_json_object(msg)
        if not parsed:
            raise RuntimeError(f"FastVision returned non-JSON: {msg[:180]!r}")
        rescaled = _rescale_norm_action(parsed, scr_w, scr_h)
        rescaled["_vlm_ms"] = latency_ms
        rescaled["_tier"] = "fast_vision"
        return rescaled

    def verify_done(self, goal: str, summary: str, image_path: str, state: dict, actions_done: int = 0) -> dict:
        if not image_path or not os.path.isfile(image_path):
            return {"verified": True, "issue": "", "_verify_ms": 0.0}
        if _is_blank_frame(image_path):
            return {"verified": False, "issue": "blank screen", "_verify_ms": 1.0}
        with open(image_path, "rb") as fh:
            b64 = base64.b64encode(fh.read()).decode("ascii")
        mime = "image/jpeg" if image_path.lower().endswith((".jpg", ".jpeg")) else "image/png"
        win_title_v, win_app_v, _ = _active_window_info(state)
        payload_obj: dict = {
            "goal": goal,
            "current_window_title": win_title_v[:120],
            "current_app": win_app_v[:40],
            "claimed_summary": summary,
        }
        if actions_done > 0:
            payload_obj["actions_completed"] = int(actions_done)
        body = {
            "model": self.config.fast_vision_model,
            "temperature": 0.0,
            "max_tokens": 128,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _FAST_VERIFY_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                        {"type": "text", "text": json.dumps(payload_obj)},
                    ],
                },
            ],
        }
        if self.config.reasoning_effort:
            body["reasoning_effort"] = self.config.reasoning_effort
            if self.config.reasoning_effort == "none":
                body["chat_template_kwargs"] = {"enable_thinking": False}
        try:
            raw, ms = self._post_chat(body)
        except Exception:
            return {"verified": True, "issue": "", "_verify_ms": 0.0}
        msg = ((raw.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        parsed = extract_json_object(msg)
        if not isinstance(parsed, dict):
            if re.search(r'"verified"\s*:\s*false', msg, re.I):
                return {"verified": False, "issue": msg.strip()[:140], "_verify_ms": ms}
            return {"verified": True, "issue": "", "_verify_ms": ms}
        ver = parsed.get("verified")
        if ver is None and "ok" in parsed:
            ver = parsed.get("ok")
        if ver is None:
            return {"verified": True, "issue": "", "_verify_ms": ms}
        return {
            "verified": bool(ver),
            "issue": str(parsed.get("issue") or parsed.get("reason") or "").strip()[:140],
            "_verify_ms": ms,
        }


# ---------- Fast-Loop Execution Engine ----------

def _ensure_bg_session(session: str) -> None:
    bg_bin = os.path.join(_BIN_DIR, "oma-use-bg")
    if not os.path.isfile(bg_bin):
        bg_bin = "oma-use-bg"
    proc = subprocess.run([bg_bin, "--session", session, "status"], capture_output=True, text=True, timeout=5.0)
    if proc.returncode != 0:
        subprocess.run([bg_bin, "--session", session, "start"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15.0)


def _match_ax_item(items: list[dict], ref: int | None = None, name: str = "") -> dict | None:
    if ref is not None:
        for it in items:
            if it.get("ref") == ref:
                return it
    if name:
        q = name.strip().lower()
        for it in items:
            if (it.get("name") or "").strip().lower() == q:
                return it
        for it in items:
            if q in (it.get("name") or "").strip().lower():
                return it
    return None


def _match_ax_at_point(items: list[dict], x: int, y: int) -> dict | None:
    best: dict | None = None
    best_area = float("inf")
    for it in items:
        box = it.get("box")
        if not (isinstance(box, (list, tuple)) and len(box) == 4):
            continue
        bx, by, bw, bh = box
        if bw <= 0 or bh <= 0:
            continue
        if bx <= x <= bx + bw and by <= y <= by + bh:
            area = bw * bh
            if area < best_area and (it.get("name") or it.get("role")):
                best = it
                best_area = area
    return best


def _active_window_info(state: dict) -> tuple[str, str, str]:
    for w in state.get("windows") or []:
        if w.get("focused"):
            return (
                str(w.get("title") or ""),
                str(w.get("class") or w.get("app_id") or ""),
                str(w.get("url") or ""),
            )
    return ("", "", "")


def _flatten_ax_text(res: dict | None, max_chars: int = 1200) -> str:
    if not isinstance(res, dict):
        return ""
    items = res.get("items") or res.get("lines") or []
    parts: list[str] = []
    total = 0
    for it in items:
        s = str(it.get("text") or it.get("name") or "") if isinstance(it, dict) else str(it or "")
        s = " ".join(s.split())
        if not s:
            continue
        parts.append(s)
        total += len(s) + 3
        if total >= max_chars:
            break
    return " | ".join(parts)[:max_chars]


def _active_window_title(state: dict) -> str:
    return _active_window_info(state)[0]


class StopBoundary(Exception):
    """The next action would press the control named by --stop-before."""

    def __init__(self, stop_before: str, hit: str) -> None:
        super().__init__(f"Stopped before {hit!r} (matched --stop-before={stop_before!r})")
        self.stop_before, self.hit = stop_before, hit


_PRESSABLE_ROLES = frozenset({"btn", "button", "link", "tab", "menu", "menuitem", "menu item", "item", "checkbox", "check", "chk_on", "chk_off", "radio", "toggle", "select", "option", "treeitem"})

_HOLDER_ROLES = frozenset({"panel", "frame", "window", "dialog", "alert", "filler", "scroll pane", "viewport", "tool bar", "menu bar", "page tab list", "list", "table", "document web", "form", "section", "grouping"})


def _stop_boundary_hit(stop_before: str, kind: str, action: dict, resolved_el: dict | None, ax_items: list[dict]) -> str | None:
    """The --stop-before control this action would press, by the action's own name for it or the app's."""
    pat = str(stop_before or "").strip()
    if not pat or kind not in ("click", "double_click", "right_click", "click_type", "type", "key"):
        return None
    from oma_use_cdp_live import _matches_stop_before

    labels = [str(action.get(k) or "") for k in ("name", "into", "_label", "target", "control")]
    aimed = action.get("ref") is not None or action.get("name") or action.get("into")
    if aimed:
        labels.append(str((resolved_el or {}).get("name") or ""))
    elif action.get("x") is not None and action.get("y") is not None:
        # An icon or a text inside a button is the smallest thing at a point, so every pressable one there counts
        x, y = int(action["x"]), int(action["y"])
        for it in ax_items:
            one = _match_ax_at_point([it], x, y)
            if one and str(one.get("role") or "").lower() in _PRESSABLE_ROLES:
                labels.append(str(one.get("name") or ""))
        least = _match_ax_at_point(ax_items, x, y) or {}
        if str(least.get("role") or "").lower() not in _HOLDER_ROLES:  # its empty part: nothing is pressed
            labels.append(str(least.get("name") or ""))
    elif kind == "type" or str(action.get("combo") or "").strip().lower() in ("return", "enter", "kp_enter", "space"):
        labels += [str(it.get("name") or "") for it in ax_items if it.get("focused")]
    return _matches_stop_before(pat, labels)


def execute_action(
    rpc_fn,
    target: str,
    action: dict,
    state: dict,
    ax_items: list[dict],
    guard: SafetyGuard,
    hud: bool = False,
    smooth_cursor: bool = True,
    cancel_event: threading.Event | None = None,
    page_url: str = "",
) -> dict:
    """Validate an action with SafetyGuard and execute through oma-used with DisplayFrameFence."""
    kind = str(action.get("action") or "").lower()
    fence = state.get("fence")
    win_title, win_app, win_url = _active_window_info(state)
    eff_url = win_url or str(page_url or "")
    stop_before = str(getattr(guard, "stop_before", "") or "").strip()

    if stop_before and kind in ("click", "double_click", "right_click", "click_type", "type", "key") and not (ax_items and action.get("ref") is not None):
        # The boundary is checked on what is there now, not on the older list the run holds. A ref only counts in its own list
        ax_items = rpc_fn("ax.tree", {"target": target}).get("items") or ax_items
    elif not ax_items and kind in ("click", "double_click", "right_click", "click_type") and action.get("x") is not None and not guard.confirm_irreversible:
        # A point picked from a picture says nothing about what it presses, and SafetyGuard has to know
        ax_items = rpc_fn("ax.tree", {"target": target}).get("items") or []

    resolved_el: dict | None = None
    if action.get("ref") is not None or action.get("name") or action.get("into"):
        resolved_el = _match_ax_item(
            ax_items,
            ref=action.get("ref"),
            name=str(action.get("name") or action.get("into") or ""),
        )
    elif kind in ("click", "double_click", "right_click", "click_type") and action.get("x") is not None and action.get("y") is not None:
        try:
            ax_x, ax_y = int(action["x"]), int(action["y"])
            resolved_el = _match_ax_at_point(ax_items, ax_x, ax_y)
            if resolved_el is None and ax_items:
                best_d, best_it = 52.0, None
                for it in ax_items:
                    if it.get("cx") is not None and it.get("cy") is not None:
                        d = math.hypot(float(it["cx"]) - ax_x, float(it["cy"]) - ax_y)
                        if d < best_d:
                            best_d, best_it = d, it
                resolved_el = best_it
        except Exception:
            resolved_el = None

    if stop_before:
        hit = _stop_boundary_hit(stop_before, kind, action, resolved_el, ax_items)
        if hit:
            raise StopBoundary(stop_before, hit)

    verdict = guard.check(
        action,
        target_element=resolved_el,
        window_title=win_title,
        window_app=win_app,
        window_url=eff_url,
    )
    if cancel_event is not None and cancel_event.is_set():
        return {"ok": False, "status": "preempted", "cancelled": True}
    if not verdict.allowed:
        return {"ok": False, "status": "blocked_safety", "category": verdict.category, "reason": verdict.reason, "action": action}
    if getattr(guard, "waited", False):
        # The approval covers what the person was asked about: look again, and only go on if that is still there
        guard.waited = False
        fresh = rpc_fn("state", {"target": target})
        items = (rpc_fn("ax.tree", {"target": target}).get("items") or []) if ax_items else []
        return execute_action(rpc_fn, target, action, fresh, items, guard, hud=hud, smooth_cursor=smooth_cursor, cancel_event=cancel_event, page_url=page_url)

    if kind == "done":
        return {"ok": True, "status": "done", "summary": str(action.get("summary") or "completed")}

    if kind == "refuse":
        return {"ok": False, "status": "refused", "reason": str(action.get("reason") or "refused by planner")}

    if kind == "wait":
        if action.get("name"):
            deadline = time.monotonic() + float(action.get("timeout") or 5.0)
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    return {"ok": False, "status": "preempted", "cancelled": True}
                ax_res = rpc_fn("ax.tree", {"target": target})
                hit = _match_ax_item(ax_res.get("items") or [], name=str(action["name"]))
                if hit:
                    return {"ok": True, "action": "wait", "matched": hit}
                if cancel_event is not None:
                    if cancel_event.wait(timeout=0.1):
                        return {"ok": False, "status": "preempted", "cancelled": True}
                else:
                    time.sleep(0.1)
            return {"ok": False, "error": "wait_timeout", "name": action["name"]}
        if action.get("idle"):
            deadline = time.monotonic() + float(action.get("timeout") or 5.0)
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    return {"ok": False, "status": "preempted", "cancelled": True}
                cap = rpc_fn("capture", {"target": target})
                if cap.get("ok") and not cap.get("changed"):
                    return {"ok": True, "action": "wait", "idle": True}
                if cancel_event is not None:
                    if cancel_event.wait(timeout=0.12):
                        return {"ok": False, "status": "preempted", "cancelled": True}
                else:
                    time.sleep(0.12)
            return {"ok": True, "action": "wait", "idle": False}
        if str(action.get("until") or "").strip().lower() == "change":
            from oma_used_wayland import frame_sig_diff, read_shm_signature, resolve_shm_path
            secs = max(1.0, min(300.0, float(action.get("seconds") or action.get("timeout") or 15.0)))
            shm_p = resolve_shm_path(target)
            base_s = read_shm_signature(shm_p) if shm_p else b""
            t_wait0 = time.monotonic()
            deadline = t_wait0 + secs
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    return {"ok": False, "status": "preempted", "cancelled": True}
                rem = max(0.0, deadline - time.monotonic())
                step_s = min(0.25, rem)
                if cancel_event is not None:
                    if cancel_event.wait(timeout=step_s):
                        return {"ok": False, "status": "preempted", "cancelled": True}
                else:
                    time.sleep(step_s)
                if base_s:
                    cur_s = read_shm_signature(shm_p)
                    if cur_s and frame_sig_diff(base_s, cur_s) >= 0.008:
                        return {"ok": True, "action": "wait", "until": "change", "changed": True, "waited_s": round(time.monotonic() - t_wait0, 2)}
            return {"ok": True, "action": "wait", "until": "change", "changed": False, "timeout": True, "waited_s": round(time.monotonic() - t_wait0, 2)}
        secs = float(action.get("seconds") or 0.25)
        if cancel_event is not None:
            if cancel_event.wait(timeout=max(0.0, secs)):
                return {"ok": False, "status": "preempted", "cancelled": True}
        else:
            time.sleep(secs)
        return {"ok": True, "action": "wait", "seconds": secs}

    if kind == "read":
        return rpc_fn("ax.text", {"target": target, "window": str(action.get("window") or "")})

    if kind == "shot":
        out = str(action.get("out_path") or "") or _new_shot("oma-use-run-shot-")
        return rpc_fn("capture", {"target": target, "out_path": out, "force": True})

    if kind == "focus":
        q = str(action.get("window") or "").lower()
        hit_win = None
        for w in state.get("windows") or []:
            hay = f"{w.get('title', '')} {w.get('class', '')} {w.get('app_id', '')} {w.get('id', '')}".lower()
            if q and q in hay:
                hit_win = w
                break
        if not hit_win:
            return {"ok": False, "error": "window_not_found", "window": action.get("window")}
        if state.get("compositor") == "sway":
            cmd = f"[con_id={hit_win['id']}] focus"
        else:
            cmd = f"focuswindow address:{hit_win['address']}"
        return rpc_fn("dispatch", {"target": target, "commands": [cmd], "fence": fence})

    if kind in ("click", "double_click", "right_click"):
        x, y = action.get("x"), action.get("y")
        if (x is None or y is None) and resolved_el is not None:
            x, y = resolved_el["cx"], resolved_el["cy"]
            if hud and not target.startswith("bg:") and resolved_el.get("box"):
                bx, by, bw, bh = resolved_el["box"]
                rpc_fn("hud.show", {"target": target, "kind": "spotlight", "x": bx, "y": by, "w": bw, "h": bh, "label": "Here"})
        if x is None or y is None:
            return {"ok": False, "error": "target_not_found", "action": action}
        return rpc_fn(
            "input.click",
            {
                "target": target,
                "x": int(x),
                "y": int(y),
                "button": str(action.get("button") or ("right" if kind == "right_click" else "left")),
                "double": bool(action.get("double") or kind == "double_click"),
                "smooth": bool(smooth_cursor and not action.get("instant")),
                "label": str(action.get("_label") or action.get("name") or ""),
                "fence": fence,
                "hud": hud,
            },
        )

    if kind == "drag":
        x1, y1, x2, y2 = action.get("x1"), action.get("y1"), action.get("x2"), action.get("y2")
        if None in (x1, y1, x2, y2):
            return {"ok": False, "error": "missing_drag_coords", "action": action}
        return rpc_fn(
            "input.drag",
            {
                "target": target,
                "x1": int(x1),
                "y1": int(y1),
                "x2": int(x2),
                "y2": int(y2),
                "steps": max(2, int(action.get("steps", 12))),
                "button": str(action.get("button") or "left"),
                "fence": fence,
            },
        )

    if kind == "scroll":
        notches = int(action.get("notches", 3))
        if "dy" in action and "notches" not in action:
            try:
                dy = float(action["dy"])
                notches = max(2, min(10, int(round(abs(dy) / 90.0))))
                if dy < 0:
                    notches = -notches
            except Exception:
                pass
        direction = str(action.get("direction") or "").strip().lower()
        if direction == "down":
            notches = abs(notches) or 3
        elif direction == "up":
            notches = -(abs(notches) or 3)
        sx, sy = action.get("x"), action.get("y")
        if sx is None or sy is None:
            mons = state.get("monitors") or []
            amon = next((m for m in mons if m.get("focused")), mons[0] if mons else {})
            if amon.get("width") and amon.get("height"):
                sx = int(amon["width"]) // 2
                sy = int(amon["height"]) // 2
        return rpc_fn(
            "input.scroll",
            {
                "target": target,
                "notches": notches,
                "x": sx,
                "y": sy,
                "smooth": bool(smooth_cursor and not action.get("instant")),
                "duration_ms": float(action.get("duration_ms", 130.0)),
                "fence": fence,
            },
        )

    if kind in ("type", "click_type"):
        tx, ty = action.get("x"), action.get("y")
        if (tx is None or ty is None) and resolved_el is not None:
            tx, ty = resolved_el.get("cx"), resolved_el.get("cy")
        if tx is not None and ty is not None:
            click_res = rpc_fn(
                "input.click",
                {
                    "target": target,
                    "x": int(tx),
                    "y": int(ty),
                    "button": "left",
                    "double": False,
                    "smooth": bool(smooth_cursor and not action.get("instant")),
                    "fence": fence,
                    "hud": hud,
                },
            )
            if not click_res.get("ok"):
                return click_res
            time.sleep(0.04)
        is_pure_type = (kind == "type" and tx is None and ty is None)
        default_delay = (52.0 if is_pure_type else 36.0) if (smooth_cursor and not action.get("instant")) else 0.0
        char_delay = float(action.get("char_delay_ms", default_delay))
        res = rpc_fn(
            "input.type",
            {
                "target": target,
                "text": str(action.get("text") or ""),
                "char_delay_ms": char_delay,
                "fence": fence,
            },
        )
        if res.get("ok") and (action.get("enter") or action.get("submit")):
            time.sleep(0.04)
            rpc_fn("input.key", {"target": target, "combo": "Return", "fence": fence})
        return res

    if kind == "key":
        return rpc_fn("input.key", {"target": target, "combo": str(action.get("combo") or ""), "fence": fence})

    if kind == "tile":
        layout = str(action.get("layout") or "splith").strip().lower()
        layout_map = {
            "cols": "layout splith",
            "columns": "layout splith",
            "splith": "layout splith",
            "rows": "layout splitv",
            "stack": "layout splitv",
            "splitv": "layout splitv",
            "tabbed": "layout tabbed",
            "stacking": "layout stacking",
            "grid": "layout toggle split",
        }
        sway_cmd = layout_map.get(layout, "layout splith")
        batch_cmd = f"[all] border none; {sway_cmd}"
        if target.startswith("bg:"):
            sess = target.split(":", 1)[1]
            from oma_used_factory import bg_swaymsg
            ok, out = bg_swaymsg(sess, batch_cmd, timeout=4.0)
            return {"ok": ok, "action": "tile", "layout": layout, "batch": batch_cmd, "output": out[:120] if out else ""}
        return {"ok": False, "error": "tile_action_requires_bg_target"}

    if kind == "annotate":
        if action.get("clear"):
            return rpc_fn(
                "annotate.clear",
                {"target": str(action.get("target") or target), "id": action.get("id")},
            )
        ann_params: dict = {
            "target": str(action.get("target") or target),
            "text": str(action.get("text") or ""),
            "color": str(action.get("color") or "cyan"),
            "ttl": float(action.get("ttl") if action.get("ttl") is not None else 5.0),
        }
        if action.get("box") is not None:
            ann_params["box"] = action["box"]
        if action.get("point") is not None:
            ann_params["point"] = action["point"]
        if action.get("id"):
            ann_params["id"] = str(action["id"])
        return rpc_fn("annotate.show", ann_params)

    return {"ok": False, "error": f"unsupported_action:{kind}"}


def build_supervisor_receipt(
    res: dict[str, Any],
    *,
    workspaces: tuple[int, ...] = (),
    agent_id: str = "",
    windows_touched: list[str] | None = None,
    stop_before: str = "",
) -> dict[str, Any]:
    """Attach a standardized Supervisor Receipt envelope onto a workspace-scoped run result."""
    steps = res.get("steps") if isinstance(res.get("steps"), list) else []
    win_list = list(windows_touched or [])
    if not win_list and res.get("window_address"):
        win_list.append(str(res["window_address"]))
    out = dict(res)
    out["receipt_version"] = 1
    if workspaces:
        out["workspaces"] = list(workspaces)
    if agent_id:
        out["agent_id"] = agent_id
    out["step_count"] = len(steps)
    out.setdefault("lane_breakdown", {"cdp_fast": 0, "vision": 0})
    out["windows_touched"] = win_list
    if stop_before and "stopped_before" not in out:
        out["stop_before"] = stop_before
    return out


def run_goal(
    goal: str,
    mode: str = "bg",
    session: str = "default",
    hud: bool = False,
    max_steps: int | None = None,
    confirm_irreversible: bool = False,
    allow_auth: bool | None = None,
    allow_categories: set[str] | list[str] | tuple[str, ...] | None = None,
    policy: SafetyPolicy | None = None,
    sock_path: str | None = None,
    vlm_config: VLMConfig | None = None,
    rpc_fn=None,
    smooth_cursor: bool | None = None,
    on_step=None,
    cancel_event: threading.Event | None = None,
    active_slots_fn=None,
    approval_fn=None,
    recorder=None,
    on_phase=None,
    show_only: bool = False,
    workspaces: list[int] | tuple[int, ...] | set[int] | str | int | None = None,
    stop_before: str = "",
    agent_id: str = "",
    allow_seat_borrow: bool = False,
    notify: bool = True,
    window_yield_fn=None,
    live_cdp_tabs: list[dict] | None = None,
    live_vlm_client: Any = None,
    live_cdp_client: Any = None,
) -> dict:
    """Execute a goal via deterministic Tier-0 grammar (~1ms) or OpenAI-compatible VLM loop.

    In a hidden session with a browser in front, what Tier-0 cannot do goes to the page loop (oma_use_bg_cdp).
    max_steps 0 means no cap; None means 24 for that loop and 12 otherwise.
    approval_fn(info) is asked when SafetyGuard stops an action, and may block; it returns once, always, deny, timeout
    or cancel (oma_use_bg_cdp.gate_approval is one). Without it a stopped action ends the run.
    recorder (oma_use_recorder.LiveSessionRecorder) gets the steps of the page loop, on_phase "thinking" and "acting".
    show_only finds what the goal is about and draws a box around it; nothing is clicked, typed or scrolled.
    """
    t_start = time.monotonic()
    page_steps, max_steps = max_steps, 12 if max_steps is None else max_steps
    eff_smooth = (
        os.environ.get("OMA_USE_INSTANT_CURSOR", "0") != "1"
        if smooth_cursor is None
        else bool(smooth_cursor)
    )
    from oma_used_skydive import parse_workspaces

    ws_tuple: tuple[int, ...] = parse_workspaces(workspaces) if workspaces is not None and workspaces != "" else ()
    is_live = mode == "live" or bool(ws_tuple)
    if is_live and os.environ.get("OMA_USE_NO_LIVE_LAUNCH") == "1" and os.environ.get("OMA_USE_ALLOW_LIVE_RUN") != "1":
        return {
            "ok": False,
            "status": "blocked_live_guard",
            "reason": "OMA_USE_NO_LIVE_LAUNCH=1 blocks --live runs (use default --bg or unset guard).",
        }

    target = "live" if is_live else f"bg:{session}"
    if rpc_fn is None:
        if not is_live:
            _ensure_bg_session(session)
        used = _load_oma_used()
        rpc_fn = lambda method, params=None: used.rpc_call(method, params=params, sock_path=sock_path, auto_start=True)

    if show_only:
        from oma_use_act import show_goal  # imports this module
        return show_goal(goal, target, rpc_fn, vlm_config=vlm_config, cancel_event=cancel_event)

    eff_policy = policy if policy is not None else load_safety_policy()
    run_allows: set[str] = {str(c).strip().lower() for c in (allow_categories or ()) if str(c).strip()}
    if allow_auth is True:
        run_allows.add("auth")
    elif allow_auth is False:
        # Explicit caller opt-out overrides config auth mode (useful in tests)
        eff_policy = SafetyPolicy(
            modes={**eff_policy.modes, "auth": "ask"},
            allow={k: list(v) for k, v in eff_policy.allow.items() if k != "auth"},
        )
    guard_args = {"confirm_irreversible": confirm_irreversible, "policy": eff_policy, "allow_categories": run_allows}

    # 0) Workspace-scoped zero-seat Skydive live path (--workspaces N[,M])
    if ws_tuple:
        aid = str(agent_id or f"oma-ws-{os.getpid()}").strip()
        ws_spec = f"workspace:{ws_tuple[0]}" if len(ws_tuple) == 1 else "workspaces:" + ",".join(str(w) for w in ws_tuple)
        live_st = rpc_fn("state", {"target": "live", "fresh": True})
        lease_res = rpc_fn("scope.set", {
            "agent_id": aid,
            "scope": ws_spec,
            "workspaces": list(ws_tuple),
            "allow_seat_borrow": bool(allow_seat_borrow),
            "ttl_s": 300.0,
            "state": live_st if isinstance(live_st, dict) else None,
        })
        if isinstance(lease_res, dict) and not lease_res.get("ok") and lease_res.get("error") == "lease.busy":
            return build_supervisor_receipt(
                {
                    "ok": False,
                    "status": "lease_busy",
                    "error": "lease.busy",
                    "holder": lease_res.get("holder"),
                    "reason": lease_res.get("reason") or f"workspace(s) {lease_res.get('workspaces')} busy",
                    "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                },
                workspaces=ws_tuple,
                agent_id=aid,
                stop_before=stop_before,
            )
        containment_guard = None
        try:
            from oma_used_skydive import WorkspaceContainmentGuard
            containment_guard = WorkspaceContainmentGuard(
                ws_tuple,
                target_workspace=ws_tuple[0],
                initial_state=live_st if isinstance(live_st, dict) else None,
            )
            containment_guard.start()
        except Exception:
            containment_guard = None

        def _attach_contained(receipt: dict[str, Any]) -> dict[str, Any]:
            if containment_guard is not None:
                popups = containment_guard.contained_windows
                if popups:
                    receipt["contained_popups"] = popups
            if notify:
                try:
                    import oma_use_notify as _ws_notify
                    cur_st = None
                    try:
                        cur_st = rpc_fn("state", {"target": "live", "fresh": False})
                    except Exception:
                        cur_st = live_st if isinstance(live_st, dict) else None
                    nres = _ws_notify.maybe_notify_workspace_receipt(
                        receipt,
                        enabled=True,
                        live_state=cur_st if isinstance(cur_st, dict) else None,
                    )
                    if nres.get("sent"):
                        receipt["notified"] = True
                except Exception:
                    pass
            return receipt

        try:
            import oma_use_cdp_live as cdp_live  # imports this module

            ws_set = set(ws_tuple)
            tab = cdp_live.find_live_cdp_tab(
                goal,
                live_state=live_st if isinstance(live_st, dict) else None,
                tabs=live_cdp_tabs,
                workspaces=ws_set,
                allow_active_fallback=True,
            )
            if tab is not None:
                win_addr = str((tab.get("window") or {}).get("address") or "")
                eff_yield_fn = window_yield_fn
                if eff_yield_fn is None and win_addr:
                    from oma_used_skydive import WindowYieldMonitor
                    ym = WindowYieldMonitor(
                        win_addr,
                        tab.get("workspace"),
                        state_fn=lambda: rpc_fn("state", {"target": "live", "fresh": False}),
                        initial_state=live_st if isinstance(live_st, dict) else None,
                    )
                    eff_yield_fn = ym.should_yield
                res = cdp_live.run_live_cdp_goal(
                    goal,
                    tab,
                    rpc_fn=rpc_fn,
                    allow_categories=sorted(run_allows),
                    max_steps=24 if page_steps is None else page_steps,
                    cancel_event=cancel_event,
                    vlm_client=live_vlm_client,
                    cdp_client=live_cdp_client,
                    vlm_config=vlm_config,
                    policy=eff_policy,
                    confirm_irreversible=confirm_irreversible,
                    approval_fn=approval_fn,
                    recorder=recorder,
                    on_phase=on_phase,
                    workspaces=ws_set,
                    allow_background_workspace=True,
                    stop_before=stop_before,
                    agent_id=aid,
                    window_yield_fn=eff_yield_fn,
                )
                return _attach_contained(build_supervisor_receipt(
                    res,
                    workspaces=ws_tuple,
                    agent_id=aid,
                    windows_touched=[win_addr] if win_addr else [],
                    stop_before=stop_before,
                ))
            # Zero-seat native unfocused lane (Slice 6a hook)
            try:
                import oma_use_native_live as native_live  # imports this module
                if hasattr(native_live, "run_workspace_native_goal"):
                    nat_res = native_live.run_workspace_native_goal(
                        goal,
                        live_state=live_st if isinstance(live_st, dict) else {},
                        workspaces=ws_set,
                        rpc_fn=rpc_fn,
                        agent_id=aid,
                        stop_before=stop_before,
                        allow_categories=sorted(run_allows),
                        policy=eff_policy,
                        confirm_irreversible=confirm_irreversible,
                        window_yield_fn=window_yield_fn,
                    )
                    if allow_seat_borrow and (nat_res is None or nat_res.get("status") in ("no_zero_seat_plan", "failed")):
                        from oma_use_second_opinion import for_tasks  # imports this module
                        borrowed = native_live.run_seat_borrow_goal(
                            goal,
                            live_state=live_st if isinstance(live_st, dict) else {},
                            workspaces=ws_set,
                            rpc_fn=rpc_fn,
                            cancel_event=cancel_event,
                            max_steps=24 if page_steps is None else page_steps if page_steps > 0 else 120,
                            allow_categories=sorted(run_allows),
                            policy=eff_policy,
                            confirm_irreversible=confirm_irreversible,
                            approval_fn=approval_fn,
                            recorder=recorder,
                            on_phase=on_phase,
                            vlm_client=live_vlm_client,
                            stop_before=stop_before,
                            second_fn=None if confirm_irreversible else for_tasks(),
                        )
                        nat_res = borrowed if borrowed is not None else nat_res
                    if nat_res is not None:
                        return _attach_contained(build_supervisor_receipt(
                            nat_res,
                            workspaces=ws_tuple,
                            agent_id=aid,
                            windows_touched=nat_res.get("windows_touched") or [],
                            stop_before=stop_before,
                        ))
            except ImportError:
                pass
            # Not on to the general live run below: that one acts on the workspace in front, not on the leased one
            return _attach_contained(build_supervisor_receipt(
                {
                    "ok": False,
                    "status": "no_zero_seat_target",
                    "reason": f"No zero-seat CDP browser tab or AT-SPI2 target found on workspace(s) {list(ws_tuple)}"
                              + ("." if allow_seat_borrow else " (physical seat0 borrow disabled)."),
                    "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                },
                workspaces=ws_tuple,
                agent_id=aid,
                stop_before=stop_before,
            ))
        finally:
            if containment_guard is not None:
                try:
                    containment_guard.stop()
                except Exception:
                    pass
            try:
                rpc_fn("scope.clear", {"agent_id": aid})
            except Exception:
                pass
    guard = AskingGuard(approval_fn, **guard_args) if approval_fn is not None else CarefulGuard(**guard_args)
    guard.stop_before = str(stop_before or "").strip()
    steps_log: list[dict] = []

    def _notify_step(info: dict) -> None:
        if cancel_event is not None and cancel_event.is_set():
            return
        if on_step is not None:
            try:
                on_step(info)
            except Exception:
                pass

    if is_live:
        rpc_fn("preempt.arm", {"target": target, "hud": hud})

    try:
        # 1) Try deterministic local Tier-0 grammar (~1ms, zero VLM latency)
        t0_parse = time.monotonic()
        tier0_plan = parse_tier0(goal)
        parse_ms = round((time.monotonic() - t0_parse) * 1000.0, 3)

        if tier0_plan is not None:
            tier0_fallback_to_vlm = False
            tier0_slice = tier0_plan[:max_steps] if int(max_steps or 0) > 0 else tier0_plan
            for idx, act in enumerate(tier0_slice, 1):
                if cancel_event is not None and cancel_event.is_set():
                    return {
                        "ok": False,
                        "status": "preempted",
                        "tier": 0,
                        "steps": steps_log,
                        "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                    }
                for _attempt in range(2):
                    st = rpc_fn("state", {"target": target, "hud": hud})
                    if not st.get("ok"):
                        return {"ok": False, "status": "error", "tier": 0, "error": st, "steps": steps_log}
                    need_ax = bool(act.get("ref") is not None or act.get("name") or act.get("into"))
                    ax_items = (rpc_fn("ax.tree", {"target": target}).get("items") or []) if need_ax else []
                    res = execute_action(
                        rpc_fn, target, act, st, ax_items, guard,
                        hud=hud, smooth_cursor=eff_smooth, cancel_event=cancel_event,
                    )
                    if res.get("cancelled") or (cancel_event is not None and cancel_event.is_set()):
                        return {
                            "ok": False,
                            "status": "preempted",
                            "tier": 0,
                            "steps": steps_log,
                            "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                        }
                    if res.get("error") == "fence.stale":
                        continue
                    # Natural spoken click/type phrases (e.g. "click Zoom In once on the map") that miss exact AX name
                    # escalate seamlessly to Tier-1 Reflex/VLM when configured instead of failing immediately!
                    if res.get("error") == "target_not_found":
                        cfg_probe = vlm_config if vlm_config is not None else load_vlm_config()
                        if cfg_probe.configured or cfg_probe.reflex_configured or cfg_probe.fast_vision_configured:
                            tier0_fallback_to_vlm = True
                            break
                    steps_log.append({"step": idx, "tier": 0, "action": act, "result": res})
                    _notify_step({
                        "step": idx,
                        "sub": 1,
                        "tier": 0,
                        "subtier": "tier0",
                        "raw_action": str(act.get("action") or ""),
                        "action": act,
                        "target_xy": [act["x"], act["y"]] if "x" in act and "y" in act else None,
                        "latency_ms": parse_ms,
                        "ok": bool(res.get("ok")),
                        "status": res.get("status"),
                        "error": res.get("error") or res.get("reason"),
                    })
                    if res.get("status") == "blocked_safety":
                        return {
                            "ok": False,
                            "status": "blocked_safety",
                            "tier": 0,
                            "reason": res.get("reason"),
                            "category": res.get("category"),
                            "steps": steps_log,
                            "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                        }
                    if res.get("error") == "input.nack":
                        return {
                            "ok": False,
                            "status": "preempted",
                            "tier": 0,
                            "steps": steps_log,
                            "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                        }
                    if not res.get("ok"):
                        return {
                            "ok": False,
                            "status": "failed",
                            "tier": 0,
                            "error": res,
                            "steps": steps_log,
                            "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                        }
                    break
                if tier0_fallback_to_vlm:
                    break
            if not tier0_fallback_to_vlm:
                return {
                    "ok": True,
                    "status": "done",
                    "tier": 0,
                    "target": target,
                    "parse_ms": parse_ms,
                    "steps": steps_log,
                    "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                }

        from oma_use_second_opinion import for_tasks  # imports this module
        guard.second_fn = for_tasks()  # not for the plain commands above, which have to stay instant

        # 2) A browser in front of a hidden session: the page loop, over that session's own debugging port
        if not is_live and os.environ.get("OMA_USE_BG_CDP") != "0":
            import oma_use_bg_cdp as bg_cdp  # imports this module
            tab = bg_cdp.find_bg_tab(rpc_fn("state", {"target": target}))
            if tab is not None:
                res = bg_cdp.run_bg_cdp_goal(
                    goal, tab, session=session, max_steps=page_steps, on_step=_notify_step, cancel_event=cancel_event, vlm_config=vlm_config,
                    policy=eff_policy, allow_categories=sorted(run_allows), confirm_irreversible=confirm_irreversible,
                    approval_fn=approval_fn, recorder=recorder, on_phase=on_phase, second_fn=guard.second_fn, stop_before=stop_before,
                )
                if res["status"] != "no_vlm_configured":
                    return res

        # 2b) A hidden app that names no controls (Steam, Wine, Proton, many games): the picture loop, which has the mouse of that display
        if not is_live:
            import oma_use_native_live as native_live  # imports this module
            st = rpc_fn("state", {"target": target, "fresh": True})
            front = next((w for w in (st or {}).get("windows") or [] if isinstance(w, dict) and w.get("focused")), None)
            if front is not None and native_live.draws_itself(front):
                try:
                    res = native_live.run_live_native_goal(
                        goal, native_live.window_match(front, st), rpc_fn=rpc_fn, target=target, max_steps=24 if page_steps is None else page_steps if page_steps > 0 else 120,
                        cancel_event=cancel_event, on_phase=on_phase, approval_fn=approval_fn, recorder=recorder, allow_categories=sorted(run_allows), policy=eff_policy,
                        confirm_irreversible=confirm_irreversible, second_fn=None if confirm_irreversible else guard.second_fn, stop_before=stop_before, vlm_client=live_vlm_client,
                        on_action=lambda a: _notify_step({
                            "step": 0, "sub": 1, "tier": 1, "subtier": "native", "raw_action": a["kind"], "action": a, "ok": True,
                            "target_xy": [a["x"], a["y"]] if "x" in a and "y" in a else None}),
                    )
                except Exception as exc:
                    res = {"ok": False, "status": "error", "error": str(exc)[:200] or type(exc).__name__, "steps": []}
                if res["status"] != "no_vlm_configured":
                    return {**res, "tier": 1, "subtier": "native", "target": target}

        # 3) Open-ended visual loop via GPU-batched fast_vision (0 serial vision calls) or OpenAI-compatible VLM
        cfg = vlm_config if vlm_config is not None else load_vlm_config()
        if not cfg.configured and not cfg.reflex_configured and not cfg.fast_vision_configured:
            return {
                "ok": False,
                "status": "vlm_unconfigured",
                "reason": (
                    "Goal requires VLM reasoning, but no VLM is configured. "
                    "Set OMA_USE_VLM_URL and OMA_USE_VLM_MODEL (or ~/.config/oma-use/config.toml [vlm])."
                ),
                "target": target,
                "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
            }

        from oma_used_wayland import capture_shm_jpeg, read_shm_signature, resolve_shm_path, wait_shm_settle

        shm_path = resolve_shm_path(target, sock_path=sock_path)

        # 2a) Dedicated 100% GPU-Batched Fast-Vision Loop (ZERO serial planner vision calls!)
        if cfg.fast_vision_configured and cfg.vision_mode != "never":
            _sm = re.match(r"^bg:factory-slot-(\d+)$", str(target or "").strip())
            _slot_idx = max(0, int(_sm.group(1)) - 1) if _sm else 0
            fv = FastVisionClient(cfg, slot_index=_slot_idx)
            fast_vision_calls = 0
            fast_verify_calls = 0
            verify_rejects = 0
            verify_feedback = ""
            last_click_xy: tuple[int, int] | None = None
            last_click_no_change = False
            repeat_click_count = 0
            consecutive_scrolls = 0
            consecutive_no_change = 0
            effective_actions = 0
            did_interactive = False
            did_type = False
            type_count = 0
            is_interactive_goal = bool(_INTERACTIVE_GOAL_RE.search(goal or ""))
            native_target_types = 1 + len(re.findall(r"\bthen\s+(?:run|add|type|plot|enter|calculate)\b", goal or "", re.I))
            hit_page_bottom = False
            prefetch_holder: dict | None = None  # real overlapped next-step GPU prefetch during smooth glide/scroll!
            unlimited = int(max_steps or 0) <= 0
            active_non_wait_cap = 120 if unlimited else int(max_steps)
            active_non_wait_steps = 0
            stagnant_steps = 0
            visited_pages: list[str] = []
            seen_pages: set[str] = set()
            oscillation_warns = 0
            force_vision_once = False
            same_spot_clicks = 0
            last_click_page: tuple[str, str] = ("", "")
            origin_host = ""
            idx = 0
            with tempfile.TemporaryDirectory(prefix="oma-use-fv-") as tmpdir:
                while True:
                    idx += 1
                    if not unlimited and idx > int(max_steps):
                        break
                    if unlimited and active_non_wait_steps >= active_non_wait_cap:
                        break
                    if cancel_event is not None and cancel_event.is_set():
                        return {
                            "ok": False, "status": "preempted", "tier": 1, "subtier": "fast_vision",
                            "serial_vision_calls": 0, "fast_vision_calls": fast_vision_calls,
                            "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                        }
                    st = rpc_fn("state", {"target": target, "hud": hud})
                    if not st.get("ok"):
                        return {"ok": False, "status": "error", "tier": 1, "error": st, "steps": steps_log}
                    mons = st.get("monitors") or []
                    active_mon = next((m for m in mons if m.get("focused")), mons[0] if mons else {})
                    scr_w = int(active_mon.get("width") or 1280)
                    scr_h = int(active_mon.get("height") or 720)
                    base_sig = read_shm_signature(shm_path)

                    raw_act = None
                    is_off_origin = False
                    if prefetch_holder is not None and not verify_feedback and not hit_page_bottom and not last_click_no_change and consecutive_no_change == 0:
                        pf = prefetch_holder
                        prefetch_holder = None
                        pf["ev"].wait(timeout=cfg.timeout_s)
                        if pf.get("result") is not None:
                            raw_act = pf["result"]
                            fast_vision_calls += 1
                    else:
                        prefetch_holder = None

                    if raw_act is None:
                        frame_path = os.path.join(tmpdir, f"fv-{idx}.jpg")
                        _live_slots = 1
                        if callable(active_slots_fn):
                            try:
                                _live_slots = max(1, int(active_slots_fn() or 1))
                            except Exception:
                                _live_slots = 1
                        fv_w, fv_q, fv_ui_cap, fv_off_cap = _adaptive_vision_budget(cfg, _live_slots)
                        for _blank_try in range(8):
                            if not capture_shm_jpeg(shm_path, frame_path, max_width=fv_w, quality=fv_q):
                                cap = rpc_fn(
                                    "capture",
                                    {
                                        "target": target,
                                        "out_path": frame_path,
                                        "scale_width": fv_w,
                                        "jpeg_quality": fv_q,
                                        "force": True,
                                    },
                                )
                                if not cap.get("ok"):
                                    return {"ok": False, "status": "capture_error", "tier": 1, "error": cap, "steps": steps_log}
                            if not _is_blank_frame(frame_path):
                                break
                            if cancel_event is not None:
                                if cancel_event.wait(timeout=0.35):
                                    return {
                                        "ok": False, "status": "preempted", "tier": 1, "subtier": "fast_vision",
                                        "serial_vision_calls": 0, "fast_vision_calls": fast_vision_calls,
                                        "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                                    }
                            else:
                                time.sleep(0.35)
                            st_wait = rpc_fn("state", {"target": target, "hud": hud})
                            if st_wait.get("ok"):
                                st = st_wait
                                mons = st.get("monitors") or []
                                active_mon = next((m for m in mons if m.get("focused")), mons[0] if mons else {})
                                scr_w = int(active_mon.get("width") or scr_w)
                                scr_h = int(active_mon.get("height") or scr_h)
                        win_title_cur, win_app_cur, _ = _active_window_info(st)
                        norm_title = re.sub(r"\s*[-–—]\s*(Wikipedia|Chromium|Brave).*$", "", win_title_cur or "").strip()
                        if norm_title and (not visited_pages or visited_pages[-1] != norm_title):
                            visited_pages.append(norm_title)
                            if norm_title not in seen_pages:
                                seen_pages.add(norm_title)
                                stagnant_steps = 0
                            else:
                                stagnant_steps += 1
                                if len(visited_pages) >= 6 and len(set(visited_pages[-6:])) <= 2:
                                    oscillation_warns += 1
                                    if oscillation_warns >= 2:
                                        return {
                                            "ok": False, "status": "failed", "tier": 1, "subtier": "fast_vision",
                                            "reason": f"stalled_loop: {visited_pages[-2]} <-> {visited_pages[-1]}",
                                            "verify_rejects": verify_rejects, "serial_vision_calls": 0,
                                            "fast_vision_calls": fast_vision_calls, "fast_verify_calls": fast_verify_calls,
                                            "vlm_turns": idx, "steps": steps_log, "visited": visited_pages,
                                            "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                                        }
                                    verify_feedback = f"LOOP DETECTED: oscillating between '{visited_pages[-2]}' and '{visited_pages[-1]}'! Pick a DIFFERENT path."
                        if unlimited and stagnant_steps >= 18:
                            return {
                                "ok": False, "status": "failed", "tier": 1, "subtier": "fast_vision",
                                "reason": "stalled_no_progress", "verify_rejects": verify_rejects,
                                "serial_vision_calls": 0, "fast_vision_calls": fast_vision_calls,
                                "fast_verify_calls": fast_verify_calls, "vlm_turns": idx,
                                "steps": steps_log, "visited": visited_pages,
                                "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                            }
                        is_native_type_app = bool(_NATIVE_TYPE_APP_RE.search(f"{win_app_cur} {win_title_cur}"))
                        need_types = max(1, min(4, native_target_types))
                        step_hint = ""
                        if verify_feedback:
                            step_hint = verify_feedback
                            verify_feedback = ""
                        elif is_native_type_app and type_count < need_types:
                            step_hint = (
                                f"Step {type_count + 1}/{need_types}: type the NEXT requested expression/command with {{\"action\":\"type\",\"text\":\"...\",\"submit\":true}} directly (DO NOT click keypad buttons!)."
                                if type_count > 0
                                else "Native terminal/calculator focused: ALWAYS type the full expression/command directly with {\"action\":\"type\",\"text\":\"...\",\"submit\":true} (DO NOT click keypad buttons or scroll!)."
                            )
                        elif is_native_type_app and type_count >= need_types:
                            step_hint = "All requested expressions/commands submitted! Return {\"action\":\"done\",\"summary\":\"Result shown\"} NOW."
                        elif is_interactive_goal and (consecutive_scrolls >= 4 or hit_page_bottom):
                            step_hint = "You scrolled several times on this page without finding the target — either click a relevant visible element now or press {\"action\":\"key\",\"combo\":\"alt+Left\"} to go back."
                        elif is_interactive_goal and consecutive_scrolls >= 2 and not did_interactive:
                            step_hint = "STOP scrolling! Perform the goal now using click_type (for search/input) or click (to open a link/item)."
                        elif not unlimited and idx >= max_steps - 1:
                            step_hint = f"FINAL STEP {idx}/{max_steps}: if the goal is visibly achieved, return {{\"action\":\"done\",\"summary\":\"Goal completed\"}} now."
                        elif consecutive_scrolls >= 3 and not is_interactive_goal:
                            step_hint = f"Completed {consecutive_scrolls} scrolls: if goal is met, return done now."

                        dom_hints: list[dict] = []
                        offscreen_hints: list[dict] = []
                        if is_native_type_app and type_count >= need_types and not verify_feedback and verify_rejects == 0:
                            # All requested native expressions/commands submitted; proceed directly to visual fast_verify.
                            raw_act = {"action": "done", "summary": "Result shown", "_vlm_ms": 0.0}
                        else:
                            page_map = _cdp_page_map(target, st) if not is_native_type_app else {}
                            dom_hints = list(page_map.get("items") or []) if isinstance(page_map, dict) else []
                            offscreen_hints = list(page_map.get("offscreen") or []) if isinstance(page_map, dict) else []
                            page_url = str(page_map.get("url") or "") if isinstance(page_map, dict) else ""
                            page_h1 = str(page_map.get("h1") or "") if isinstance(page_map, dict) else ""
                            page_hist_len = int(page_map.get("history_len") or 2) if isinstance(page_map, dict) else 2
                            is_off_origin = False
                            if page_url.startswith(("http://", "https://")):
                                try:
                                    import urllib.parse as _up_host
                                    cur_host = (_up_host.urlparse(page_url).hostname or "").lower()
                                    if cur_host and not origin_host:
                                        origin_host = cur_host
                                    elif cur_host and origin_host and cur_host != origin_host:
                                        is_off_origin = True
                                        if page_hist_len <= 1:
                                            off_warn = (
                                                f"OFF-SITE POPUP/TAB WARNING: You left {origin_host} into a new tab/window on {cur_host} with NO Back history! "
                                                f"If your goal requires staying on {origin_host}, press {{\"action\":\"key\",\"combo\":\"ctrl+w\"}} NOW to close this stray tab/window."
                                            )
                                        else:
                                            off_warn = (
                                                f"OFF-SITE WARNING: You left {origin_host} and are now on {cur_host}! "
                                                f"If your goal requires staying on {origin_host}, press {{\"action\":\"key\",\"combo\":\"alt+Left\"}} NOW to go back (or ctrl+w if this is a new tab/window)."
                                            )
                                        step_hint = f"{off_warn} {step_hint}".strip()
                                except Exception:
                                    pass
                            if isinstance(page_map, dict) and "scroll_y" in page_map and "max_scroll_y" in page_map:
                                sy_cur = int(page_map.get("scroll_y") or 0)
                                sy_max = int(page_map.get("max_scroll_y") or 0)
                                hit_page_bottom = bool(sy_max > 0 and sy_cur >= sy_max - 12)
                            raw_act = fv.next_action(
                                goal, idx, st, steps_log, frame_path, scr_w, scr_h,
                                max_steps=max_steps, hint=step_hint, ax_items=dom_hints,
                                visited=visited_pages, use_vision=True,
                                page_url=page_url, page_h1=page_h1,
                                offscreen_items=offscreen_hints,
                                max_ui_hints=fv_ui_cap,
                                max_offscreen_hints=fv_off_cap,
                            )
                            fast_vision_calls += 1
                            rk_pre = str(raw_act.get("action") or "").lower()
                            if (rk_pre == "scroll_click" or (rk_pre == "click" and raw_act.get("x") is None and raw_act.get("id") is not None)) and raw_act.get("id") is not None:
                                try:
                                    el_id_val = int(raw_act["id"][0] if isinstance(raw_act["id"], (list, tuple)) and raw_act["id"] else raw_act["id"])
                                    px_sc, py_sc, lbl_sc, did_sc = _cdp_wheel_scroll_to_el(
                                        rpc_fn, target, el_id_val, st,
                                        smooth_cursor=eff_smooth, cancel_event=cancel_event,
                                    )
                                    if px_sc is not None and py_sc is not None:
                                        raw_act = {
                                            "action": "click",
                                            "x": px_sc,
                                            "y": py_sc,
                                            "_label": lbl_sc[:32] if lbl_sc else "",
                                            "_vlm_ms": raw_act.get("_vlm_ms"),
                                            "_tier": raw_act.get("_tier"),
                                        }
                                        base_sig = read_shm_signature(shm_path) if shm_path else base_sig
                                    else:
                                        raw_act = {
                                            "action": "scroll",
                                            "direction": "down",
                                            "notches": 6,
                                            "_vlm_ms": raw_act.get("_vlm_ms"),
                                            "_tier": raw_act.get("_tier"),
                                        }
                                except (TypeError, ValueError):
                                    raw_act = {"action": "scroll", "direction": "down", "notches": 6, "_vlm_ms": raw_act.get("_vlm_ms")}
                            if dom_hints and raw_act.get("x") is not None and raw_act.get("y") is not None and not raw_act.get("_label"):
                                try:
                                    rx, ry = float(raw_act["x"]), float(raw_act["y"])
                                    best_d, best_nm = 42.0, ""
                                    for it in dom_hints:
                                        d = math.hypot(float(it.get("cx", -999)) - rx, float(it.get("cy", -999)) - ry)
                                        if d < best_d:
                                            best_d, best_nm = d, str(it.get("name") or "")
                                    if best_nm:
                                        raw_act["_label"] = best_nm[:32]
                                except (TypeError, ValueError):
                                    pass
                    # Hard anti-stall guards so a pane NEVER freezes repeating dead clicks or non-scrollable pages
                    raw_kind = str(raw_act.get("action") or "").lower()
                    raw_dir = str(raw_act.get("direction") or "down").lower()
                    win_title_chk, win_app_chk, _ = _active_window_info(st)
                    is_native_type_chk = bool(_NATIVE_TYPE_APP_RE.search(f"{win_app_chk} {win_title_chk}"))
                    if consecutive_no_change >= (5 if unlimited else 3):
                        if did_interactive and effective_actions >= 2 and verify_rejects == 0:
                            # Already performed real interactive work; let visual fast_verify decide if the goal is visibly complete.
                            raw_act = {"action": "done", "summary": "Completed task", "_vlm_ms": raw_act.get("_vlm_ms")}
                            raw_kind = "done"
                            consecutive_no_change = 0
                        else:
                            return {
                                "ok": False, "status": "failed", "tier": 1, "subtier": "fast_vision",
                                "reason": "stalled_no_change", "verify_rejects": verify_rejects,
                                "serial_vision_calls": 0, "fast_vision_calls": fast_vision_calls,
                                "fast_verify_calls": fast_verify_calls, "vlm_turns": idx,
                                "steps": steps_log, "visited": visited_pages, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                            }
                    same_dead_click = bool(
                        last_click_no_change
                        and raw_kind in ("click", "type", "click_type")
                        and raw_act.get("x") is not None
                        and raw_act.get("y") is not None
                        and last_click_xy is not None
                        and abs(int(raw_act["x"]) - last_click_xy[0]) <= 36
                        and abs(int(raw_act["y"]) - last_click_xy[1]) <= 36
                    )
                    cur_page_sig = (win_title_chk, locals().get("page_url", ""))
                    same_spot_repeat = bool(
                        raw_kind in ("click", "double_click")
                        and raw_act.get("x") is not None
                        and raw_act.get("y") is not None
                        and last_click_xy is not None
                        and cur_page_sig == last_click_page
                        and abs(int(raw_act["x"]) - last_click_xy[0]) <= 56
                        and abs(int(raw_act["y"]) - last_click_xy[1]) <= 56
                    )
                    if same_spot_repeat:
                        same_spot_clicks += 1
                    else:
                        same_spot_clicks = 0
                    need_types_chk = max(1, min(4, native_target_types))
                    if is_native_type_chk and raw_kind in ("scroll", "type") and type_count >= need_types_chk and verify_rejects == 0:
                        # Native terminal/calculator already typed and submitted its command/expression; finish cleanly instead of retyping!
                        raw_act = {"action": "done", "summary": "Result displayed", "_vlm_ms": raw_act.get("_vlm_ms")}
                    elif same_spot_clicks >= 3 and not is_native_type_chk:
                        same_spot_clicks = 0
                        raw_act = {"action": "key", "combo": "alt+Left", "_vlm_ms": raw_act.get("_vlm_ms")}
                        verify_feedback = "Repeated clicks at the same spot did not navigate; went Back (alt+Left) — pick a different target."
                    elif same_spot_clicks == 2 and not is_native_type_chk:
                        raw_act = {"action": "key", "combo": "Escape", "_vlm_ms": raw_act.get("_vlm_ms")}
                        verify_feedback = "Repeated clicks at the same spot did not leave this view; pressed Escape — pick a different target or press alt+Left."
                    elif raw_kind == "key" and str(raw_act.get("combo") or "").lower() == "alt+left" and is_off_origin and consecutive_no_change >= 1 and not is_native_type_chk:
                        raw_act = {"action": "key", "combo": "ctrl+w", "_vlm_ms": raw_act.get("_vlm_ms")}
                        verify_feedback = "alt+Left had no Back history on this off-site tab/window; closed it with ctrl+w."
                    elif hit_page_bottom and raw_kind == "scroll" and raw_dir != "up":
                        if not is_interactive_goal and verify_rejects == 0 and (effective_actions >= 2 or idx >= 3):
                            raw_act = {"action": "done", "summary": "Completed page inspection", "_vlm_ms": raw_act.get("_vlm_ms")}
                        else:
                            raw_act = {"action": "key", "combo": "alt+Left", "_vlm_ms": raw_act.get("_vlm_ms")} if consecutive_no_change >= 2 else {"action": "scroll", "direction": "up", "notches": 6, "_vlm_ms": raw_act.get("_vlm_ms")}
                    elif same_dead_click and raw_kind != "done" and not is_native_type_chk:
                        last_click_no_change = False
                        if hit_page_bottom:
                            if not is_interactive_goal and verify_rejects == 0 and (effective_actions >= 2 or idx >= 3):
                                raw_act = {"action": "done", "summary": "Completed page inspection", "_vlm_ms": raw_act.get("_vlm_ms")}
                            else:
                                raw_act = {"action": "scroll", "direction": "up", "notches": 6, "_vlm_ms": raw_act.get("_vlm_ms")}
                        else:
                            raw_act = {"action": "scroll", "direction": "down", "notches": 6, "_vlm_ms": raw_act.get("_vlm_ms")}
                    else:
                        last_click_no_change = False
                    batch_acts, _ = parse_vlm_actions(raw_act, max_batch=min(3, cfg.max_batch_actions))
                    if not batch_acts:
                        return {"ok": False, "status": "error", "tier": 1, "error": {"error": "empty_fast_vision_action", "raw": raw_act}, "steps": steps_log}

                    # Refresh state fence after network inference so async page-title updates never fail with fence.stale
                    st_fresh = rpc_fn("state", {"target": target, "hud": hud})
                    cur_st = st_fresh if st_fresh.get("ok") else st
                    cur_ax: list[dict] = []
                    for sub_i, act in enumerate(batch_acts):
                        if cancel_event is not None and cancel_event.is_set():
                            return {
                                "ok": False, "status": "preempted", "tier": 1, "subtier": "fast_vision",
                                "serial_vision_calls": 0, "fast_vision_calls": fast_vision_calls,
                                "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                            }
                        if act.get("ref") is not None or act.get("name") or act.get("into"):
                            cur_ax = rpc_fn("ax.tree", {"target": target}).get("items") or cur_ax

                        # Real overlapped GPU prefetch: while a smooth 360ms scroll executes, sample the live mid-scroll
                        # SHM frame at +170ms and launch the next :8195 vision call in parallel so wait drops to ~120ms!
                        akind_pre = str(act.get("action") or "").lower()
                        allow_scroll_pf = not is_interactive_goal
                        if (
                            sub_i == len(batch_acts) - 1
                            and akind_pre == "scroll"
                            and allow_scroll_pf
                            and (unlimited or idx < max_steps)
                            and shm_path
                            and os.path.isfile(shm_path)
                        ):
                            pf_ev = threading.Event()
                            pf_box: dict = {"ev": pf_ev, "result": None}
                            pf_path = os.path.join(tmpdir, f"fv-pf-{idx + 1}.jpg")
                            pf_hist = list(steps_log) + [{"step": idx, "action": act, "result": {"ok": True, "changed": True}}]
                            if not unlimited and (idx + 1) >= max_steps - 1:
                                pf_hint = f"Step {idx + 1}/{max_steps}: if goal is visibly met with no modal open, return done now."
                            else:
                                pf_hint = ""

                            def _bg_prefetch(box=pf_box, fp=pf_path, hist=pf_hist, hnt=pf_hint, nxt_i=idx + 1, st_snap=cur_st):
                                try:
                                    if cancel_event is not None and cancel_event.wait(timeout=0.11):
                                        return
                                    elif cancel_event is None:
                                        time.sleep(0.11)
                                    if capture_shm_jpeg(shm_path, fp, max_width=max(512, int(cfg.vision_max_width)), quality=max(75, int(cfg.jpeg_quality))):
                                        box["result"] = fv.next_action(goal, nxt_i, st_snap, hist, fp, scr_w, scr_h, max_steps=max_steps, hint=hnt)
                                except Exception:
                                    box["result"] = None
                                finally:
                                    box["ev"].set()

                            prefetch_holder = pf_box
                            threading.Thread(target=_bg_prefetch, daemon=True).start()

                        res = execute_action(
                            rpc_fn, target, act, cur_st, cur_ax or dom_hints, guard,
                            hud=hud, smooth_cursor=eff_smooth, cancel_event=cancel_event,
                            page_url=locals().get("page_url", ""),
                        )
                        if res.get("error") == "fence.stale":
                            st_r = rpc_fn("state", {"target": target, "hud": hud})
                            if st_r.get("ok"):
                                cur_st = st_r
                                res = execute_action(
                                    rpc_fn, target, act, cur_st, cur_ax or dom_hints, guard,
                                    hud=hud, smooth_cursor=eff_smooth, cancel_event=cancel_event,
                                    page_url=locals().get("page_url", ""),
                                )
                        if res.get("cancelled") or (cancel_event is not None and cancel_event.is_set()):
                            return {
                                "ok": False, "status": "preempted", "tier": 1, "subtier": "fast_vision",
                                "serial_vision_calls": 0, "fast_vision_calls": fast_vision_calls,
                                "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                            }
                        steps_log.append({
                            "step": idx, "sub": sub_i + 1, "ts_epoch": round(time.time(), 4), "vision": True,
                            "tier": 1, "subtier": "fast_vision", "action": act, "result": res,
                        })
                        _notify_step({
                            "step": idx, "sub": sub_i + 1, "tier": 1, "subtier": "fast_vision",
                            "raw_action": str(act.get("action") or ""), "action": act,
                            "target_xy": [act["x"], act["y"]] if "x" in act and "y" in act else None,
                            "latency_ms": raw_act.get("_vlm_ms"),
                            "ok": bool(res.get("ok")), "status": res.get("status"),
                            "error": res.get("error") or res.get("reason"),
                        })
                        akind = str(act.get("action") or "").lower()
                        if akind == "wait":
                            stagnant_steps = 0
                            consecutive_no_change = 0
                        else:
                            active_non_wait_steps += 1
                            stagnant_steps += 1
                        if akind == "scroll":
                            consecutive_scrolls += 1
                        elif akind != "wait":
                            consecutive_scrolls = 0
                        if akind in ("click", "double_click", "click_type", "type", "key"):
                            did_interactive = True
                        if akind in ("click_type", "type"):
                            did_type = True
                            type_count += 1

                        if res.get("status") == "done":
                            claimed_summary = str(res.get("summary", ""))
                            if cfg.verify_done and verify_rejects < 4:
                                v_path = os.path.join(tmpdir, f"fv-ver-{idx}-{verify_rejects}.jpg")
                                fv_vw, fv_vq, _, _ = _adaptive_vision_budget(cfg, _live_slots if "_live_slots" in locals() else 1)
                                if not capture_shm_jpeg(shm_path, v_path, max_width=fv_vw, quality=fv_vq):
                                    rpc_fn("capture", {"target": target, "out_path": v_path, "scale_width": fv_vw, "jpeg_quality": fv_vq, "force": True})
                                if os.path.isfile(v_path):
                                    v_res = fv.verify_done(goal, claimed_summary, v_path, cur_st, actions_done=effective_actions)
                                    fast_verify_calls += 1
                                    if not v_res.get("verified", True):
                                        verify_rejects += 1
                                        hit_page_bottom = False
                                        consecutive_no_change = 0
                                        last_click_no_change = False
                                        prefetch_holder = None
                                        issue = v_res.get("issue") or "Goal not visibly satisfied or blocking modal open"
                                        verify_feedback = f"VERIFY REJECTED: {issue}. Scroll or click visibly to fix before done."
                                        steps_log.append({
                                            "step": idx, "sub": sub_i + 1, "ts_epoch": round(time.time(), 4), "vision": True,
                                            "tier": 1, "subtier": "fast_verify", "action": {"action": "verify_done"},
                                            "result": {"ok": False, "status": "verify_rejected", "issue": issue},
                                        })
                                        _notify_step({
                                            "step": idx, "sub": sub_i + 1, "tier": 1, "subtier": "fast_verify",
                                            "raw_action": "verify_rejected", "latency_ms": v_res.get("_verify_ms"),
                                            "ok": False, "status": "verify_rejected", "error": issue,
                                        })
                                        if (not unlimited and idx >= max_steps) or verify_rejects >= 4:
                                            return {
                                                "ok": False, "status": "failed", "tier": 1, "subtier": "fast_vision",
                                                "reason": f"verify_done_failed: {issue}",
                                                "verify_rejects": verify_rejects, "serial_vision_calls": 0,
                                                "fast_vision_calls": fast_vision_calls, "fast_verify_calls": fast_verify_calls,
                                                "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                                            }
                                        break
                            return {
                                "ok": True, "status": "done", "tier": 1, "subtier": "fast_vision", "target": target,
                                "summary": claimed_summary, "verify_rejects": verify_rejects,
                                "serial_vision_calls": 0, "fast_vision_calls": fast_vision_calls,
                                "fast_verify_calls": fast_verify_calls, "vlm_turns": idx,
                                "steps": steps_log, "visited": visited_pages, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                            }
                        if res.get("status") == "blocked_safety":
                            return {
                                "ok": False, "status": "blocked_safety", "tier": 1, "subtier": "fast_vision",
                                "reason": res.get("reason"), "category": res.get("category"),
                                "serial_vision_calls": 0, "fast_vision_calls": fast_vision_calls,
                                "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                            }
                        if res.get("error") == "input.nack":
                            return {
                                "ok": False, "status": "preempted", "tier": 1, "subtier": "fast_vision",
                                "serial_vision_calls": 0, "fast_vision_calls": fast_vision_calls,
                                "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                            }
                        if res.get("status") == "refused":
                            return {
                                "ok": False, "status": "refused", "tier": 1, "subtier": "fast_vision",
                                "reason": res.get("reason"), "serial_vision_calls": 0,
                                "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                            }
                        if not res.get("ok"):
                            break

                        # Fast SHM settle wakeup after last action in batch (0 wasted 1s stalls!)
                        if sub_i == len(batch_acts) - 1 and akind in ("click", "double_click", "click_type", "type", "key", "scroll"):
                            is_nav = (akind in ("type", "click_type") and bool(act.get("submit") or act.get("enter"))) or (
                                akind == "key" and str(act.get("combo") or "").lower() in ("return", "enter")
                            )
                            if akind == "scroll" and res.get("scroll_stalled"):
                                changed_now = False
                            else:
                                settle = wait_shm_settle(
                                    shm_path, baseline_sig=base_sig, quiet_ms=45.0 if is_nav else 35.0,
                                    max_wait_s=1.00 if is_nav else (0.45 if akind in ("click", "double_click") else 0.14),
                                    no_change_timeout_s=0.45 if is_nav else (0.22 if akind in ("click", "double_click") else 0.08),
                                    poll_ms=15.0,
                                    change_threshold=0.0020 if akind == "scroll" else (0.0006 if akind in ("type", "click_type") else 0.0025),
                                    cancel_event=cancel_event,
                                )
                                changed_now = bool(settle.get("changed", True)) if settle.get("shm") else True
                                if not changed_now and akind in ("click", "double_click", "key"):
                                    st_after = rpc_fn("state", {"target": target, "hud": hud})
                                    if st_after.get("ok"):
                                        t_after, _, _ = _active_window_info(st_after)
                                        if t_after and t_after != win_title_chk:
                                            changed_now = True
                                if akind in ("type", "click_type") and is_native_type_chk and res.get("ok"):
                                    changed_now = True
                            if steps_log:
                                steps_log[-1]["result"]["changed"] = changed_now
                            if changed_now:
                                consecutive_no_change = 0
                                effective_actions += 1
                                if akind in ("type", "click_type"):
                                    stagnant_steps = 0
                                if akind != "scroll" or str(act.get("direction") or "down").lower() == "up":
                                    hit_page_bottom = False
                            else:
                                consecutive_no_change += 1
                                prefetch_holder = None
                            if akind in ("click", "double_click", "type", "click_type") and act.get("x") is not None and act.get("y") is not None:
                                cxy = (int(act["x"]), int(act["y"]))
                                last_click_page = cur_page_sig
                                if not changed_now:
                                    last_click_no_change = True
                                if last_click_xy and abs(cxy[0] - last_click_xy[0]) <= 36 and abs(cxy[1] - last_click_xy[1]) <= 36 and not changed_now:
                                    repeat_click_count += 1
                                    nx = int(round(cxy[0] * 1000.0 / max(1, scr_w)))
                                    ny = int(round(cxy[1] * 1000.0 / max(1, scr_h)))
                                    verify_feedback = f"FAILED: ({nx},{ny}) caused NO change! Pick a DIFFERENT target or scroll."
                                else:
                                    last_click_xy = cxy
                                    repeat_click_count = 0
                            elif akind == "scroll" and not changed_now:
                                if str(act.get("direction") or "down").lower() == "up":
                                    hit_page_bottom = False
                                    verify_feedback = verify_feedback or "PAGE TOP REACHED (scroll up had 0 effect)! Click a visible link, scroll down, or press alt+Left."
                                else:
                                    hit_page_bottom = True
                                    # If we already performed >=2 real actions and reached the true bottom of the page,
                                    # run fast_verify immediately instead of burning another zero-motion action turn at the footer!
                                    if not is_interactive_goal and effective_actions >= 2 and verify_rejects == 0:
                                        v_ok = True
                                        v_iss = ""
                                        if cfg.verify_done:
                                            v_path = os.path.join(tmpdir, f"fv-ver-bot-{idx}.jpg")
                                            fv_bw, fv_bq, _, _ = _adaptive_vision_budget(cfg, _live_slots if "_live_slots" in locals() else 1)
                                            if not capture_shm_jpeg(shm_path, v_path, max_width=fv_bw, quality=fv_bq):
                                                rpc_fn("capture", {"target": target, "out_path": v_path, "scale_width": fv_bw, "jpeg_quality": fv_bq, "force": True})
                                            if os.path.isfile(v_path):
                                                v_res = fv.verify_done(goal, "Completed page inspection", v_path, cur_st, actions_done=effective_actions)
                                                fast_verify_calls += 1
                                                v_ok = bool(v_res.get("verified", True))
                                                v_iss = str(v_res.get("issue") or "")
                                        if v_ok:
                                            return {
                                                "ok": True, "status": "done", "tier": 1, "subtier": "fast_vision", "target": target,
                                                "summary": "Completed page inspection", "verify_rejects": verify_rejects,
                                                "serial_vision_calls": 0, "fast_vision_calls": fast_vision_calls,
                                                "fast_verify_calls": fast_verify_calls, "vlm_turns": idx,
                                                "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                                            }
                                        verify_rejects += 1
                                        hit_page_bottom = False
                                        consecutive_no_change = 0
                                        verify_feedback = f"VERIFY REJECTED: {v_iss or 'incomplete'}. Scroll up or click a link."
                                verify_feedback = verify_feedback or "PAGE BOTTOM REACHED (scroll had 0 effect)! Click a link or return done NOW — do NOT scroll down again."
            return {
                "ok": False, "status": "max_steps", "tier": 1, "subtier": "fast_vision", "target": target,
                "serial_vision_calls": 0, "fast_vision_calls": fast_vision_calls,
                "fast_verify_calls": fast_verify_calls, "vlm_turns": idx,
                "steps": steps_log, "visited": visited_pages, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
            }

        vlm = OpenAIVLMClient(cfg) if cfg.configured else None
        reflex = ReflexGrounderClient(cfg) if cfg.reflex_configured else None
        if reflex is not None and cfg.configured and not endpoint.is_up(endpoint.Server(cfg.reflex_url, cfg.reflex_model, cfg.reflex_api_key)):
            reflex = None  # asleep or gone: the planner does this run alone while it loads for the next one
        force_vision_next = False
        reflex_escalated = False
        vision_calls = 0
        text_only_calls = 0
        reflex_calls = 0
        reflex_ground_calls = 0
        macro_plan_calls = 0
        recover_calls = 0
        consecutive_scrolls = 0
        verify_rejects = 0
        verify_feedback = ""
        last_reflex_xy: tuple[int, int] | None = None
        macro_queue: list[dict] = []
        macro_planned = False
        in_recovery = False
        use_macro_streaming = bool(vlm is not None and reflex is not None and cfg.macro_reflex and not is_reflex_goal(goal))
        loop_limit = max(max_steps, 18) if use_macro_streaming else max_steps
        planner_turns = 0
        with tempfile.TemporaryDirectory(prefix="oma-use-run-") as tmpdir:
            for idx in range(1, loop_limit + 1):
                if cancel_event is not None and cancel_event.is_set():
                    return {
                        "ok": False,
                        "status": "preempted",
                        "tier": 1,
                        "steps": steps_log,
                        "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                    }
                if idx > 1 and not macro_queue:
                    if not (shm_path and os.path.isfile(shm_path)):
                        time.sleep(0.05)  # allow compositor one frame to repaint
                st = rpc_fn("state", {"target": target, "hud": hud})
                if not st.get("ok"):
                    return {"ok": False, "status": "error", "tier": 1, "error": st, "steps": steps_log}
                mons = st.get("monitors") or []
                active_mon = next((m for m in mons if m.get("focused")), mons[0] if mons else {})
                scr_w = int(active_mon.get("width") or 1280)
                scr_h = int(active_mon.get("height") or 720)

                # --- PILLAR 1 FAST PATH: drain queued symbolic macro-plan via batched :8195 Reflex + zero-VLM exec ---
                if macro_queue and reflex is not None:
                    mstep = macro_queue.pop(0)
                    mkind = str(mstep.get("action") or "").strip().lower()
                    cur_ax = (rpc_fn("ax.tree", {"target": target}).get("items") or []) if mkind in ("click_target", "click", "double_click", "right_click", "type") else []
                    base_sig = read_shm_signature(shm_path)

                    if mkind == "click_target" or (mkind == "type" and mstep.get("target")):
                        target_desc = str(mstep.get("target") or mstep.get("description") or "").strip()
                        g_path = os.path.join(tmpdir, f"reflex-{idx}.jpg")
                        g_cap = rpc_fn(
                            "capture",
                            {
                                "target": target,
                                "out_path": g_path,
                                "scale_width": cfg.vision_max_width,
                                "jpeg_quality": cfg.jpeg_quality,
                                "force": True,
                            },
                        )
                        if not g_cap.get("ok"):
                            return {"ok": False, "status": "capture_error", "tier": 1, "error": g_cap, "steps": steps_log}
                        vision_calls += 1
                        try:
                            g_act = reflex.ground_click(f"click {target_desc}", g_path, scr_w, scr_h)
                            ref_ms = g_act.get("_vlm_ms")
                            px, py = int(g_act["x"]), int(g_act["y"])
                            reflex_calls += 1
                            reflex_ground_calls += 1
                        except Exception as exc:
                            macro_queue.clear()
                            in_recovery = True
                            force_vision_next = True
                            verify_feedback = f"Reflex grounder failed on target {target_desc!r}: {exc}. Inspect screenshot and proceed."
                            continue

                        click_act = {
                            "action": "double_click" if mstep.get("double") else ("right_click" if mstep.get("button") == "right" else "click"),
                            "x": px,
                            "y": py,
                            "button": str(mstep.get("button") or "left"),
                            "double": bool(mstep.get("double")),
                            "target": target_desc,
                        }
                        # Refresh state fence after Reflex vision round-trip so async page-title updates never trigger spurious fence.stale!
                        st_fresh = rpc_fn("state", {"target": target, "hud": hud})
                        if st_fresh.get("ok"):
                            st = st_fresh
                        res = execute_action(
                            rpc_fn, target, click_act, st, cur_ax, guard,
                            hud=hud, smooth_cursor=eff_smooth, cancel_event=cancel_event,
                        )
                        if res.get("error") == "fence.stale":
                            st_retry = rpc_fn("state", {"target": target, "hud": hud})
                            if st_retry.get("ok"):
                                st = st_retry
                                res = execute_action(
                                    rpc_fn, target, click_act, st, cur_ax, guard,
                                    hud=hud, smooth_cursor=eff_smooth, cancel_event=cancel_event,
                                )
                        if res.get("cancelled") or (cancel_event is not None and cancel_event.is_set()):
                            return {"ok": False, "status": "preempted", "tier": 1, "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2)}
                        steps_log.append({
                            "step": idx, "sub": 1, "ts_epoch": round(time.time(), 4), "vision": True,
                            "tier": 1, "subtier": "reflex_ground", "action": click_act, "result": res,
                        })
                        _notify_step({
                            "step": idx, "sub": 1, "tier": 1, "subtier": "reflex_ground",
                            "raw_action": f"click_target:{target_desc[:32]}", "action": click_act,
                            "target_xy": [px, py], "latency_ms": ref_ms,
                            "ok": bool(res.get("ok")), "status": res.get("status"),
                            "error": res.get("error") or res.get("reason"),
                        })
                        if res.get("status") == "blocked_safety":
                            return {
                                "ok": False, "status": "blocked_safety", "tier": 1,
                                "reason": res.get("reason"), "category": res.get("category"),
                                "vlm_turns": planner_turns, "vision_calls": vision_calls,
                                "reflex_calls": reflex_calls, "reflex_ground_calls": reflex_ground_calls,
                                "macro_plan_calls": macro_plan_calls, "recover_calls": recover_calls,
                                "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                            }
                        if res.get("error") == "input.nack":
                            return {"ok": False, "status": "preempted", "tier": 1, "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2)}
                        if not res.get("ok"):
                            macro_queue.clear()
                            in_recovery = True
                            force_vision_next = True
                            verify_feedback = f"Reflex click on {target_desc!r} failed ({res.get('error')}). Re-inspect screenshot and recover."
                            continue

                        if mkind == "type":
                            time.sleep(0.045)
                            t_act = {"action": "type", "text": str(mstep.get("text") or ""), "submit": bool(mstep.get("submit") or mstep.get("enter"))}
                            t_res = execute_action(rpc_fn, target, t_act, st, cur_ax, guard, hud=hud, smooth_cursor=eff_smooth, cancel_event=cancel_event)
                            steps_log.append({
                                "step": idx, "sub": 2, "ts_epoch": round(time.time(), 4), "vision": False,
                                "tier": 1, "subtier": "reflex_exec", "action": t_act, "result": t_res,
                            })
                            _notify_step({
                                "step": idx, "sub": 2, "tier": 1, "subtier": "reflex_exec",
                                "raw_action": "type", "action": t_act, "latency_ms": 0.0,
                                "ok": bool(t_res.get("ok")), "status": t_res.get("status"),
                                "error": t_res.get("error") or t_res.get("reason"),
                            })
                            if t_res.get("status") == "blocked_safety":
                                return {
                                    "ok": False, "status": "blocked_safety", "tier": 1,
                                    "reason": t_res.get("reason"), "category": t_res.get("category"),
                                    "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                                }
                            wait_shm_settle(
                                shm_path, baseline_sig=base_sig, quiet_ms=120.0,
                                max_wait_s=1.4 if t_act["submit"] else 0.45,
                                no_change_timeout_s=0.36, cancel_event=cancel_event,
                            )
                        else:
                            next_is_type = bool(macro_queue and str(macro_queue[0].get("action") or "").lower() == "type")
                            settle = wait_shm_settle(
                                shm_path, baseline_sig=base_sig, quiet_ms=120.0,
                                max_wait_s=0.30 if next_is_type else 1.4,
                                no_change_timeout_s=0.14 if next_is_type else 0.38,
                                cancel_event=cancel_event,
                            )
                            if settle.get("shm") and not settle.get("changed") and not next_is_type and vlm is not None:
                                macro_queue.clear()
                                in_recovery = True
                                force_vision_next = True
                                verify_feedback = (
                                    f"Reflex click on {target_desc!r} at ({px},{py}) caused zero visible screen change. "
                                    "Inspect the live screenshot, dismiss any blocking modal/popup or click the exact target, and continue."
                                )
                        continue

                    # Pure zero-VLM symbolic step (type, key, scroll, drag, focus, wait, done, refuse)
                    res = execute_action(
                        rpc_fn, target, mstep, st, cur_ax, guard,
                        hud=hud, smooth_cursor=eff_smooth, cancel_event=cancel_event,
                    )
                    if res.get("cancelled") or (cancel_event is not None and cancel_event.is_set()):
                        return {"ok": False, "status": "preempted", "tier": 1, "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2)}
                    steps_log.append({
                        "step": idx, "sub": 1, "ts_epoch": round(time.time(), 4), "vision": False,
                        "tier": 1, "subtier": "reflex_exec", "action": mstep, "result": res,
                    })
                    _notify_step({
                        "step": idx, "sub": 1, "tier": 1, "subtier": "reflex_exec",
                        "raw_action": mkind, "action": mstep,
                        "target_xy": [mstep["x"], mstep["y"]] if "x" in mstep and "y" in mstep else None,
                        "latency_ms": 0.0,
                        "ok": bool(res.get("ok")), "status": res.get("status"),
                        "error": res.get("error") or res.get("reason"),
                    })
                    if res.get("status") == "blocked_safety":
                        return {
                            "ok": False, "status": "blocked_safety", "tier": 1,
                            "reason": res.get("reason"), "category": res.get("category"),
                            "vlm_turns": planner_turns, "vision_calls": vision_calls,
                            "reflex_calls": reflex_calls, "reflex_ground_calls": reflex_ground_calls,
                            "macro_plan_calls": macro_plan_calls, "recover_calls": recover_calls,
                            "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                        }
                    if res.get("status") == "refused":
                        return {
                            "ok": False, "status": "refused", "tier": 1, "reason": res.get("reason"),
                            "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                        }
                    if res.get("status") == "done":
                        claimed_summary = str(res.get("summary", ""))
                        if cfg.verify_done and vlm is not None and cfg.vision_mode != "never" and verify_rejects < 2:
                            wait_shm_settle(shm_path, baseline_sig=base_sig, quiet_ms=110.0, max_wait_s=0.45, no_change_timeout_s=0.14, cancel_event=cancel_event)
                            v_path = os.path.join(tmpdir, f"verify-m-{idx}-{verify_rejects}.jpg")
                            v_cap = rpc_fn("capture", {"target": target, "out_path": v_path, "scale_width": cfg.vision_max_width, "jpeg_quality": cfg.jpeg_quality, "force": True})
                            if v_cap.get("ok") and os.path.isfile(v_path):
                                v_st = rpc_fn("state", {"target": target, "hud": hud})
                                v_res = vlm.verify_done(goal, claimed_summary, v_path, v_st if v_st.get("ok") else st)
                                if not v_res.get("verified", True):
                                    verify_rejects += 1
                                    issue = v_res.get("issue") or "Goal not visibly satisfied or blocking dialog still open"
                                    verify_feedback = (
                                        f"VISUAL VERIFICATION REJECTED DONE: {issue}. "
                                        "Fix this visibly on screen first (dismiss any blocking modal/dialog or correct the result) before calling done!"
                                    )
                                    macro_queue.clear()
                                    in_recovery = True
                                    force_vision_next = True
                                    steps_log.append({
                                        "step": idx, "sub": 1, "ts_epoch": round(time.time(), 4), "vision": True,
                                        "tier": 1, "action": {"action": "verify_done"},
                                        "result": {"ok": False, "status": "verify_rejected", "issue": issue},
                                    })
                                    _notify_step({
                                        "step": idx, "sub": 1, "tier": 1, "subtier": "verify_done",
                                        "raw_action": "verify_rejected", "latency_ms": v_res.get("_verify_ms"),
                                        "ok": False, "status": "verify_rejected", "error": issue,
                                    })
                                    if idx >= loop_limit:
                                        return {
                                            "ok": False, "status": "failed", "tier": 1,
                                            "reason": f"verify_done_failed: {issue}",
                                            "verify_rejects": verify_rejects, "vlm_turns": planner_turns,
                                            "vision_calls": vision_calls, "text_only_calls": text_only_calls,
                                            "reflex_calls": reflex_calls, "reflex_ground_calls": reflex_ground_calls,
                                            "macro_plan_calls": macro_plan_calls, "recover_calls": recover_calls,
                                            "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                                        }
                                    continue
                        return {
                            "ok": True, "status": "done", "tier": 1, "subtier": "macro_reflex", "target": target,
                            "summary": claimed_summary, "verify_rejects": verify_rejects,
                            "vlm_turns": planner_turns, "vision_calls": vision_calls,
                            "text_only_calls": text_only_calls, "reflex_calls": reflex_calls,
                            "reflex_ground_calls": reflex_ground_calls,
                            "macro_plan_calls": macro_plan_calls, "recover_calls": recover_calls,
                            "steps": steps_log, "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                        }
                    if not res.get("ok"):
                        macro_queue.clear()
                        in_recovery = True
                        force_vision_next = True
                        verify_feedback = f"Macro step {mkind} failed ({res.get('error')}). Re-inspect screenshot and recover."
                        continue
                    if mkind in ("type", "key", "scroll"):
                        is_nav = (mkind == "type" and bool(mstep.get("submit") or mstep.get("enter"))) or (
                            mkind == "key" and str(mstep.get("combo") or "").lower() in ("return", "enter")
                        )
                        wait_shm_settle(
                            shm_path, baseline_sig=base_sig, quiet_ms=120.0,
                            max_wait_s=1.4 if is_nav else 0.45,
                            no_change_timeout_s=0.36 if is_nav else 0.16,
                            cancel_event=cancel_event,
                        )
                    continue

                if planner_turns >= max_steps:
                    break

                ax_res = rpc_fn("ax.tree", {"target": target})
                ax_items = ax_res.get("items") or []

                use_vision = should_use_vision(st, ax_items, vision_mode=cfg.vision_mode, force_vision=force_vision_next or (use_macro_streaming and not macro_planned))
                force_vision_next = False
                frame_path = ""
                page_text = ""
                if use_vision:
                    frame_path = os.path.join(tmpdir, f"step-{idx}.jpg")
                    cap = rpc_fn(
                        "capture",
                        {
                            "target": target,
                            "out_path": frame_path,
                            "scale_width": cfg.vision_max_width,
                            "jpeg_quality": cfg.jpeg_quality,
                            "force": True,
                        },
                    )
                    if not cap.get("ok"):
                        return {"ok": False, "status": "capture_error", "tier": 1, "error": cap, "steps": steps_log}
                    vision_calls += 1
                else:
                    text_only_calls += 1
                    try:
                        txt_res = rpc_fn("ax.text", {"target": target, "limit": 80})
                        page_text = _flatten_ax_text(txt_res, max_chars=1200)
                    except Exception:
                        page_text = ""

                # 2-tier Reflex routing: (a) direct single-click reflex goal, OR (b) macro-plan once -> batched :8195 execution
                used_reflex = False
                step_subtier = "vlm_vision" if use_vision else "vlm_ax"
                has_windows = bool(st.get("windows"))
                if reflex is not None and use_vision and frame_path and not reflex_escalated and ((has_windows and is_reflex_goal(goal)) or vlm is None):
                    try:
                        raw_act = reflex.ground_click(goal, frame_path, scr_w, scr_h)
                        xy = (int(raw_act.get("x", -1)), int(raw_act.get("y", -1)))
                        if last_reflex_xy is not None and abs(xy[0] - last_reflex_xy[0]) <= 4 and abs(xy[1] - last_reflex_xy[1]) <= 4 and vlm is not None:
                            reflex_escalated = True
                        else:
                            last_reflex_xy = xy
                            reflex_calls += 1
                            used_reflex = True
                            step_subtier = "reflex"
                    except Exception:
                        if vlm is None:
                            raise
                        reflex_escalated = True

                if not used_reflex and use_macro_streaming and not macro_planned:
                    assert vlm is not None
                    macro_planned = True
                    planner_turns += 1
                    macro_plan_calls += 1
                    plan_raw = vlm.plan_macro(
                        goal, st, ax_items=ax_items, image_path=frame_path, max_steps=min(8, max_steps),
                    )
                    parsed_steps = parse_macro_plan(plan_raw, max_items=8)
                    _notify_step({
                        "step": idx, "sub": 1, "tier": 1, "subtier": "planner_macro",
                        "raw_action": "plan_macro",
                        "latency_ms": plan_raw.get("_vlm_ms"),
                        "ok": True, "status": f"planned:{len(parsed_steps)}" if parsed_steps else "direct",
                    })
                    if parsed_steps:
                        macro_queue.extend(parsed_steps)
                        steps_log.append({
                            "step": idx, "sub": 1, "ts_epoch": round(time.time(), 4), "vision": use_vision,
                            "tier": 1, "subtier": "planner_macro",
                            "action": {"action": "plan_macro", "count": len(parsed_steps)},
                            "result": {"ok": True, "steps": len(parsed_steps)},
                        })
                        continue
                    raw_act = plan_raw
                    step_subtier = "planner_macro"
                elif not used_reflex:
                    assert vlm is not None
                    planner_turns += 1
                    if in_recovery or macro_planned:
                        recover_calls += 1
                        step_subtier = "planner_recover"
                    step_hint = ""
                    if verify_feedback:
                        step_hint = verify_feedback
                        verify_feedback = ""
                    elif planner_turns >= max_steps - 2:
                        step_hint = f"Step {planner_turns}/{max_steps}: conclude now and return done with a concise factual summary of what you observed (ensure no modals are blocking)."
                    elif consecutive_scrolls >= 3:
                        step_hint = "You have scrolled several times; if you already see the requested facts or reached the page bottom with no blocking modals, return done with a concise factual summary now."
                    raw_act = vlm.next_action(
                        goal,
                        planner_turns,
                        st,
                        ax_items,
                        steps_log,
                        image_path=frame_path,
                        page_text=page_text,
                        max_steps=max_steps,
                        hint=step_hint,
                    )
                    if use_macro_streaming:
                        rec_steps = parse_macro_plan(raw_act, max_items=6)
                        if rec_steps:
                            in_recovery = False
                            macro_queue.extend(rec_steps)
                            _notify_step({
                                "step": idx, "sub": 1, "tier": 1, "subtier": "planner_recover",
                                "raw_action": "plan_recover", "latency_ms": raw_act.get("_vlm_ms"),
                                "ok": True, "status": f"planned:{len(rec_steps)}",
                            })
                            continue

                batch_acts, _ = parse_vlm_actions(raw_act, max_batch=cfg.max_batch_actions)
                if not batch_acts:
                    return {"ok": False, "status": "error", "tier": 1, "error": {"error": "empty_vlm_action", "raw": raw_act}, "steps": steps_log}

                def _focused_win_key(s: dict) -> tuple[str, str]:
                    for w in s.get("windows") or []:
                        if w.get("focused"):
                            return (str(w.get("id") or w.get("address") or ""), str(w.get("class") or w.get("app_id") or ""))
                    return ("", "")

                cur_st = st
                cur_ax = ax_items
                batch_win_key = _focused_win_key(cur_st)
                prev_kind = ""

                for sub_i, act in enumerate(batch_acts):
                    if cancel_event is not None and cancel_event.is_set():
                        return {
                            "ok": False,
                            "status": "preempted",
                            "tier": 1,
                            "steps": steps_log,
                            "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                        }
                    if str(act.get("action") or "").lower() == "need_vision":
                        force_vision_next = True
                        steps_log.append({
                            "step": idx, "sub": sub_i + 1, "ts_epoch": round(time.time(), 4), "vision": use_vision,
                            "tier": 1, "action": act, "result": {"ok": True, "status": "escalate_vision"},
                        })
                        break
                    if sub_i > 0:
                        time.sleep(0.025 if str(act.get("action") or "").lower() == "drag" else 0.035)
                        st_next = rpc_fn("state", {"target": target, "hud": hud})
                        if not st_next.get("ok"):
                            break
                        next_win_key = _focused_win_key(st_next)
                        if prev_kind != "focus" and next_win_key != batch_win_key:
                            steps_log.append({
                                "step": idx, "sub": sub_i + 1, "ts_epoch": round(time.time(), 4), "vision": use_vision,
                                "tier": 1, "action": act,
                                "result": {"ok": False, "status": "batch_aborted_focus_changed"},
                            })
                            break
                        cur_st = st_next
                        need_ax_refresh = bool(act.get("ref") is not None or act.get("name") or act.get("into"))
                        if need_ax_refresh and prev_kind in ("click", "double_click", "key"):
                            cur_ax = rpc_fn("ax.tree", {"target": target}).get("items") or cur_ax

                    base_sig = read_shm_signature(shm_path) if sub_i == len(batch_acts) - 1 else b""
                    res = execute_action(
                        rpc_fn, target, act, cur_st, cur_ax, guard,
                        hud=hud, smooth_cursor=eff_smooth, cancel_event=cancel_event,
                    )
                    if res.get("cancelled") or (cancel_event is not None and cancel_event.is_set()):
                        return {
                            "ok": False,
                            "status": "preempted",
                            "tier": 1,
                            "steps": steps_log,
                            "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                        }
                    steps_log.append({
                        "step": idx, "sub": sub_i + 1, "ts_epoch": round(time.time(), 4), "vision": use_vision,
                        "tier": 1, "subtier": step_subtier, "action": act, "result": res,
                    })
                    _notify_step({
                        "step": idx,
                        "sub": sub_i + 1,
                        "tier": 1,
                        "subtier": step_subtier,
                        "raw_action": str(act.get("action") or ""),
                        "action": act,
                        "target_xy": [act["x"], act["y"]] if "x" in act and "y" in act else None,
                        "latency_ms": raw_act.get("_vlm_ms"),
                        "ok": bool(res.get("ok")),
                        "status": res.get("status"),
                        "error": res.get("error") or res.get("reason"),
                    })
                    prev_kind = str(act.get("action") or "").lower()
                    if prev_kind == "scroll":
                        force_vision_next = True
                        consecutive_scrolls += 1
                    elif prev_kind != "wait":
                        consecutive_scrolls = 0

                    if used_reflex and res.get("ok") and is_reflex_goal(goal):
                        return {
                            "ok": True,
                            "status": "done",
                            "tier": 1,
                            "subtier": "reflex",
                            "target": target,
                            "summary": f"reflex click ({act.get('x')},{act.get('y')})",
                            "vlm_turns": idx,
                            "vision_calls": vision_calls,
                            "text_only_calls": text_only_calls,
                            "reflex_calls": reflex_calls,
                            "steps": steps_log,
                            "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                        }
                    if res.get("status") == "done":
                        claimed_summary = str(res.get("summary", ""))
                        if (
                            cfg.verify_done
                            and vlm is not None
                            and cfg.vision_mode != "never"
                            and verify_rejects < 2
                        ):
                            wait_shm_settle(shm_path, baseline_sig=base_sig, quiet_ms=100.0, max_wait_s=0.4, no_change_timeout_s=0.1, cancel_event=cancel_event)
                            v_path = os.path.join(tmpdir, f"verify-{idx}-{verify_rejects}.jpg")
                            v_cap = rpc_fn(
                                "capture",
                                {
                                    "target": target,
                                    "out_path": v_path,
                                    "scale_width": cfg.vision_max_width,
                                    "jpeg_quality": cfg.jpeg_quality,
                                    "force": True,
                                },
                            )
                            if v_cap.get("ok") and os.path.isfile(v_path):
                                v_st = rpc_fn("state", {"target": target, "hud": hud})
                                v_res = vlm.verify_done(goal, claimed_summary, v_path, v_st if v_st.get("ok") else cur_st)
                                if not v_res.get("verified", True):
                                    verify_rejects += 1
                                    issue = v_res.get("issue") or "Goal not visibly satisfied or blocking dialog still open"
                                    verify_feedback = (
                                        f"VISUAL VERIFICATION REJECTED DONE: {issue}. "
                                        "Fix this visibly on screen first (dismiss any blocking modal/dialog or correct the result) before calling done!"
                                    )
                                    in_recovery = True
                                    force_vision_next = True
                                    steps_log.append({
                                        "step": idx, "sub": sub_i + 1, "ts_epoch": round(time.time(), 4), "vision": True,
                                        "tier": 1, "action": {"action": "verify_done"},
                                        "result": {"ok": False, "status": "verify_rejected", "issue": issue},
                                    })
                                    _notify_step({
                                        "step": idx,
                                        "sub": sub_i + 1,
                                        "tier": 1,
                                        "subtier": "verify_done",
                                        "raw_action": "verify_rejected",
                                        "latency_ms": v_res.get("_verify_ms"),
                                        "ok": False,
                                        "status": "verify_rejected",
                                        "error": issue,
                                    })
                                    if planner_turns >= max_steps or idx >= loop_limit:
                                        return {
                                            "ok": False,
                                            "status": "failed",
                                            "tier": 1,
                                            "reason": f"verify_done_failed: {issue}",
                                            "verify_rejects": verify_rejects,
                                            "vlm_turns": planner_turns,
                                            "vision_calls": vision_calls,
                                            "text_only_calls": text_only_calls,
                                            "reflex_calls": reflex_calls,
                                            "reflex_ground_calls": reflex_ground_calls,
                                            "macro_plan_calls": macro_plan_calls,
                                            "recover_calls": recover_calls,
                                            "steps": steps_log,
                                            "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                                        }
                                    break
                        return {
                            "ok": True,
                            "status": "done",
                            "tier": 1,
                            "target": target,
                            "summary": claimed_summary,
                            "verify_rejects": verify_rejects,
                            "vlm_turns": planner_turns,
                            "vision_calls": vision_calls,
                            "text_only_calls": text_only_calls,
                            "reflex_calls": reflex_calls,
                            "reflex_ground_calls": reflex_ground_calls,
                            "macro_plan_calls": macro_plan_calls,
                            "recover_calls": recover_calls,
                            "steps": steps_log,
                            "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                        }
                    if res.get("status") == "blocked_safety":
                        return {
                            "ok": False,
                            "status": "blocked_safety",
                            "tier": 1,
                            "reason": res.get("reason"),
                            "category": res.get("category"),
                            "vlm_turns": planner_turns,
                            "vision_calls": vision_calls,
                            "text_only_calls": text_only_calls,
                            "steps": steps_log,
                            "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                        }
                    if res.get("error") == "input.nack":
                        return {
                            "ok": False,
                            "status": "preempted",
                            "tier": 1,
                            "vlm_turns": planner_turns,
                            "steps": steps_log,
                            "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                        }
                    if res.get("status") == "refused":
                        return {
                            "ok": False,
                            "status": "refused",
                            "tier": 1,
                            "reason": res.get("reason"),
                            "vlm_turns": planner_turns,
                            "steps": steps_log,
                            "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
                        }
                    if res.get("error") == "fence.stale" or not res.get("ok"):
                        break
                    if sub_i == len(batch_acts) - 1 and prev_kind in ("click", "double_click", "type", "key", "scroll"):
                        wait_shm_settle(
                            shm_path, baseline_sig=base_sig, quiet_ms=120.0,
                            max_wait_s=0.9, no_change_timeout_s=0.28, cancel_event=cancel_event,
                        )
        return {
            "ok": False,
            "status": "max_steps",
            "tier": 1,
            "target": target,
            "vlm_turns": planner_turns,
            "vision_calls": vision_calls,
            "text_only_calls": text_only_calls,
            "reflex_calls": reflex_calls,
            "reflex_ground_calls": reflex_ground_calls,
            "macro_plan_calls": macro_plan_calls,
            "recover_calls": recover_calls,
            "steps": steps_log,
            "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
        }
    except StopBoundary as stop:
        return {
            "ok": True,
            "status": "stopped_at_boundary",
            "target": target,
            "summary": str(stop),
            "stopped_before": stop.stop_before,
            "target_label": stop.hit,
            "steps": steps_log,
            "total_ms": round((time.monotonic() - t_start) * 1000.0, 2),
        }
    finally:
        if is_live:
            rpc_fn("preempt.disarm", {"target": target})
            if hud:
                rpc_fn("hud.clear", {"target": target})


def _parse_allow_list(raw_values: list[str] | None) -> list[str]:
    out: list[str] = []
    for item in raw_values or []:
        for part in str(item).split(","):
            c = part.strip().lower()
            if not c:
                continue
            if c not in SAFETY_CATEGORIES:
                raise SystemExit(
                    f"oma-use: unknown safety category '{c}' (expected one of: {', '.join(SAFETY_CATEGORIES)})"
                )
            if c in PERMANENTLY_GATED_CATEGORIES:
                raise SystemExit(
                    "oma-use: 'privilege' (sudo / root) cannot be enabled via --allow; pass --confirm-irreversible explicitly."
                )
            if c not in out:
                out.append(c)
    return out


def policy_main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="oma-use policy",
        description="Safe defaults out of the box. Your machine, your policy.",
    )
    ap.add_argument("--config", default=None, help="Path to config.toml (default: ~/.config/oma-use/config.toml)")
    sub = ap.add_subparsers(dest="cmd")

    p_show = sub.add_parser("show", help="Show active safety policy and allowlists")
    p_show.add_argument("-j", "--json", action="store_true", help="Output JSON")

    p_allow = sub.add_parser("allow", help="Allow a category globally or for a specific domain/app")
    p_allow.add_argument("category", help=f"Category: {', '.join(SAFETY_CATEGORIES)}")
    p_allow.add_argument("target", nargs="?", default=None, help="Optional domain or app allowlist entry (e.g. localhost, github.com, amazon.com)")

    p_deny = sub.add_parser("deny", help="Deny a category or remove a domain/app from its allowlist")
    p_deny.add_argument("category", help=f"Category: {', '.join(SAFETY_CATEGORIES)}")
    p_deny.add_argument("target", nargs="?", default=None, help="Optional domain or app to remove from the allowlist")

    p_apps = sub.add_parser("apps", help="Sites and apps you always allow `oma-use mcp --allow-act` to act in")
    p_apps.add_argument("-j", "--json", action="store_true", help="Output JSON")
    p_forget = sub.add_parser("forget", help="Ask again before an MCP client acts in this site or app")
    p_forget.add_argument("app", help="As `oma-use policy apps` lists it, or 'all'")

    sub.add_parser("reset", help="Reset safety policy to safe defaults (all 'ask', empty allowlists)")

    args = ap.parse_args(argv)
    cmd = args.cmd or "show"
    cfg_file = default_config_path(args.config)
    pol = load_safety_policy(config_path=cfg_file)

    if cmd == "show":
        if getattr(args, "json", False):
            print(json.dumps({"config": cfg_file, **pol.to_dict()}, indent=2))
            return 0
        print(f"oma-use safety policy ({cfg_file})")
        print("Safe defaults out of the box. Your machine, your policy.\n")
        for cat in SAFETY_CATEGORIES:
            mode = pol.modes[cat]
            extras: list[str] = []
            if cat in PERMANENTLY_GATED_CATEGORIES:
                extras.append("always gated (cannot set allow)")
            if cat in pol.allow:
                extras.append("allow: " + ", ".join(pol.allow[cat]))
            suffix = f"  ({'; '.join(extras)})" if extras else ""
            print(f"  {cat:<12} {mode:<6}{suffix}")
        print("\nLocal reading, copying, and verbatim transcription are never blocked.")
        return 0

    if cmd == "reset":
        fresh = SafetyPolicy.default()
        save_safety_policy(fresh, config_path=cfg_file, keep_guard=False)
        print(f"Reset safety policy to defaults ('ask') in {cfg_file}")
        return 0

    if cmd in ("apps", "forget"):
        import oma_use_approval as approval
        if cmd == "forget":
            gone = approval.forget_app(args.app)
            print(f"Forgot {', '.join(gone)}" if gone else f"oma-use policy: '{args.app}' is not on the list", file=sys.stdout if gone else sys.stderr)
            return 0 if gone else 1
        apps = approval.allowed_apps()
        print(json.dumps(apps) if args.json else "\n".join(apps) or "None. Each site and app is asked about the first time.")
        return 0

    cat = str(args.category).strip().lower()
    if cat not in SAFETY_CATEGORIES:
        print(
            f"oma-use policy: unknown category '{cat}' (choose from: {', '.join(SAFETY_CATEGORIES)})",
            file=sys.stderr,
        )
        return 2

    if cmd == "allow":
        if cat in PERMANENTLY_GATED_CATEGORIES:
            print(
                "oma-use policy: refused — 'privilege' (sudo / root / admin escalation) is permanently gated "
                "and cannot be allowed in config.toml. Pass --confirm-irreversible per run instead.",
                file=sys.stderr,
            )
            return 2
        if args.target:
            scope = _normalize_scope(args.target)
            if not scope:
                print("oma-use policy: empty domain/app target", file=sys.stderr)
                return 2
            cur = list(pol.allow.get(cat) or [])
            if scope not in cur:
                cur.append(scope)
            pol.allow[cat] = cur
            # If category was explicitly denied, move back to 'ask' so the domain allowlist takes effect
            if pol.modes.get(cat) == "deny":
                pol.modes[cat] = "ask"
            save_safety_policy(pol, config_path=cfg_file)
            print(f"Allowed '{cat}' for '{scope}' in {cfg_file}")
        else:
            pol.modes[cat] = "allow"
            save_safety_policy(pol, config_path=cfg_file)
            print(f"Allowed '{cat}' globally in {cfg_file}")
        return 0

    if cmd == "deny":
        if args.target:
            scope = _normalize_scope(args.target)
            cur = [x for x in (pol.allow.get(cat) or []) if x != scope]
            if cur:
                pol.allow[cat] = cur
            else:
                pol.allow.pop(cat, None)
            save_safety_policy(pol, config_path=cfg_file)
            print(f"Removed '{scope}' from '{cat}' allowlist in {cfg_file}")
        else:
            pol.modes[cat] = "deny"
            pol.allow.pop(cat, None)
            save_safety_policy(pol, config_path=cfg_file)
            print(f"Set '{cat}' = 'deny' in {cfg_file}")
        return 0

    return 2


def main(argv: list[str] | None = None) -> int:
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    if raw_argv and raw_argv[0] == "policy":
        return policy_main(raw_argv[1:])

    ap = argparse.ArgumentParser(
        prog="oma-use run",
        description="Background-first fast-loop desktop runner (Tier-0 grammar + OpenAI-compatible VLM)",
    )
    mode_grp = ap.add_mutually_exclusive_group()
    mode_grp.add_argument("--bg", action="store_true", help="Run in isolated hidden display (default)")
    mode_grp.add_argument("--live", action="store_true", help="Opt-in live Hyprland steering with preemption")
    ap.add_argument("-w", "--workspaces", "--workspace", dest="workspaces", default="", help="Zero-seat live Skydive workspace lease (e.g. 8 or 6,8)")
    ap.add_argument("--stop-before", dest="stop_before", default="", help="Stop cleanly before clicking a matching control (e.g. 'Add To Bag')")
    ap.add_argument("--agent-id", dest="agent_id", default="", help="Named cursor/lease ID for this supervisor run")
    ap.add_argument("--allow-seat-borrow", dest="allow_seat_borrow", action="store_true", help="Only if the person agreed: when nothing else works, switch their screen to that workspace and use their mouse and keyboard for up to 45 s, then switch back (default off)")
    ap.add_argument("--no-notify", dest="no_notify", action="store_true", help="Suppress desktop push notifications on completion/approval/take-a-look")
    ap.add_argument("-S", "--session", default=os.environ.get("OMA_USE_BG_SESSION", "default"), help="bg session name")
    ap.add_argument("--hud", action="store_true", help="Enable click-through layer-shell HUD (live opt-in only)")
    ap.add_argument("--max-steps", type=int, default=None, help="Step cap (default: 24 on a web page, 12 otherwise; 0 = no cap)")
    ap.add_argument("--ask", action="store_true", help="When SafetyGuard stops an action, wait for a person to approve or deny it (--bg only)")
    ap.add_argument("--ask-timeout", type=float, default=120.0, metavar="SEC", help="How long --ask waits before it counts as denied (default 120)")
    ap.add_argument("--show-only", action="store_true", help="Only point: draw a box around what the goal is about for 5 s. Nothing is clicked, typed or scrolled")
    ap.add_argument("--trace", action="store_true", help="Keep a trace of a web page run: prompts, answers and pictures (--bg only)")
    ap.add_argument("--allow", action="append", default=[], help="Per-run category allowlist (e.g. --allow auth or --allow auth,financial)")
    ap.add_argument("--allow-auth", action="store_true", help="Convenience alias for --allow auth")
    ap.add_argument("--confirm-irreversible", action="store_true", help="Confirm irreversible external/system actions for this run")
    cur_grp = ap.add_mutually_exclusive_group()
    cur_grp.add_argument("--smooth-cursor", dest="smooth_cursor", action="store_true", default=None, help="60fps cubic ease-out pointer glide (~80ms, default)")
    cur_grp.add_argument("--instant-cursor", dest="smooth_cursor", action="store_false", help="Instant zero-overhead cursor snap for raw latency benchmarks")
    ap.add_argument("--socket", default=None, help="Custom oma-used socket path")
    ap.add_argument("-j", "--json", action="store_true", help="Output JSON")
    ap.add_argument("goal", nargs="+", help="Goal or deterministic command chain")
    args = ap.parse_args(argv)

    allow_cats = _parse_allow_list(args.allow)
    if args.allow_auth and "auth" not in allow_cats:
        allow_cats.append("auth")

    goal_str = " ".join(args.goal).strip()
    if args.bg and args.workspaces:
        ap.error("--workspaces cannot be combined with --bg")
    mode = "live" if (args.live or args.workspaces) else "bg"
    if mode == "live" and (args.ask or args.trace):
        ap.error("--ask and --trace are for --bg runs")
    approval_fn = recorder = None
    if args.ask:
        from oma_use_bg_cdp import gate_approval

        def waiting(info: dict | None) -> None:
            if info:
                print(f"oma-use run: waiting for approval ({info['category']}): {info['action']} \"{info['label']}\" {info['domain']}\n"
                      f"  oma-use voice approve --gate {info['gate_id']}   or   oma-use voice deny --gate {info['gate_id']}", file=sys.stderr, flush=True)
        approval_fn = gate_approval(args.session, timeout_s=args.ask_timeout, on_wait=waiting)
    if args.trace:
        from oma_use_bg_cdp import session_state_dir
        from oma_use_recorder import LiveSessionRecorder
        recorder = LiveSessionRecorder(root_dir=os.path.join(session_state_dir(args.session), "traces"))
        recorder.start()
    res = run_goal(
        goal=goal_str,
        mode=mode,
        session=args.session,
        hud=bool((args.hud or args.workspaces) and mode == "live"),
        max_steps=args.max_steps,
        confirm_irreversible=args.confirm_irreversible,
        allow_categories=allow_cats,
        sock_path=args.socket,
        smooth_cursor=args.smooth_cursor,
        approval_fn=approval_fn,
        recorder=recorder,
        show_only=args.show_only,
        workspaces=args.workspaces or None,
        stop_before=args.stop_before,
        agent_id=args.agent_id,
        allow_seat_borrow=args.allow_seat_borrow,
        notify=not args.no_notify,
    )
    if recorder is not None:
        res["trace"] = recorder.stop().get("session_dir")
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        status = res.get("status", "unknown")
        ms = res.get("total_ms", 0)
        if res.get("ok"):
            lane = res.get("lane") or f"tier-{res.get('tier')}"
            tgt = f"ws:{','.join(str(w) for w in res['workspaces'])}" if res.get("workspaces") else res.get("target")
            print(f"oma-use run [{tgt}] {lane} {status} ({len(res.get('steps', []))} steps, {ms}ms)")
            if res.get("summary"):
                print(res["summary"])
        else:
            print(f"oma-use run [{status}]: {res.get('reason') or res.get('error')}", file=sys.stderr)
    if res.get("ok"):
        return 0
    if res.get("status") == "blocked_safety":
        return 3
    if res.get("status") in ("preempted", "yielded_to_user"):
        return 4
    if res.get("status") == "lease_busy":
        return 5
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
