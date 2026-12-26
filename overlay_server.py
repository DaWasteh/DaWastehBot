"""Lokaler OBS-Browser-Source-Server (127.0.0.1:8780) & sichere KI-Zeichen-Engine.

- Streng lokal auf ``127.0.0.1`` gebunden.
- LLM erzeugt NIEMALS HTML/JS, sondern ein strikt validiertes JSON-Vektor-Schema
  (``circle``, ``ellipse``, ``rect``, ``line``, ``polyline``, ``polygon``, ``arc``,
  ``bezier``, ``text``) auf einer virtuellen 16:9-Leinwand (``1000x562``).
- Beinhaltet charmante prozedurale Fallback-Kunstwerke (Panda, Rakete, Herz,
  Krone, Stern, Katze, Pfeil, Bierkrug, Feuer, Pokal, Roboter, Smiley), sodass
  Zeichnen auch mit sehr kleinen lokalen Modellen oder im Offline-Test klappt.
- Liefert lokale Sounds aus ``sounds/`` (Path-Traversal-gesichert) und unterstützt
  WebAudio-Synthesizer-Effekte ohne externe Dateien.
"""

from __future__ import annotations

import json
import logging
import math
import re
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from commands_engine import SUPPORTED_AUDIO_EXTENSIONS
from security import sanitize_untrusted_text

LOGGER = logging.getLogger("pandabot.overlay")

STATIC_DIR = Path(__file__).resolve().parent / "overlay_static"
VIRTUAL_W = 1000.0
VIRTUAL_H = 562.0
MAX_SHAPES = 60

_SAFE_COLOR_RE = re.compile(
    r"^(?:#[0-9a-fA-F]{3,8}|rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}(?:\s*,\s*(?:0?\.\d+|1(?:\.0+)?|0))?\s*\)|[a-zA-Z]{3,20})$"
)

