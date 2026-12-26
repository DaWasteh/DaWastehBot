"""Client & Auto-Discovery für den lokalen AutoTuner Control API Gateway.

Liest das lokale Discovery-Dokument ``~/.autotuner/control_api.json`` (oder
``$AUTOTUNER_DATA_DIR/control_api.json``), ohne dessen Bearer-Token jemals in
Dateien oder Logs von DaWastehBot zu duplizieren.

Ermöglicht:
- Zero-Config-Anbindung an das aktuell im AutoTuner laufende Modell (z. B. ``Qwen4-35B-A3B``)
- Auslesen von Live-Status, aktivem Modell und AutoTuner-Sampling-Werten
  (``temperature``, ``top_p``, ``top_k``, ``min_p``, ``repeat_penalty``, ``thinking``)
- Modellkatalog & Runtimes abfragen (``/api/v1/models``, ``/api/v1/runtimes``)
- Modelle direkt aus der DaWastehBot-GUI über AutoTuner laden/wechseln/stoppen
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import struct
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

AUTOTUNER_ACTIVE_MODEL_SENTINEL = "@active"
DEFAULT_AUTOTUNER_PORT = 1233

DEVICE_TARGETS: tuple[tuple[str, str], ...] = (
    ("auto", "Auto (VRAM-Automatik)"),
    ("R9700", "R9700 (Radeon AI PRO R9700)"),
    ("RX 9070 XT", "RX 9070 XT (Radeon RX 9070 XT)"),
    ("cpu", "CPU (Nur Prozessor / RAM)"),
)
VALID_DEVICE_TARGETS: frozenset[str] = frozenset(k for k, _ in DEVICE_TARGETS)

CONTEXT_TARGETS: tuple[tuple[str, str], ...] = (
    ("auto", "Auto"),
    ("16k", "16k"),
    ("32k", "32k"),
    ("64k", "64k"),
    ("custom", "[Benutzerdefiniert]"),
)
CONTEXT_PRESET_TOKENS: dict[str, int] = {
    "16k": 16384,
    "32k": 32768,
    "64k": 65536,
}
MIN_CUSTOM_CTX = 2048
MAX_CUSTOM_CTX = 1_048_576
DEFAULT_CUSTOM_CTX = 24576

THINKING_LEVEL_LABELS: dict[str, str] = {
    "default": "Default",
    "off": "Off",
    "on": "On",
    "minimal": "Min",
    "low": "Low",
    "medium": "Med",
    "high": "High",
    "xhigh": "XHigh",
    "extra_high": "XHigh",
    "max": "Max",
}
VALID_THINKING_LEVELS: frozenset[str] = frozenset(THINKING_LEVEL_LABELS.keys())
MULTI_TIER_DISPLAY_ORDER: tuple[str, ...] = (
    "default",
    "off",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
BINARY_DISPLAY_ORDER: tuple[str, ...] = ("default", "off", "on")

_GGUF_SCALAR_SIZES: dict[int, int] = {
    0: 1,  # UINT8
    1: 1,  # INT8
    2: 2,  # UINT16
    3: 2,  # INT16
    4: 4,  # UINT32
    5: 4,  # INT32
    6: 4,  # FLOAT32
    7: 1,  # BOOL
    10: 8,  # UINT64
    11: 8,  # INT64
    12: 8,  # FLOAT64
}
_TEMPLATE_MEM_CACHE: dict[tuple[str, int, int], str] = {}
_AUTOTUNER_META_CACHE: tuple[str, int, int, dict[str, Any]] | None = None


def default_discovery_path() -> Path:
    override = os.environ.get("AUTOTUNER_DATA_DIR", "").strip()
    base = Path(override).expanduser() if override else Path.home() / ".autotuner"
    return base / "control_api.json"


def default_settings_path() -> Path:
    override = os.environ.get("AUTOTUNER_DATA_DIR", "").strip()
    base = Path(override).expanduser() if override else Path.home() / ".autotuner"
    return base / "autotuner_settings.json"


def normalize_device_target(raw: str) -> str:
    """Normalisiert Benutzereingaben / Labels auf ``auto``, ``R9700``, ``RX 9070 XT`` oder ``cpu``."""
    val = str(raw or "").strip().lower()
    if not val or val == "auto" or val.startswith("auto "):
        return "auto"
    compact = val.replace(" ", "").replace("-", "").replace("_", "")
    if "r9700" in compact:
        return "R9700"
    if "9070xt" in compact:
        return "RX 9070 XT"
    if val == "cpu" or val.startswith("cpu ") or val.startswith("cpu("):
        return "cpu"
    return "auto"


def _read_autotuner_settings_dict(settings_path: Path | None = None) -> dict[str, Any]:
    path = settings_path if settings_path is not None else default_settings_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_autotuner_settings_dict(data: dict[str, Any], settings_path: Path | None = None) -> None:
    path = settings_path if settings_path is not None else default_settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=".autotuner_settings_",
            suffix=".tmp",
            delete=False,
        ) as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            tmp_path = Path(fh.name)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def get_forced_device(settings_path: Path | None = None) -> str:
    """Liest das aktuell konfigurierte AutoTuner-Zielgerät (``auto`` / ``R9700`` / ``RX 9070 XT`` / ``cpu``)."""
    data = _read_autotuner_settings_dict(settings_path)
    forced = str(data.get("forced_gpu") or "").strip()
    if forced:
        norm = normalize_device_target(forced)
        if norm in ("R9700", "RX 9070 XT"):
            return norm
    saved_target = str(data.get("pandabot_device_target") or "").strip()
    if saved_target:
        norm = normalize_device_target(saved_target)
        if norm == "cpu":
            return "cpu"
    return "auto"


def set_forced_device(device_target: str, settings_path: Path | None = None) -> str:
    """Persistiert das gewünschte GPU-/CPU-Zielgerät atomar in ``autotuner_settings.json``."""
    target = normalize_device_target(device_target)
    data = _read_autotuner_settings_dict(settings_path)
    data["pandabot_device_target"] = target
    if target in ("R9700", "RX 9070 XT"):
        data["forced_gpu"] = target
    else:
        data.pop("forced_gpu", None)
    _write_autotuner_settings_dict(data, settings_path)
    return target


def try_parse_context_tokens(raw: str | int | None) -> int | None:
    """Parst strikt eine Kontext-Tokenzahl (z. B. ``24576`` oder ``24k``); ``None`` bei Ungültigkeit."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if MIN_CUSTOM_CTX <= raw <= MAX_CUSTOM_CTX else None
    text = str(raw).strip().lower().replace("_", "").replace(" ", "")
    if not text:
        return None
    mult = 1
    if text.endswith("k"):
        mult = 1024
        text = text[:-1].strip()
    try:
        num = float(text)
    except ValueError:
        return None
    tokens = int(round(num * mult))
    if MIN_CUSTOM_CTX <= tokens <= MAX_CUSTOM_CTX:
        return tokens
    return None


def parse_context_tokens(raw: str | int | None, default: int = DEFAULT_CUSTOM_CTX) -> int:
    """Parst eine Kontext-Tokenzahl (inkl. ``24k``) und clampt auf ``[MIN_CUSTOM_CTX, MAX_CUSTOM_CTX]``."""
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return max(MIN_CUSTOM_CTX, min(MAX_CUSTOM_CTX, raw))
    text = str(raw).strip().lower().replace("_", "").replace(" ", "")
    if not text:
        return default
    mult = 1
    if text.endswith("k"):
        mult = 1024
        text = text[:-1].strip()
    try:
        num = float(text)
    except ValueError:
        return default
    tokens = int(round(num * mult))
    return max(MIN_CUSTOM_CTX, min(MAX_CUSTOM_CTX, tokens))


def normalize_context_mode(raw: str) -> str:
    """Normalisiert Kontext-Auswahl auf ``auto``, ``16k``, ``32k``, ``64k`` oder ``custom``."""
    val = str(raw or "").strip().lower()
    if not val or val == "auto":
        return "auto"
    if val in ("16k", "16384"):
        return "16k"
    if val in ("32k", "32768"):
        return "32k"
    if val in ("64k", "65536"):
        return "64k"
    if val in ("custom", "benutzerdefiniert", "[benutzerdefiniert]"):
        return "custom"
    if try_parse_context_tokens(val) is not None:
        return "custom"
    return "auto"


def resolve_context_tokens(mode: str, custom_tokens: int = DEFAULT_CUSTOM_CTX) -> int | None:
    """Liefert die konkrete Token-Grenze oder ``None`` für ``auto``."""
    norm = normalize_context_mode(mode)
    if norm == "auto":
        return None
    if norm in CONTEXT_PRESET_TOKENS:
        return CONTEXT_PRESET_TOKENS[norm]
    return parse_context_tokens(custom_tokens, DEFAULT_CUSTOM_CTX)


def get_forced_context(settings_path: Path | None = None) -> tuple[str, int]:
    """Liest den gespeicherten Kontext-Modus (``auto``/``16k``/``32k``/``64k``/``custom``) und Custom-Tokens."""
    data = _read_autotuner_settings_dict(settings_path)
    mode = normalize_context_mode(str(data.get("pandabot_ctx_mode") or "auto"))
    custom_val = parse_context_tokens(data.get("pandabot_ctx_custom"), DEFAULT_CUSTOM_CTX)
    return mode, custom_val


def set_forced_context(
    ctx_mode: str,
    custom_tokens: int | str | None = None,
    settings_path: Path | None = None,
) -> tuple[str, int | None]:
    """Persistiert das Kontext-Limit atomar in ``autotuner_settings.json``."""
    mode = normalize_context_mode(ctx_mode)
    data = _read_autotuner_settings_dict(settings_path)
    if custom_tokens is not None:
        saved_custom = parse_context_tokens(custom_tokens, DEFAULT_CUSTOM_CTX)
    elif mode == "custom" and ctx_mode.strip().lower() not in (
        "custom",
        "benutzerdefiniert",
        "[benutzerdefiniert]",
    ):
        saved_custom = parse_context_tokens(ctx_mode, DEFAULT_CUSTOM_CTX)
    else:
        saved_custom = parse_context_tokens(data.get("pandabot_ctx_custom"), DEFAULT_CUSTOM_CTX)
    data["pandabot_ctx_mode"] = mode
    data["pandabot_ctx_custom"] = saved_custom
    _write_autotuner_settings_dict(data, settings_path)
    return mode, resolve_context_tokens(mode, saved_custom)


def _is_loopback_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme != "http" or not parsed.hostname or parsed.port is None:
        return False
    host = parsed.hostname.strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class AutoTunerDiscovery:
    """Verbindungsdaten aus ``~/.autotuner/control_api.json``."""

    enabled: bool = False
    base_url: str = f"http://127.0.0.1:{DEFAULT_AUTOTUNER_PORT}"
    port: int = DEFAULT_AUTOTUNER_PORT
    token: str = ""
    version: str = ""
    source_path: str = ""

    @property
    def chat_completions_url(self) -> str:
        return self.base_url.rstrip("/") + "/v1/chat/completions"

    @property
    def models_url(self) -> str:
        return self.base_url.rstrip("/") + "/v1/models"