_DRAW_TAG_RE = re.compile(
    r"""<\s*draw\b[^>]*\bprompt\s*=\s*(?:"([^"]{2,140})"|'([^']{2,140})')[^>]*/?\s*>""",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------- #
#  Positionserkennung & JSON-Schema-Validierung (Zero-XSS!)
# --------------------------------------------------------------------------- #


def resolve_target_anchor(
    prompt_text: str, heat_xy: tuple[float, float] | None = None
) -> tuple[float, float]:
    """Bestimmt Ziel-Anker ``(cx, cy)`` auf der 1000x562-Leinwand."""
    lowered = prompt_text.lower()
    if heat_xy is not None and re.search(
        r"\b(da|dort|hier|genau\s+da|auf\s+den\s+punkt|klick|stelle)\b", lowered
    ):
        hx = max(0.12, min(0.88, float(heat_xy[0])))
        hy = max(0.16, min(0.84, float(heat_xy[1])))
        return hx * VIRTUAL_W, hy * VIRTUAL_H

    x = 500.0
    y = 281.0
    if "links" in lowered or "left" in lowered:
        x = 240.0
    elif "rechts" in lowered or "right" in lowered:
        x = 760.0
    if "oben" in lowered or "top" in lowered:
        y = 165.0
    elif "unten" in lowered or "bottom" in lowered:
        y = 395.0
    if heat_xy is not None and x == 500.0 and y == 281.0:
        hx = max(0.14, min(0.86, float(heat_xy[0])))
        hy = max(0.18, min(0.82, float(heat_xy[1])))
        return hx * VIRTUAL_W, hy * VIRTUAL_H
    return x, y


def _clamp(val: Any, lo: float, hi: float, default: float) -> float:
    try:
        num = float(val)
        if not math.isfinite(num):
            return default
        return max(lo, min(hi, num))
    except (TypeError, ValueError):
        return default


def _safe_color(val: Any, default: str = "") -> str:
    if not isinstance(val, str):
        return default
    cleaned = val.strip()
    if not cleaned or cleaned.lower() in ("none", "transparent"):
        return ""
    if _SAFE_COLOR_RE.match(cleaned):
        return cleaned
    return default


_SHAPE_TUPLE_FIELDS: dict[str, tuple[str, ...]] = {
    "circle": ("cx", "cy", "r", "stroke", "fill", "width"),
    "ellipse": ("cx", "cy", "rx", "ry", "stroke", "fill", "width"),
    "rect": ("x", "y", "w", "h", "radius", "stroke", "fill", "width"),
    "line": ("x1", "y1", "x2", "y2", "stroke", "width"),
    "arc": ("cx", "cy", "r", "start_angle", "end_angle", "stroke", "width"),
    "bezier": ("x1", "y1", "cx", "cy", "x2", "y2", "stroke", "width"),
    "text": ("x", "y", "text", "size", "color"),
}

_KNOWN_SHAPE_TYPES: tuple[str, ...] = (
    "circle",
    "ellipse",
    "rect",
    "line",
    "polyline",
    "polygon",
    "arc",
    "bezier",
    "text",
)


def _normalize_shape_item(item: dict[str, Any]) -> dict[str, Any]:
    """Normalisiert alternative Kurzformen lokaler LLMs (z. B. ``{"polygon": [[...]]}``)."""
    if str(item.get("type", "")).strip():
        return item
    for key in _KNOWN_SHAPE_TYPES:
        if key not in item:
            continue
        val = item[key]
        if key in ("polygon", "polyline") and isinstance(val, list):
            return {**item, "type": key, "points": val}
        if isinstance(val, dict):
            return {**item, **val, "type": key}
        if key in _SHAPE_TUPLE_FIELDS and isinstance(val, (list, tuple)):
            mapped = dict(zip(_SHAPE_TUPLE_FIELDS[key], val, strict=False))
            return {**item, **mapped, "type": key}
    return item


def _validate_points(raw: Any) -> list[list[float]]:
    if not isinstance(raw, list):
        return []
    if (
        len(raw) == 1
        and isinstance(raw[0], list)
        and raw[0]
        and isinstance(raw[0][0], (list, tuple))
    ):
        raw = raw[0]
    pts: list[list[float]] = []
    for item in raw[:32]:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            pts.append([_clamp(item[0], 0, VIRTUAL_W, 500), _clamp(item[1], 0, VIRTUAL_H, 281)])
    return pts


def validate_drawing_spec(raw: Any) -> list[dict[str, Any]]:
    """Validiert & säubert LLM-Zeichenbefehle streng gegen XSS/DoS."""
    shapes_in = raw.get("shapes") if isinstance(raw, dict) else raw
    if not isinstance(shapes_in, list):
        return []
    out: list[dict[str, Any]] = []
    for raw_item in shapes_in[:MAX_SHAPES]:
        if not isinstance(raw_item, dict):
            continue
        item = _normalize_shape_item(raw_item)
        stype = str(item.get("type", "")).strip().lower()
        stroke = _safe_color(item.get("stroke"), "#38bdf8")
        fill = _safe_color(item.get("fill"), "")
        width = _clamp(item.get("width"), 1.0, 24.0, 4.0)

        if stype == "circle":
            out.append(
                {
                    "type": "circle",
                    "cx": _clamp(item.get("cx"), 0, VIRTUAL_W, 500),
                    "cy": _clamp(item.get("cy"), 0, VIRTUAL_H, 281),
                    "r": _clamp(item.get("r"), 2, 340, 40),
                    "stroke": stroke,
                    "fill": fill,
                    "width": width,
                }
            )
        elif stype == "ellipse":
            out.append(
                {
                    "type": "ellipse",
                    "cx": _clamp(item.get("cx"), 0, VIRTUAL_W, 500),
                    "cy": _clamp(item.get("cy"), 0, VIRTUAL_H, 281),
                    "rx": _clamp(item.get("rx"), 2, 460, 50),
                    "ry": _clamp(item.get("ry"), 2, 265, 35),
                    "stroke": stroke,
                    "fill": fill,
                    "width": width,
                }
            )
        elif stype == "rect":
            out.append(
                {
                    "type": "rect",
                    "x": _clamp(item.get("x"), 0, VIRTUAL_W, 440),
                    "y": _clamp(item.get("y"), 0, VIRTUAL_H, 240),
                    "w": _clamp(item.get("w"), 4, 500, 120),
                    "h": _clamp(item.get("h"), 4, 400, 80),
                    "radius": _clamp(item.get("radius"), 0, 80, 6),
                    "stroke": stroke,
                    "fill": fill,
                    "width": width,
                }
            )
        elif stype == "line":
            out.append(
                {
                    "type": "line",
                    "x1": _clamp(item.get("x1"), 0, VIRTUAL_W, 450),
                    "y1": _clamp(item.get("y1"), 0, VIRTUAL_H, 280),
                    "x2": _clamp(item.get("x2"), 0, VIRTUAL_W, 550),
                    "y2": _clamp(item.get("y2"), 0, VIRTUAL_H, 280),
                    "stroke": stroke or "#38bdf8",
                    "width": width,
                }
            )
        elif stype in ("polyline", "polygon"):
            pts = _validate_points(item.get("points"))
            if len(pts) >= 2:
                out.append(
                    {
                        "type": stype,
                        "points": pts,
                        "stroke": stroke,
                        "fill": fill if stype == "polygon" else "",
                        "width": width,
                    }
                )
        elif stype == "arc":
            out.append(
                {
                    "type": "arc",
                    "cx": _clamp(item.get("cx"), 0, VIRTUAL_W, 500),
                    "cy": _clamp(item.get("cy"), 0, VIRTUAL_H, 281),
                    "r": _clamp(item.get("r"), 3, 240, 35),
                    "start_angle": _clamp(item.get("start_angle"), -360, 720, 0),
                    "end_angle": _clamp(item.get("end_angle"), -360, 720, 180),
                    "stroke": stroke or "#38bdf8",
                    "width": width,
                }
            )
        elif stype == "bezier":
            out.append(
                {
                    "type": "bezier",
                    "x1": _clamp(item.get("x1"), 0, VIRTUAL_W, 450),
                    "y1": _clamp(item.get("y1"), 0, VIRTUAL_H, 280),
                    "cx": _clamp(item.get("cx"), 0, VIRTUAL_W, 500),
                    "cy": _clamp(item.get("cy"), 0, VIRTUAL_H, 220),
                    "x2": _clamp(item.get("x2"), 0, VIRTUAL_W, 550),
                    "y2": _clamp(item.get("y2"), 0, VIRTUAL_H, 280),
                    "stroke": stroke or "#38bdf8",
                    "width": width,
                }
            )
        elif stype == "text":
            txt = sanitize_untrusted_text(str(item.get("text", "")), max_len=40)
            if txt:
                out.append(
                    {
                        "type": "text",
                        "x": _clamp(item.get("x"), 20, VIRTUAL_W - 20, 500),
                        "y": _clamp(item.get("y"), 20, VIRTUAL_H - 20, 281),
                        "text": txt,
                        "size": _clamp(item.get("size"), 12, 64, 24),
                        "color": _safe_color(item.get("color"), "#f8fafc"),
                    }
                )
    return out


def _recover_truncated_shapes(text: str) -> list[dict[str, Any]]:
    """Rettet vollständige Form-Objekte aus abgeschnittenem ``{"shapes":[{...},{...``-JSON."""
    m = re.search(r'"shapes"\s*:\s*\[', text)
    if m:
        idx = m.end()
    else:
        stripped = text.lstrip()
        if not stripped.startswith("["):
            return []
        idx = text.find("[") + 1
    decoder = json.JSONDecoder()
    recovered: list[dict[str, Any]] = []
    n = len(text)
    while idx < n and len(recovered) < MAX_SHAPES:
        while idx < n and text[idx] in " \t\r\n,":
            idx += 1
        if idx >= n or text[idx] == "]":
            break
        try:
            obj, end_idx = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            break
        if isinstance(obj, dict):
            recovered.append(obj)
        idx = end_idx
    return validate_drawing_spec(recovered)


def parse_llm_drawing_json(raw_text: str | None) -> list[dict[str, Any]]:
    """Extrahiert und validiert ein JSON-Objekt aus einer LLM-Antwort (inkl. Truncation-Recovery)."""
    if not raw_text:
        return []
    text = raw_text.strip()
    # Eventuelle Markdown-Fences entfernen
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    m = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", text)
    if m:
        try:
            parsed = json.loads(m.group(1))
            shapes = validate_drawing_spec(parsed)
            if shapes:
                return shapes
        except json.JSONDecodeError:
            pass
    return _recover_truncated_shapes(text)


def build_drawing_llm_prompt(request_text: str, anchor: tuple[float, float]) -> tuple[str, str]:
    """Baut (system_prompt, user_prompt) für strukturierte Vektor-Zeichnungen."""
    cx, cy = int(anchor[0]), int(anchor[1])
    system = (
        "Du bist eine Vektor-Zeichen-Engine für ein transparentes 16:9 OBS-Overlay (1000x562 Pixel). "
        'Antworte AUSSCHLIESSLICH mit gültigem JSON im Format {"shapes": [...]}. '
        "Kein Markdown, kein Erklärungstext, maximal 45 Formen. "
        'Jedes Element in "shapes" MUSS ein JSON-Objekt mit "type" sein, z. B.: '
        '{"shapes":[{"type":"circle","cx":500,"cy":281,"r":40,"stroke":"#facc15","fill":"#facc15","width":4},'
        '{"type":"polygon","points":[[480,260],[520,260],[500,220]],"stroke":"#38bdf8","fill":"#38bdf8","width":3}]}. '
        "Erlaubte Typen & Felder: "
        "circle (cx, cy, r, stroke, fill, width), ellipse (cx, cy, rx, ry, stroke, fill, width), "
        "rect (x, y, w, h, radius, stroke, fill, width), line (x1, y1, x2, y2, stroke, width), "
        "polyline (points: [[x,y],...], stroke, width), polygon (points: [[x,y],...], stroke, fill, width), "
        "arc (cx, cy, r, start_angle, end_angle, stroke, width), bezier (x1, y1, cx, cy, x2, y2, stroke, width), "
        "text (x, y, text, size, color). "
        "Nutze kräftige, gut auf dunklen und hellen Streams lesbare Farben (#f8fafc, #38bdf8, #facc15, "
        "#f472b6, #34d399, #fb923c, #1e293b) und zeichne klar erkennbare, charmante Motive."
    )
    user = (
        f"Zeichne um den Mittelpunkt ({cx}, {cy}) "
        "(Einzelmotiv ca. 180-280 px; große Szenen wie Sonnensystem/Landschaft gern 500-820 px breit) "
        f"folgendes Motiv: {sanitize_untrusted_text(request_text, max_len=120)}"
    )
    return system, user


# --------------------------------------------------------------------------- #
#  Prozedurale Vektor-Kunstwerke (Sofort-Fallback & Test-Vorlagen!)
# --------------------------------------------------------------------------- #


def _shift(shapes: list[dict[str, Any]], cx: float, cy: float) -> list[dict[str, Any]]:
    """Verschiebt ein lokal um (0, 0) definiertes Kunstwerk an den Zielpunkt (cx, cy)."""
    shifted: list[dict[str, Any]] = []
    for s in shapes:
        copy = dict(s)
        t = copy["type"]
        if t in ("circle", "ellipse", "arc"):
            copy["cx"] = copy["cx"] + cx
            copy["cy"] = copy["cy"] + cy
        elif t == "rect":
            copy["x"] = copy["x"] + cx
            copy["y"] = copy["y"] + cy
        elif t == "line":
            copy["x1"] = copy["x1"] + cx
            copy["y1"] = copy["y1"] + cy
            copy["x2"] = copy["x2"] + cx
            copy["y2"] = copy["y2"] + cy
        elif t == "bezier":
            copy["x1"] = copy["x1"] + cx
            copy["y1"] = copy["y1"] + cy
            copy["cx"] = copy["cx"] + cx
            copy["cy"] = copy["cy"] + cy
            copy["x2"] = copy["x2"] + cx
            copy["y2"] = copy["y2"] + cy
        elif t in ("polyline", "polygon"):
            copy["points"] = [[p[0] + cx, p[1] + cy] for p in copy["points"]]
        elif t == "text":
            copy["x"] = copy["x"] + cx
            copy["y"] = copy["y"] + cy
        shifted.append(copy)
    return validate_drawing_spec(shifted)


def build_fallback_drawing(prompt_text: str, anchor: tuple[float, float]) -> list[dict[str, Any]]:
    """Erstellt ein sauberes, wiedererkennbares Vektor-Motiv passend zum Stichwort."""
    low = prompt_text.lower()
    cx, cy = anchor

    if any(k in low for k in ("rakete", "rocket", "raumschiff", "spaceship")):
        local = [
            {
                "type": "polygon",
                "points": [[0, -105], [38, -35], [38, 60], [-38, 60], [-38, -35]],
                "stroke": "#38bdf8",
                "fill": "#f8fafc",
                "width": 5,
            },
            {
                "type": "polygon",
                "points": [[0, -105], [38, -35], [-38, -35]],
                "stroke": "#ef4444",
                "fill": "#ef4444",
                "width": 4,
            },
            {
                "type": "polygon",
                "points": [[-38, 15], [-74, 65], [-38, 55]],
                "stroke": "#ef4444",
                "fill": "#ef4444",
                "width": 4,
            },
            {
                "type": "polygon",
                "points": [[38, 15], [74, 65], [38, 55]],
                "stroke": "#ef4444",
                "fill": "#ef4444",
                "width": 4,
            },
            {
                "type": "circle",
                "cx": 0,
                "cy": 4,
                "r": 20,
                "stroke": "#1e293b",
                "fill": "#38bdf8",
                "width": 5,
            },
            {
                "type": "polygon",
                "points": [[-22, 62], [0, 118], [22, 62]],
                "stroke": "#f97316",
                "fill": "#facc15",
                "width": 4,
            },
        ]
        return _shift(local, cx, cy)

    if any(k in low for k in ("herz", "heart", "liebe", "love")):
        local = [
            {
                "type": "circle",
                "cx": -34,
                "cy": -22,
                "r": 38,
                "stroke": "#fb7185",
                "fill": "#f43f5e",
                "width": 5,
            },
            {
                "type": "circle",
                "cx": 34,
                "cy": -22,
                "r": 38,
                "stroke": "#fb7185",
                "fill": "#f43f5e",
                "width": 5,
            },
            {
                "type": "polygon",
                "points": [[-69, -6], [69, -6], [0, 82]],
                "stroke": "#f43f5e",
                "fill": "#f43f5e",
                "width": 5,
            },
            {
                "type": "arc",
                "cx": -38,
                "cy": -28,
                "r": 18,
                "start_angle": 200,
                "end_angle": 270,
                "stroke": "#ffe4e6",
                "width": 4,
            },
        ]
        return _shift(local, cx, cy)

    if any(k in low for k in ("krone", "crown", "könig", "koenig", "king", "hut")):
        local = [
            {
                "type": "polygon",
                "points": [
                    [-78, 42],
                    [-88, -44],
                    [-34, -4],
                    [0, -68],
                    [34, -4],
                    [88, -44],
                    [78, 42],
                ],
                "stroke": "#ca8a04",
                "fill": "#facc15",
                "width": 6,
            },
            {
                "type": "rect",
                "x": -78,
                "y": 42,
                "w": 156,
                "h": 22,
                "radius": 6,
                "stroke": "#ca8a04",
                "fill": "#eab308",
                "width": 5,
            },
            {
                "type": "circle",
                "cx": 0,
                "cy": -70,
                "r": 10,
                "stroke": "#fef08a",
                "fill": "#ef4444",
                "width": 3,
            },
            {
                "type": "circle",
                "cx": -88,
                "cy": -46,
                "r": 9,
                "stroke": "#fef08a",
                "fill": "#38bdf8",
                "width": 3,
            },
            {
                "type": "circle",
                "cx": 88,
                "cy": -46,
                "r": 9,
                "stroke": "#fef08a",
                "fill": "#38bdf8",
                "width": 3,
            },
        ]
        return _shift(local, cx, cy)

    if any(k in low for k in ("stern", "star")):
        pts: list[list[float]] = []
        for i in range(10):
            angle = -math.pi / 2 + (i * math.pi / 5)
            r = 85 if i % 2 == 0 else 36
            pts.append([round(math.cos(angle) * r, 1), round(math.sin(angle) * r, 1)])
        return _shift(
            [
                {
                    "type": "polygon",
                    "points": pts,
                    "stroke": "#f59e0b",
                    "fill": "#fde047",
                    "width": 6,
                }
            ],
            cx,
            cy,
        )

    if any(k in low for k in ("pfeil", "arrow", "ziel", "hier")):
        local = [
            {
                "type": "line",
                "x1": -85,
                "y1": -70,
                "x2": -8,
                "y2": -8,
                "stroke": "#ef4444",
                "width": 10,
            },
            {
                "type": "polygon",
                "points": [[4, 4], [-38, -2], [-2, -38]],
                "stroke": "#ef4444",
                "fill": "#ef4444",
                "width": 5,
            },
            {
                "type": "circle",
                "cx": 12,
                "cy": 12,
                "r": 24,
                "stroke": "#facc15",
                "fill": "",
                "width": 4,
            },
        ]
        return _shift(local, cx, cy)

    if any(k in low for k in ("bier", "kaffee", "mug", "krug", "tasse")):
        local = [
            {
                "type": "rect",
                "x": -52,
                "y": -44,
                "w": 92,
                "h": 108,
                "radius": 12,
                "stroke": "#f8fafc",
                "fill": "#f59e0b",
                "width": 6,
            },
            {
                "type": "arc",
                "cx": 42,
                "cy": 10,
                "r": 28,
                "start_angle": -85,
                "end_angle": 85,
                "stroke": "#f8fafc",
                "width": 8,
            },
            {
                "type": "circle",
                "cx": -30,
                "cy": -50,
                "r": 22,
                "stroke": "#e2e8f0",
                "fill": "#ffffff",
                "width": 4,
            },
            {
                "type": "circle",
                "cx": -4,
                "cy": -58,
                "r": 26,
                "stroke": "#e2e8f0",
                "fill": "#ffffff",
                "width": 4,
            },
            {
                "type": "circle",
                "cx": 22,
                "cy": -48,
                "r": 20,
                "stroke": "#e2e8f0",
                "fill": "#ffffff",
                "width": 4,
            },
        ]
        return _shift(local, cx, cy)

    if any(k in low for k in ("sonnensystem", "solar system", "planeten", "planets")):
        local = [
            # Umlaufbahnen (konzentrische Ellipsen um die Sonne)
            {
                "type": "ellipse",
                "cx": 0,
                "cy": 0,
                "rx": 78,
                "ry": 36,
                "stroke": "#64748b",
                "fill": "",
                "width": 2,
            },
            {
                "type": "ellipse",
                "cx": 0,
                "cy": 0,
                "rx": 115,
                "ry": 54,
                "stroke": "#64748b",
                "fill": "",
                "width": 2,
            },
            {
                "type": "ellipse",
                "cx": 0,
                "cy": 0,
                "rx": 158,
                "ry": 74,
                "stroke": "#64748b",
                "fill": "",
                "width": 2,
            },
            {
                "type": "ellipse",
                "cx": 0,
                "cy": 0,
                "rx": 205,
                "ry": 96,
                "stroke": "#64748b",
                "fill": "",
                "width": 2,
            },
            {
                "type": "ellipse",
                "cx": 0,
                "cy": 0,
                "rx": 265,
                "ry": 124,
                "stroke": "#64748b",
                "fill": "",
                "width": 2,
            },
            {
                "type": "ellipse",
                "cx": 0,
                "cy": 0,
                "rx": 335,
                "ry": 156,
                "stroke": "#64748b",
                "fill": "",
                "width": 2,
            },
            {
                "type": "ellipse",
                "cx": 0,
                "cy": 0,
                "rx": 395,
                "ry": 184,
                "stroke": "#64748b",
                "fill": "",
                "width": 2,
            },
            # Leuchtende Sonne
            {
                "type": "circle",
                "cx": 0,
                "cy": 0,
                "r": 46,
                "stroke": "#fb923c",
                "fill": "#facc15",
                "width": 5,
            },
            {
                "type": "circle",
                "cx": 0,
                "cy": 0,
                "r": 32,
                "stroke": "#fef08a",
                "fill": "#fde047",
                "width": 3,
            },
            # Merkur, Venus, Erde (+Mond), Mars
            {
                "type": "circle",
                "cx": 74,
                "cy": -11,
                "r": 6,
                "stroke": "#cbd5e1",
                "fill": "#94a3b8",
                "width": 2,
            },
            {
                "type": "circle",
                "cx": -92,
                "cy": 32,
                "r": 9,
                "stroke": "#fdba74",
                "fill": "#fb923c",
                "width": 2,
            },
            {
                "type": "circle",
                "cx": 134,
                "cy": 38,
                "r": 11,
                "stroke": "#34d399",
                "fill": "#38bdf8",
                "width": 3,
            },
            {
                "type": "circle",
                "cx": 150,
                "cy": 28,
                "r": 4,
                "stroke": "#e2e8f0",
                "fill": "#f8fafc",
                "width": 1,
            },
            {
                "type": "circle",
                "cx": -175,
                "cy": -50,
                "r": 9,
                "stroke": "#fca5a5",
                "fill": "#ef4444",
                "width": 2,
            },
            # Jupiter
            {
                "type": "circle",
                "cx": 226,
                "cy": -64,
                "r": 24,
                "stroke": "#fed7aa",
                "fill": "#ea580c",
                "width": 3,
            },
            {
                "type": "line",
                "x1": 206,
                "y1": -64,
                "x2": 246,
                "y2": -64,
                "stroke": "#fef08a",
                "width": 3,
            },
            # Saturn + Ring
            {
                "type": "ellipse",
                "cx": -286,
                "cy": 82,
                "rx": 38,
                "ry": 12,
                "stroke": "#fde047",
                "fill": "",
                "width": 4,
            },
            {
                "type": "circle",
                "cx": -286,
                "cy": 82,
                "r": 18,
                "stroke": "#fef08a",
                "fill": "#eab308",
                "width": 3,
            },
            # Uranus & Neptun
            {
                "type": "circle",
                "cx": 330,
                "cy": 100,
                "r": 13,
                "stroke": "#a5f3fc",
                "fill": "#22d3ee",
                "width": 2,
            },
            {
                "type": "circle",
                "cx": -368,
                "cy": -68,
                "r": 13,
                "stroke": "#93c5fd",
                "fill": "#2563eb",
                "width": 2,
            },
            {
                "type": "text",
                "x": 0,
                "y": -212,
                "text": "Sonnensystem (2D)",
                "size": 24,
                "color": "#fef08a",
            },
        ]
        return _shift(local, cx, cy)

    # Default Signature-Motiv: Panda mit Sonnenbrille / fröhlicher Panda!
    cool = any(k in low for k in ("brille", "sonnenbrille", "cool", "shades"))
    local = [
        {
            "type": "circle",
            "cx": -56,
            "cy": -64,
            "r": 28,
            "stroke": "#0f172a",
            "fill": "#1e293b",
            "width": 5,
        },
        {
            "type": "circle",
            "cx": 56,
            "cy": -64,
            "r": 28,
            "stroke": "#0f172a",
            "fill": "#1e293b",
            "width": 5,
        },
        {
            "type": "circle",
            "cx": 0,
            "cy": 0,
            "r": 80,
            "stroke": "#1e293b",
            "fill": "#f8fafc",
            "width": 6,
        },
        {
            "type": "ellipse",
            "cx": -28,
            "cy": -10,
            "rx": 20,
            "ry": 16,
            "stroke": "#0f172a",
            "fill": "#1e293b",
            "width": 4,
        },
        {
            "type": "ellipse",
            "cx": 28,
            "cy": -10,
            "rx": 20,
            "ry": 16,
            "stroke": "#0f172a",
            "fill": "#1e293b",
            "width": 4,
        },
        {
            "type": "circle",
            "cx": -26,
            "cy": -12,
            "r": 6,
            "stroke": "#ffffff",
            "fill": "#ffffff",
            "width": 2,
        },
        {
            "type": "circle",
            "cx": 26,
            "cy": -12,
            "r": 6,
            "stroke": "#ffffff",
            "fill": "#ffffff",
            "width": 2,
        },
        {
            "type": "ellipse",
            "cx": 0,
            "cy": 16,
            "rx": 12,
            "ry": 8,
            "stroke": "#0f172a",
            "fill": "#0f172a",
            "width": 3,
        },
        {
            "type": "arc",
            "cx": -12,
            "cy": 28,
            "r": 12,
            "start_angle": 10,
            "end_angle": 170,
            "stroke": "#0f172a",
            "width": 4,
        },
        {
            "type": "arc",
            "cx": 12,
            "cy": 28,
            "r": 12,
            "start_angle": 10,
            "end_angle": 170,
            "stroke": "#0f172a",
            "width": 4,
        },
        {
            "type": "circle",
            "cx": -48,
            "cy": 18,
            "r": 10,
            "stroke": "#fb7185",
            "fill": "#fda4af",
            "width": 2,
        },
        {
            "type": "circle",
            "cx": 48,
            "cy": 18,
            "r": 10,
            "stroke": "#fb7185",
            "fill": "#fda4af",
            "width": 2,
        },
    ]
    if cool:
        local.extend(
            [
                {
                    "type": "rect",
                    "x": -56,
                    "y": -26,
                    "w": 46,
                    "h": 26,
                    "radius": 6,
                    "stroke": "#38bdf8",
                    "fill": "#0f172a",
                    "width": 4,
                },
                {
                    "type": "rect",
                    "x": 10,
                    "y": -26,
                    "w": 46,
                    "h": 26,
                    "radius": 6,
                    "stroke": "#38bdf8",
                    "fill": "#0f172a",
                    "width": 4,
                },
                {
                    "type": "line",
                    "x1": -10,
                    "y1": -16,
                    "x2": 10,
                    "y2": -16,
                    "stroke": "#38bdf8",
                    "width": 4,
                },
            ]
        )
    if not any(k in low for k in ("panda", "bär", "baer", "test")):
        label = sanitize_untrusted_text(prompt_text, max_len=28)
        if label:
            local.append(
                {"type": "text", "x": 0, "y": 106, "text": label, "size": 22, "color": "#fde047"}
            )
    return _shift(local, cx, cy)


def extract_draw_tag(llm_text: str) -> tuple[str, str | None]:
    """Extrahiert optionales ``<draw prompt="..."/>``-Tag aus einer LLM-Antwort."""
    if not llm_text:
        return "", None
    m = _DRAW_TAG_RE.search(llm_text)
    cleaned = _DRAW_TAG_RE.sub("", llm_text).strip()
    if not m:
        return cleaned, None
    prompt = (m.group(1) or m.group(2) or "").strip()
    return cleaned, (prompt or None)


# --------------------------------------------------------------------------- #
#  Lokaler aiohttp.web OBS-Overlay-Server
# --------------------------------------------------------------------------- #


class OverlayServer:
    """Lokaler HTTP + WebSocket Server für die OBS Browser-Source."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8780,
        sounds_dir: str | Path = "sounds",
    ) -> None:
        self.host = host
        self.port = port
        self.sounds_dir = Path(sounds_dir)
        self._app = web.Application()
        self._app.router.add_get("/", self._handle_overlay)
        self._app.router.add_get("/overlay", self._handle_overlay)
        self._app.router.add_get("/overlay.css", self._handle_css)
        self._app.router.add_get("/overlay.js", self._handle_js)
        self._app.router.add_get("/ws", self._handle_ws)
        self._app.router.add_get("/sounds/{name}", self._handle_sound_file)
        self._app.router.add_get("/api/status", self._handle_status)
        self._app.router.add_post("/api/test", self._handle_test_api)

        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._clients: set[web.WebSocketResponse] = set()
        self._running = False

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/overlay"

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def client_count(self) -> int:
        return len(self._clients)

    async def start(self) -> None:
        if self._running:
            return
        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()
        self._running = True
        LOGGER.info("OBS-Overlay-Server aktiv unter %s", self.url)

    async def stop(self) -> None:
        self._running = False
        for ws in list(self._clients):
            await ws.close()
        self._clients.clear()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    async def broadcast(self, payload: dict[str, Any]) -> int:
        """Sendet ein Event an alle verbundenen OBS-Browser-Sources."""
        if not self._clients:
            return 0
        raw = json.dumps(payload, ensure_ascii=False)
        dead: list[web.WebSocketResponse] = []
        sent = 0
        for ws in list(self._clients):
            try:
                await ws.send_str(raw)
                sent += 1
            except Exception:  # noqa: BLE001
                dead.append(ws)
        for ws in dead:
            self._clients.discard(ws)
        return sent

    async def push_drawing(
        self,
        shapes: list[dict[str, Any]],
        *,
        caption: str = "",
        duration_s: int = 25,
        sound: str = "",
    ) -> int:
        safe_shapes = validate_drawing_spec(shapes)
        if not safe_shapes:
            return 0
        return await self.broadcast(
            {
                "type": "draw",
                "shapes": safe_shapes,
                "caption": sanitize_untrusted_text(caption, max_len=120),
                "duration_s": max(5, min(120, int(duration_s))),
                "sound": sound,
            }
        )

    async def push_heat_click(
        self, *, x: float, y: float, style: str = "paw", user: str = ""
    ) -> int:
        return await self.broadcast(
            {
                "type": "heat_click",
                "x": max(0.0, min(1.0, float(x))),
                "y": max(0.0, min(1.0, float(y))),
                "style": style,
                "user": sanitize_untrusted_text(user, max_len=32),
            }
        )

    async def push_raid(
        self, *, raider: str, viewers: int, game: str = "", sound: str = "synth:raid_fanfare"
    ) -> int:
        return await self.broadcast(
            {
                "type": "raid",
                "raider": sanitize_untrusted_text(raider, max_len=40),
                "viewers": max(0, int(viewers)),
                "game": sanitize_untrusted_text(game, max_len=60),
                "sound": sound,
            }
        )

    async def push_sound(self, sound: str) -> int:
        if not sound:
            return 0
        return await self.broadcast({"type": "sound", "sound": sound})

    async def clear(self) -> int:
        return await self.broadcast({"type": "clear"})

    # ----- HTTP / WS Route-Handler ----------------------------------------- #

    async def _handle_overlay(self, _request: web.Request) -> web.StreamResponse:
        return web.FileResponse(STATIC_DIR / "index.html")

    async def _handle_css(self, _request: web.Request) -> web.StreamResponse:
        return web.FileResponse(STATIC_DIR / "overlay.css")

    async def _handle_js(self, _request: web.Request) -> web.StreamResponse:
        return web.FileResponse(STATIC_DIR / "overlay.js")

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=25.0)
        await ws.prepare(request)
        self._clients.add(ws)
        try:
            async for msg in ws:
                if msg.type == WSMsgType.ERROR:
                    break
        finally:
            self._clients.discard(ws)
        return ws

    async def _handle_sound_file(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info.get("name", "")
        # Strenger Basename- & Endungs-Check (verhindert Path-Traversal)
        if not name or "/" in name or "\\" in name or ".." in name:
            raise web.HTTPForbidden()
        candidate = (self.sounds_dir / name).resolve()
        root = self.sounds_dir.resolve()
        if candidate.parent != root or candidate.suffix.lower() not in SUPPORTED_AUDIO_EXTENSIONS:
            raise web.HTTPForbidden()
        if not candidate.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(candidate)

    @staticmethod
    def _is_trusted_local_request(request: web.Request) -> bool:
        """Schützt lokale Control-POSTs vor Browser-CSRF durch fremde Websites."""
        host = (request.host or "").split(":")[0].lower()
        if host not in ("127.0.0.1", "localhost"):
            return False
        if request.headers.get("X-PandaBot-Local") != "1":
            return False
        origin = request.headers.get("Origin", "")
        if origin and not origin.startswith(("http://127.0.0.1", "http://localhost")):
            return False
        return True

    async def _handle_status(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "clients": len(self._clients), "url": self.url})

    async def _handle_test_api(self, request: web.Request) -> web.Response:
        if not self._is_trusted_local_request(request):
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        try:
            data = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)

        action = str(data.get("action", "")).strip().lower()
        if action == "draw":
            prompt = str(data.get("prompt", "Panda mit Sonnenbrille"))
            anchor = resolve_target_anchor(prompt)
            shapes = (
                validate_drawing_spec(data["shapes"])
                if isinstance(data.get("shapes"), list)
                else build_fallback_drawing(prompt, anchor)
            )
            sent = await self.push_drawing(
                shapes,
                caption=str(data.get("caption", f"🎨 PandaBot malt: {prompt}")),
                duration_s=int(data.get("duration_s", 20)),
                sound=str(data.get("sound", "synth:magic")),
            )
            return web.json_response({"ok": True, "sent": sent, "shapes": len(shapes)})

        if action == "heat_click":
            sent = await self.push_heat_click(
                x=float(data.get("x", 0.5)),
                y=float(data.get("y", 0.5)),
                style=str(data.get("style", "paw")),
                user=str(data.get("user", "TestViewer")),
            )
            return web.json_response({"ok": True, "sent": sent})

        if action == "raid":
            sent = await self.push_raid(
                raider=str(data.get("raider", "TestRaider")),
                viewers=int(data.get("viewers", 25)),
                game=str(data.get("game", "Software and Game Development")),
                sound=str(data.get("sound", "synth:raid_fanfare")),
            )
            return web.json_response({"ok": True, "sent": sent})

        if action == "sound":
            sent = await self.push_sound(str(data.get("sound", "synth:chime")))
            return web.json_response({"ok": True, "sent": sent})

        if action == "clear":
            sent = await self.clear()
            return web.json_response({"ok": True, "sent": sent})

        return web.json_response({"ok": False, "error": "unknown action"}, status=400)