@dataclass(frozen=True)
class AutoTunerModel:
    """Ein über AutoTuner startbares lokales Modell."""

    id: str
    name: str
    quant: str = ""
    params_b: float = 0.0
    context_window: int = 0
    reasoning: bool = False
    is_moe: bool = False
    runnable: bool = True
    path: str = ""
    architecture: str = ""

    def display_label(self) -> str:
        bits = [self.name]
        if self.quant:
            bits.append(self.quant)
        if self.reasoning:
            bits.append("Thinking")
        return " · ".join(bits)


@dataclass(frozen=True)
class ThinkingCapabilities:
    """Vom GGUF-Chat-Template abgeleitete Thinking-/Reasoning-Fähigkeiten eines Modells."""

    supports_thinking: bool
    is_binary: bool
    can_disable: bool
    levels: tuple[str, ...]
    display_slots: tuple[str, ...]

    def resolve_slot(self, slot: str) -> str | None:
        """Mappt einen Anzeige-Slot (z. B. ``xhigh``) auf den echten Modell-Key oder ``None``."""
        if slot in self.levels:
            return slot
        if slot == "xhigh" and "extra_high" in self.levels:
            return "extra_high"
        return None


def _load_autotuner_metadata_cache(settings_dir: Path | None = None) -> dict[str, Any]:
    global _AUTOTUNER_META_CACHE
    base = settings_dir if settings_dir is not None else default_settings_path().parent
    cache_path = base / "cache" / "model-metadata-v3.json"
    if not cache_path.is_file():
        return {}
    try:
        st = cache_path.stat()
    except OSError:
        return {}
    path_str = str(cache_path)
    if (
        _AUTOTUNER_META_CACHE is not None
        and _AUTOTUNER_META_CACHE[0] == path_str
        and _AUTOTUNER_META_CACHE[1] == st.st_mtime_ns
        and _AUTOTUNER_META_CACHE[2] == st.st_size
    ):
        return _AUTOTUNER_META_CACHE[3]
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        entries = raw.get("entries") if isinstance(raw, dict) else {}
        parsed: dict[str, Any] = entries if isinstance(entries, dict) else {}
    except (OSError, json.JSONDecodeError):
        parsed = {}
    _AUTOTUNER_META_CACHE = (path_str, st.st_mtime_ns, st.st_size, parsed)
    return parsed


def _read_gguf_string(fh: Any) -> str:
    raw_len = fh.read(8)
    if len(raw_len) < 8:
        raise EOFError("Truncated GGUF string length")
    slen = int(struct.unpack("<Q", raw_len)[0])
    if slen > 2 * 1024 * 1024:
        raise ValueError("GGUF string exceeds 2 MiB safety cap")
    data = fh.read(slen)
    if len(data) < slen:
        raise EOFError("Truncated GGUF string payload")
    return data.decode("utf-8", errors="replace")


def _skip_gguf_value(fh: Any, vtype: int) -> None:
    if vtype in _GGUF_SCALAR_SIZES:
        fh.seek(_GGUF_SCALAR_SIZES[vtype], os.SEEK_CUR)
        return
    if vtype == 8:  # STRING
        raw_len = fh.read(8)
        if len(raw_len) < 8:
            raise EOFError("Truncated GGUF string")
        slen = int(struct.unpack("<Q", raw_len)[0])
        fh.seek(slen, os.SEEK_CUR)
        return
    if vtype == 9:  # ARRAY
        hdr = fh.read(12)
        if len(hdr) < 12:
            raise EOFError("Truncated GGUF array header")
        elem_type, count = struct.unpack("<IQ", hdr)
        if elem_type in _GGUF_SCALAR_SIZES:
            fh.seek(count * _GGUF_SCALAR_SIZES[elem_type], os.SEEK_CUR)
            return
        for _ in range(int(count)):
            _skip_gguf_value(fh, int(elem_type))
        return
    raise ValueError(f"Unsupported GGUF value type: {vtype}")


def _read_gguf_chat_template_binary(path: Path) -> str:
    """Liest ``tokenizer.chat_template`` direkt aus dem GGUF-Header (ohne Tensor-Daten)."""
    try:
        with path.open("rb") as fh:
            if fh.read(4) != b"GGUF":
                return ""
            ver_raw = fh.read(4)
            if len(ver_raw) < 4:
                return ""
            version = int(struct.unpack("<I", ver_raw)[0])
            if version not in (2, 3):
                return ""
            counts = fh.read(16)
            if len(counts) < 16:
                return ""
            _n_tensors, n_kv = struct.unpack("<QQ", counts)
            fallback_default = ""
            for _ in range(min(int(n_kv), 4096)):
                key = _read_gguf_string(fh)
                vt_raw = fh.read(4)
                if len(vt_raw) < 4:
                    break
                vtype = int(struct.unpack("<I", vt_raw)[0])
                if key == "tokenizer.chat_template" and vtype == 8:
                    return _read_gguf_string(fh)
                if key == "tokenizer.chat_template.default" and vtype == 8:
                    fallback_default = _read_gguf_string(fh)
                else:
                    _skip_gguf_value(fh, vtype)
            return fallback_default
    except (OSError, EOFError, ValueError, struct.error):
        return ""


def read_gguf_chat_template(model_path: str | Path, *, settings_dir: Path | None = None) -> str:
    """Liest das Jinja2-Chat-Template eines GGUFs (zuerst AutoTuner-Cache, sonst GGUF-Header)."""
    p = Path(model_path)
    if not p.is_file():
        return ""
    try:
        st = p.stat()
        resolved = p.expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return ""
    mem_key = (os.path.normcase(str(resolved)), st.st_size, st.st_mtime_ns)
    if mem_key in _TEMPLATE_MEM_CACHE:
        return _TEMPLATE_MEM_CACHE[mem_key]

    tmpl = ""
    entries = _load_autotuner_metadata_cache(settings_dir)
    if entries:
        ident = f"{mem_key[0]}\0{st.st_size}\0{st.st_mtime_ns}\0parser-10"
        ck = hashlib.sha256(ident.encode("utf-8", errors="surrogatepass")).hexdigest()
        entry = entries.get(ck)
        if isinstance(entry, dict):
            md = entry.get("metadata")
            if isinstance(md, dict):
                raw_t = md.get("tokenizer.chat_template") or md.get(
                    "tokenizer.chat_template.default"
                )
                if isinstance(raw_t, str):
                    tmpl = raw_t
    if not tmpl:
        tmpl = _read_gguf_chat_template_binary(p)
    _TEMPLATE_MEM_CACHE[mem_key] = tmpl
    return tmpl


_EFFORT_TIER_RE = re.compile(r"\b(minimal|low|medium|high|xhigh|extra_high|max)\b")
_QUOTED_EFFORT_TIER_RE = re.compile(r"""['"](minimal|low|medium|high|xhigh|extra_high|max)['"]""")
_QUOTED_OFF_RE = re.compile(r"""['"](?:off|none)['"]""")
_NON_THINKING_HINTS = (
    "embedding",
    "reranker",
    "captioner",
    "instruct-2507",
    "non-thinking",
)


def parse_chat_template_thinking(
    template: str,
    *,
    supports_thinking_hint: bool = False,
    model_name: str = "",
) -> ThinkingCapabilities:
    """Ermittelt aus dem Jinja2-Chat-Template exakt, welche Thinking-Stufen ein Modell unterstützt."""
    name_l = (model_name or "").lower()
    has_effort = bool(re.search(r"\b(?:reasoning_effort|thinking_effort)\b", template))
    has_enable_flag = any(
        k in template for k in ("enable_thinking", "skip_thinking", "thinking_mode")
    )

    if any(h in name_l for h in _NON_THINKING_HINTS) and not has_effort and not has_enable_flag:
        return ThinkingCapabilities(False, False, True, ("off",), ("off",))

    if has_effort:
        lines = template.splitlines()
        picked: list[str] = []
        for idx, ln in enumerate(lines):
            if any(
                w in ln
                for w in (
                    "reasoning_effort",
                    "thinking_effort",
                    "effort_map",
                    "thinking_mode",
                    "thinking_disabled",
                )
            ):
                lo = max(0, idx - 1)
                hi = min(len(lines), idx + 3)
                picked.extend(lines[lo:hi])
        effort_ctx = "\n".join(picked)
        can_disable = has_enable_flag or bool(_QUOTED_OFF_RE.search(effort_ctx))

        # Authoritative Allow-Lists im Template bevorzugen (Maps, not-in-Checks, raise_exception)
        auth_chunks: list[str] = []
        auth_chunks.extend(
            re.findall(r"(?:effort_map|reasoning_effort_map)\s*=\s*\{([^}]+)\}", template)
        )
        auth_chunks.extend(
            re.findall(r"effort\w*\s+(?:not\s+)?in\s*[\(\[]([^\)\]]+)[\)\]]", effort_ctx)
        )
        auth_chunks.extend(
            re.findall(
                r"(?:Supported\s+(?:types|efforts)\s+are|Expected\s+one\s+of:|must\s+be)\s*([^\"'\\)]+)",
                effort_ctx,
                flags=re.IGNORECASE,
            )
        )

        found: set[str] = set()
        if auth_chunks:
            for chunk in auth_chunks:
                found.update(_EFFORT_TIER_RE.findall(chunk))
            # Auch 'else "max"' oder 'elif effort == "medium"' in effort_ctx mitnehmen
            for extra_m in re.findall(
                r"(?:==|else)\s*['\"](minimal|low|medium|high|xhigh|extra_high|max)['\"]",
                effort_ctx,
            ):
                if extra_m == "high" and "resolved_reasoning_effort = 'xhigh'" in effort_ctx:
                    continue
                found.add(extra_m)
        else:
            found.update(_QUOTED_EFFORT_TIER_RE.findall(effort_ctx))

        # Wenn z. B. GPT-OSS nur default="medium" nennt ohne feste Allow-List: Standard Low/Med/High
        if not found or found == {"medium"}:
            found = {"low", "medium", "high"}

        levels_list: list[str] = ["default"]
        if can_disable:
            levels_list.append("off")
        for tier in ("minimal", "low", "medium", "high"):
            if tier in found:
                levels_list.append(tier)
        if "xhigh" in found:
            levels_list.append("xhigh")
        elif "extra_high" in found:
            levels_list.append("extra_high")
        if "max" in found:
            levels_list.append("max")

        display_slots = tuple(
            k for k in MULTI_TIER_DISPLAY_ORDER if k != "minimal" or "minimal" in levels_list
        )
        return ThinkingCapabilities(
            supports_thinking=True,
            is_binary=False,
            can_disable=can_disable,
            levels=tuple(levels_list),
            display_slots=display_slots,
        )

    has_think_markers = has_enable_flag or any(
        m in template
        for m in (
            "<think>",
            "</think>",
            "<|think|>",
            "<|channel>thought",
            "<thought>",
            "reasoning_content",
            "<|START_THINKING|>",
        )
    )
    if has_think_markers or (not template and supports_thinking_hint):
        can_disable = has_enable_flag or (not template)
        levels = ("default", "off", "on") if can_disable else ("default", "on")
        return ThinkingCapabilities(
            supports_thinking=True,
            is_binary=True,
            can_disable=can_disable,
            levels=levels,
            display_slots=BINARY_DISPLAY_ORDER,
        )
    return ThinkingCapabilities(False, False, True, ("off",), ("off",))


def detect_model_thinking_capabilities(
    model: AutoTunerModel | None, *, settings_dir: Path | None = None
) -> ThinkingCapabilities:
    """Bestimmt die Thinking-Stufen eines ``AutoTunerModel`` aus Cache/GGUF-Header."""
    if model is None:
        return ThinkingCapabilities(
            supports_thinking=True,
            is_binary=False,
            can_disable=True,
            levels=("default", "off", "low", "medium", "high", "xhigh", "max"),
            display_slots=tuple(k for k in MULTI_TIER_DISPLAY_ORDER if k != "minimal"),
        )
    tmpl = read_gguf_chat_template(model.path, settings_dir=settings_dir) if model.path else ""
    return parse_chat_template_thinking(
        tmpl, supports_thinking_hint=model.reasoning, model_name=model.name
    )


def normalize_thinking_level(raw: str) -> str:
    val = str(raw or "").strip().lower()
    if not val or val in ("auto", "default"):
        return "default"
    if val in VALID_THINKING_LEVELS:
        return val
    return "default"


def get_forced_thinking(settings_path: Path | None = None) -> str:
    """Liest das zuletzt gewählte Thinking-Level (``default``, ``off``, ``on``, ``low``..``max``)."""
    data = _read_autotuner_settings_dict(settings_path)
    return normalize_thinking_level(str(data.get("pandabot_thinking_level") or "default"))


def set_forced_thinking(level: str, settings_path: Path | None = None) -> str:
    """Persistiert das gewählte Thinking-Level atomar in ``autotuner_settings.json``."""
    norm = normalize_thinking_level(level)
    data = _read_autotuner_settings_dict(settings_path)
    data["pandabot_thinking_level"] = norm
    _write_autotuner_settings_dict(data, settings_path)
    return norm


@dataclass(frozen=True)
class AutoTunerRuntime:
    """Ein auswählbarer llama-server Build/Backend im AutoTuner."""

    id: str
    label: str
    backend: str = "unknown"
    build: str = ""
    is_default: bool = False
    available: bool = True

    def display_label(self) -> str:
        parts = [self.label]
        if self.build:
            parts.append(self.build)
        if self.is_default:
            parts.append("Default")
        return " · ".join(parts)


@dataclass
class AutoTunerStatus:
    """Live-Snapshot von ``GET /api/v1/status``."""

    reachable: bool = False
    status: str = "offline"  # "ready" | "loading" | "idle" | "offline"
    ready: bool = False
    managed_by: str = ""  # "manual" | "api" | ""
    active_model: str = ""
    alias: str = ""
    backend_url: str = ""
    endpoint: str = ""
    active_runtime: str = ""
    thinking: bool | None = None
    reasoning_effort: str = ""
    sampling: dict[str, Any] = field(default_factory=dict)
    ctx_size: int = 0
    active_devices: list[str] = field(default_factory=list)
    gpu_layers: int | None = None
    error: str = ""


def discover_autotuner(discovery_path: str | Path | None = None) -> AutoTunerDiscovery:
    """Liest die AutoTuner Control API Discovery-Datei (strikt Loopback-only)."""
    path = Path(discovery_path) if discovery_path is not None else default_discovery_path()
    env_token = os.environ.get("AUTOTUNER_CONTROL_API_KEY", "").strip()
    env_port_raw = os.environ.get("AUTOTUNER_CONTROL_API_PORT", "").strip()

    if path.is_file():
        try:
            if path.stat().st_size <= 64 * 1024:
                raw = json.loads(path.read_text(encoding="utf-8"))
            else:
                raw = {}
        except (OSError, json.JSONDecodeError):
            raw = {}
        if isinstance(raw, dict):
            enabled = bool(raw.get("enabled", False))
            port = int(raw.get("port") or DEFAULT_AUTOTUNER_PORT)
            base_url = str(raw.get("base_url") or f"http://127.0.0.1:{port}").rstrip("/")
            token = env_token or str(raw.get("token") or "").strip()
            version = str(raw.get("version") or "")
            if _is_loopback_url(base_url):
                return AutoTunerDiscovery(
                    enabled=enabled and bool(token),
                    base_url=base_url,
                    port=port,
                    token=token,
                    version=version,
                    source_path=str(path),
                )

    if env_token:
        try:
            port = int(env_port_raw) if env_port_raw else DEFAULT_AUTOTUNER_PORT
        except ValueError:
            port = DEFAULT_AUTOTUNER_PORT
        return AutoTunerDiscovery(
            enabled=True,
            base_url=f"http://127.0.0.1:{port}",
            port=port,
            token=env_token,
            source_path="env",
        )

    return AutoTunerDiscovery(enabled=False, source_path=str(path))


def _api_request(
    method: str,
    route: str,
    *,
    discovery: AutoTunerDiscovery | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    disc = discovery or discover_autotuner()
    if not disc.enabled or not disc.token:
        raise RuntimeError(
            "AutoTuner Control API nicht aktiv (bitte im AutoTuner unter Einstellungen aktivieren)."
        )
    if not _is_loopback_url(disc.base_url):
        raise RuntimeError(
            "AutoTuner Control API erlaubt aus Sicherheitsgründen nur Loopback-URLs."
        )

    url = disc.base_url.rstrip("/") + route
    headers = {
        "Authorization": f"Bearer {disc.token}",
        "Accept": "application/json",
    }
    data_bytes: bytes | None = None
    if payload is not None:
        data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        try:
            err_json = json.loads(err_body)
            msg = str(err_json.get("error", {}).get("message") or err_body[:200])
        except json.JSONDecodeError:
            msg = err_body[:200] or f"HTTP {exc.code}"
        raise RuntimeError(f"AutoTuner HTTP {exc.code}: {msg}") from exc
    except OSError as exc:
        raise RuntimeError(f"AutoTuner nicht erreichbar ({disc.base_url}): {exc}") from exc

    parsed = json.loads(raw) if raw.strip() else {}
    return parsed if isinstance(parsed, dict) else {}


def fetch_status(
    *, discovery: AutoTunerDiscovery | None = None, timeout: float = 4.0
) -> AutoTunerStatus:
    """Fragt den Live-Status inkl. aktivem Modell und Sampling-Parametern ab."""
    disc = discovery or discover_autotuner()
    if not disc.enabled or not disc.token:
        return AutoTunerStatus(
            reachable=False,
            status="offline",
            endpoint=disc.base_url,
            error="AutoTuner Control API nicht erkannt/aktiv.",
        )
    try:
        data = _api_request("GET", "/api/v1/status", discovery=disc, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return AutoTunerStatus(
            reachable=False,
            status="offline",
            endpoint=disc.base_url,
            error=str(exc),
        )

    raw_launch = data.get("launch")
    launch: dict[str, Any] = raw_launch if isinstance(raw_launch, dict) else {}
    raw_sampling_obj = launch.get("sampling")
    raw_sampling: dict[str, Any] = raw_sampling_obj if isinstance(raw_sampling_obj, dict) else {}
    thinking_val = launch.get("thinking")
    raw_gl = launch.get("gpu_layers")
    gpu_layers = int(raw_gl) if isinstance(raw_gl, int) and not isinstance(raw_gl, bool) else None

    active_devices: list[str] = []
    raw_devices = data.get("devices")
    if isinstance(raw_devices, list):
        for item in raw_devices:
            if isinstance(item, dict):
                dev_name = str(item.get("name") or item.get("device") or "").strip()
                if dev_name:
                    active_devices.append(dev_name)
            elif isinstance(item, str) and item.strip():
                active_devices.append(item.strip())

    return AutoTunerStatus(
        reachable=True,
        status=str(data.get("status") or "idle"),
        ready=bool(data.get("ready", False)),
        managed_by=str(data.get("managed_by") or ""),
        active_model=str(data.get("active_model") or ""),
        alias=str(data.get("alias") or ""),
        backend_url=str(data.get("backend_url") or ""),
        endpoint=str(data.get("endpoint") or disc.base_url),
        active_runtime=str(data.get("active_runtime") or ""),
        thinking=bool(thinking_val) if isinstance(thinking_val, bool) else None,
        reasoning_effort=str(launch.get("reasoning_effort") or ""),
        sampling=dict(raw_sampling),
        ctx_size=int(launch.get("ctx_size") or 0),
        active_devices=active_devices,
        gpu_layers=gpu_layers,
    )


def fetch_models(
    *,
    discovery: AutoTunerDiscovery | None = None,
    runnable_only: bool = True,
    timeout: float = 6.0,
) -> list[AutoTunerModel]:
    """Lädt den lokalen GGUF-Modellkatalog aus AutoTuner."""
    data = _api_request("GET", "/api/v1/models", discovery=discovery, timeout=timeout)
    models: list[AutoTunerModel] = []
    for item in data.get("models", []):
        if not isinstance(item, dict):
            continue
        runnable = bool(item.get("runnable", True))
        if runnable_only and not runnable:
            continue
        mid = str(item.get("id") or "").strip()
        if not mid:
            continue
        models.append(
            AutoTunerModel(
                id=mid,
                name=str(item.get("name") or mid),
                quant=str(item.get("quant") or ""),
                params_b=float(item.get("params_b") or 0.0),
                context_window=int(item.get("context_window") or 0),
                reasoning=bool(item.get("reasoning", False)),
                is_moe=bool(item.get("is_moe", False)),
                runnable=runnable,
                path=str(item.get("path") or ""),
                architecture=str(item.get("architecture") or ""),
            )
        )
    return models


def fetch_runtimes(
    *, discovery: AutoTunerDiscovery | None = None, timeout: float = 6.0
) -> list[AutoTunerRuntime]:
    """Lädt verfügbare llama-server Builds/Backends (Vulkan/HIP/CUDA/...) aus AutoTuner."""
    data = _api_request("GET", "/api/v1/runtimes", discovery=discovery, timeout=timeout)
    runtimes: list[AutoTunerRuntime] = []
    for item in data.get("runtimes", []):
        if not isinstance(item, dict):
            continue
        rid = str(item.get("id") or "").strip()
        if not rid:
            continue
        runtimes.append(
            AutoTunerRuntime(
                id=rid,
                label=str(item.get("label") or rid),
                backend=str(item.get("backend") or "unknown"),
                build=str(item.get("build") or ""),
                is_default=bool(item.get("is_default", False)),
                available=bool(item.get("available", True)),
            )
        )
    return runtimes


def reset_model_override(
    model_id: str,
    *,
    discovery: AutoTunerDiscovery | None = None,
    settings_path: Path | None = None,
) -> None:
    """Setzt temporäre ``custom4``- & Thinking-Overrides für ``model_id`` sauber zurück."""
    raw_cfg = _read_autotuner_settings_dict(settings_path)
    raw_ov = raw_cfg.get("pandabot_override_models")
    ov_map: dict[str, str] = (
        {str(k): str(v) for k, v in raw_ov.items()} if isinstance(raw_ov, dict) else {}
    )
    raw_cpu = raw_cfg.get("pandabot_cpu_models")
    cpu_map: dict[str, str] = (
        {str(k): str(v) for k, v in raw_cpu.items()} if isinstance(raw_cpu, dict) else {}
    )
    raw_th_orig = raw_cfg.get("pandabot_thinking_orig")
    th_orig_map: dict[str, bool] = (
        {str(k): bool(v) for k, v in raw_th_orig.items()} if isinstance(raw_th_orig, dict) else {}
    )
    prev_slot = ov_map.pop(model_id, None) or cpu_map.pop(model_id, None)
    cpu_map.pop(model_id, None)
    orig_thinking = th_orig_map.pop(model_id, None)
    quoted_id = quote(model_id, safe="")
    try:
        _api_request(
            "POST",
            f"/api/v1/models/{quoted_id}/settings/reset",
            discovery=discovery,
            payload={"profile_slot": "custom4"},
            timeout=10.0,
        )
    except RuntimeError:
        pass
    restore_patch: dict[str, Any] = {}
    if prev_slot in ("custom1", "custom2", "custom3"):
        restore_patch["profile_slot"] = prev_slot
    if orig_thinking is not None:
        restore_patch["launch_options"] = {"thinking": orig_thinking}
    if restore_patch:
        try:
            _api_request(
                "POST",
                f"/api/v1/models/{quoted_id}/settings",
                discovery=discovery,
                payload=restore_patch,
                timeout=10.0,
            )
        except RuntimeError:
            pass
    if ov_map:
        raw_cfg["pandabot_override_models"] = ov_map
    else:
        raw_cfg.pop("pandabot_override_models", None)
    if cpu_map:
        raw_cfg["pandabot_cpu_models"] = cpu_map
    else:
        raw_cfg.pop("pandabot_cpu_models", None)
    if th_orig_map:
        raw_cfg["pandabot_thinking_orig"] = th_orig_map
    else:
        raw_cfg.pop("pandabot_thinking_orig", None)
    _write_autotuner_settings_dict(raw_cfg, settings_path)


def switch_model(
    model_id: str,
    *,
    runtime_id: str = "",
    device_target: str = "",
    ctx_mode: str = "",
    ctx_tokens: int | None = None,
    thinking_level: str = "",
    force_restart: bool = False,
    timeout_s: float = 600.0,
    discovery: AutoTunerDiscovery | None = None,
    settings_path: Path | None = None,
) -> dict[str, Any]:
    """Lädt oder wechselt ein Modell über AutoTuner (``POST /api/v1/switch``).

    Unterstützt optionales GPU-/CPU-Pinning (``device_target``), Kontext-Limit
    (``ctx_mode`` / ``ctx_tokens``) sowie Thinking-Level (``thinking_level``:
    ``default``, ``off``, ``on``, ``minimal``, ``low``, ``medium``, ``high``,
    ``xhigh``, ``extra_high``, ``max``).
    """
    payload: dict[str, Any] = {"model_id": model_id, "timeout_s": timeout_s}
    if runtime_id.strip():
        payload["runtime_id"] = runtime_id.strip()
    if force_restart:
        payload["force_restart"] = True

    has_override_arg = bool(
        device_target.strip()
        or ctx_mode.strip()
        or ctx_tokens is not None
        or thinking_level.strip()
    )
    if has_override_arg:
        payload["force_restart"] = True
        target_dev = (
            set_forced_device(device_target, settings_path=settings_path)
            if device_target.strip()
            else get_forced_device(settings_path=settings_path)
        )

        if ctx_mode.strip():
            _, eff_ctx = set_forced_context(
                ctx_mode, custom_tokens=ctx_tokens, settings_path=settings_path
            )
        elif ctx_tokens is not None:
            if ctx_tokens <= 0:
                _, eff_ctx = set_forced_context("auto", settings_path=settings_path)
            else:
                matched = next(
                    (k for k, v in CONTEXT_PRESET_TOKENS.items() if v == ctx_tokens), "custom"
                )
                _, eff_ctx = set_forced_context(
                    matched, custom_tokens=ctx_tokens, settings_path=settings_path
                )
        else:
            m_cur, c_cur = get_forced_context(settings_path=settings_path)
            eff_ctx = resolve_context_tokens(m_cur, c_cur)

        eff_think = (
            set_forced_thinking(thinking_level, settings_path=settings_path)
            if thinking_level.strip()
            else get_forced_thinking(settings_path=settings_path)
        )

        raw_cfg = _read_autotuner_settings_dict(settings_path)
        raw_ov = raw_cfg.get("pandabot_override_models")
        ov_map: dict[str, str] = (
            {str(k): str(v) for k, v in raw_ov.items()} if isinstance(raw_ov, dict) else {}
        )
        raw_cpu = raw_cfg.get("pandabot_cpu_models")
        cpu_map: dict[str, str] = (
            {str(k): str(v) for k, v in raw_cpu.items()} if isinstance(raw_cpu, dict) else {}
        )
        raw_th_orig = raw_cfg.get("pandabot_thinking_orig")
        th_orig_map: dict[str, bool] = (
            {str(k): bool(v) for k, v in raw_th_orig.items()}
            if isinstance(raw_th_orig, dict)
            else {}
        )
        quoted_id = quote(model_id, safe="")
        tracked_prev = ov_map.get(model_id) or cpu_map.get(model_id)

        if tracked_prev is not None:
            try:
                _api_request(
                    "POST",
                    f"/api/v1/models/{quoted_id}/settings/reset",
                    discovery=discovery,
                    payload={"profile_slot": "custom4"},
                    timeout=10.0,
                )
            except RuntimeError:
                pass

        needs_override = target_dev == "cpu" or eff_ctx is not None or eff_think != "default"
        if needs_override:
            prev_slot = tracked_prev
            need_settings_probe = prev_slot is None or (
                eff_think != "default" and model_id not in th_orig_map
            )
            cur_settings: dict[str, Any] = {}
            if need_settings_probe:
                try:
                    cur_settings = _api_request(
                        "GET",
                        f"/api/v1/models/{quoted_id}/settings",
                        discovery=discovery,
                        timeout=5.0,
                    )
                except RuntimeError:
                    cur_settings = {}
            if prev_slot is None:
                slot_val = str(cur_settings.get("profile_slot") or "").strip()
                prev_slot = slot_val if slot_val and slot_val != "custom4" else "auto"
            if eff_think != "default" and model_id not in th_orig_map:
                raw_lo = cur_settings.get("launch_options")
                if isinstance(raw_lo, dict) and isinstance(raw_lo.get("thinking"), bool):
                    th_orig_map[model_id] = bool(raw_lo["thinking"])
            elif eff_think == "default" and model_id in th_orig_map:
                orig_th = th_orig_map.pop(model_id)
                try:
                    _api_request(
                        "POST",
                        f"/api/v1/models/{quoted_id}/settings",
                        discovery=discovery,
                        payload={"launch_options": {"thinking": orig_th}},
                        timeout=10.0,
                    )
                except RuntimeError:
                    pass

            ov_map[model_id] = prev_slot
            raw_cfg["pandabot_override_models"] = ov_map
            if target_dev == "cpu":
                cpu_map[model_id] = prev_slot
                raw_cfg["pandabot_cpu_models"] = cpu_map
            else:
                cpu_map.pop(model_id, None)
                if cpu_map:
                    raw_cfg["pandabot_cpu_models"] = cpu_map
                else:
                    raw_cfg.pop("pandabot_cpu_models", None)
            if th_orig_map:
                raw_cfg["pandabot_thinking_orig"] = th_orig_map
            else:
                raw_cfg.pop("pandabot_thinking_orig", None)
            _write_autotuner_settings_dict(raw_cfg, settings_path)

            settings_patch: dict[str, Any] = {
                "profile_slot": "custom4",
                "mode": "manual" if target_dev == "cpu" else "auto",
            }
            if target_dev == "cpu":
                settings_patch["ngl"] = 0
            if eff_ctx is not None:
                settings_patch["ctx"] = eff_ctx
            if eff_think == "off":
                settings_patch["reasoning"] = "off"
                settings_patch["launch_options"] = {"thinking": False}
            elif eff_think == "on":
                settings_patch["reasoning"] = "auto"
                settings_patch["launch_options"] = {"thinking": True}
            elif eff_think != "default":
                settings_patch["reasoning"] = eff_think
                settings_patch["launch_options"] = {"thinking": True}
            payload["settings"] = settings_patch
        else:
            prev_slot = str(tracked_prev or "auto")
            ov_map.pop(model_id, None)
            cpu_map.pop(model_id, None)
            orig_th_opt = th_orig_map.pop(model_id, None)
            restore_patch: dict[str, Any] = {}
            if prev_slot in ("custom1", "custom2", "custom3"):
                restore_patch["profile_slot"] = prev_slot
            if orig_th_opt is not None:
                restore_patch["launch_options"] = {"thinking": orig_th_opt}
            if restore_patch:
                try:
                    _api_request(
                        "POST",
                        f"/api/v1/models/{quoted_id}/settings",
                        discovery=discovery,
                        payload=restore_patch,
                        timeout=10.0,
                    )
                except RuntimeError:
                    pass
            if ov_map:
                raw_cfg["pandabot_override_models"] = ov_map
            else:
                raw_cfg.pop("pandabot_override_models", None)
            if cpu_map:
                raw_cfg["pandabot_cpu_models"] = cpu_map
            else:
                raw_cfg.pop("pandabot_cpu_models", None)
            if th_orig_map:
                raw_cfg["pandabot_thinking_orig"] = th_orig_map
            else:
                raw_cfg.pop("pandabot_thinking_orig", None)
            _write_autotuner_settings_dict(raw_cfg, settings_path)

    return _api_request(
        "POST", "/api/v1/switch", discovery=discovery, payload=payload, timeout=timeout_s + 5.0
    )


def format_active_devices(status: AutoTunerStatus) -> str:
    """Kompakte, lesbare Darstellung der aktiven GPU(s) oder CPU im AutoTuner."""
    if not status.ready:
        return ""
    if status.gpu_layers == 0:
        return "CPU (ngl=0)"
    if not status.active_devices:
        return ""
    short: list[str] = []
    for dev in status.active_devices:
        low = dev.lower()
        if "r9700" in low:
            name = "R9700"
        elif "9070 xt" in low or "9070xt" in low:
            name = "RX 9070 XT"
        else:
            name = dev
        if name not in short:
            short.append(name)
    return " + ".join(short)


def stop_model(
    *, force: bool = False, timeout: float = 30.0, discovery: AutoTunerDiscovery | None = None
) -> dict[str, Any]:
    """Stoppt das aktuell laufende Modell im AutoTuner (``POST /api/v1/stop``)."""
    return _api_request(
        "POST", "/api/v1/stop", discovery=discovery, payload={"force": force}, timeout=timeout
    )


def format_sampling_summary(status: AutoTunerStatus) -> str:
    """Kompakte, lesbare Zusammenfassung der aktiven AutoTuner-Sampling-Werte."""
    if not status.reachable:
        return "AutoTuner nicht verbunden."
    if not status.ready:
        return f"Status: {status.status} (kein Modell aktiv geladen)"
    s = status.sampling or {}
    parts: list[str] = []
    if status.ctx_size > 0:
        ctx_str = (
            f"{status.ctx_size // 1024}k" if status.ctx_size % 1024 == 0 else str(status.ctx_size)
        )
        parts.append(f"Ctx {ctx_str}")
    for key, label in (
        ("temperature", "Temp"),
        ("top_p", "Top-P"),
        ("top_k", "Top-K"),
        ("min_p", "Min-P"),
        ("repeat_penalty", "Repeat"),
        ("presence_penalty", "Presence"),
    ):
        val = s.get(key)
        if val is not None:
            parts.append(f"{label} {val}")
    if status.thinking is not None:
        think_str = "AN" if status.thinking else "AUS"
        if status.reasoning_effort and status.reasoning_effort != "auto":
            think_str += f" ({status.reasoning_effort})"
        parts.append(f"Thinking: {think_str}")
    return " · ".join(parts) if parts else "Server-Standardwerte aktiv"
