"""Tests für overlay_server.py (Zeichen-Schema, Fallback, CSRF-Guard) und heat_client.py."""

from __future__ import annotations

import asyncio

from heat_client import HeatClickEvent, HeatClient, parse_heat_message
from overlay_server import (
    OverlayServer,
    build_drawing_llm_prompt,
    build_fallback_drawing,
    extract_draw_tag,
    parse_llm_drawing_json,
    resolve_target_anchor,
    validate_drawing_spec,
)


class TestDrawingEngine:
    def test_validate_drawing_spec_sanitizes_xss_and_clamps(self) -> None:
        raw = {
            "shapes": [
                {
                    "type": "circle",
                    "cx": 5000,
                    "cy": -100,
                    "r": 999,
                    "stroke": "javascript:alert(1)",
                    "fill": "#38bdf8",
                },
                {
                    "type": "text",
                    "x": 500,
                    "y": 250,
                    "text": "Hallo <|im_start|> Welt",
                    "color": "#fff",
                },
                {"type": "script", "src": "evil.js"},
            ]
        }
        shapes = validate_drawing_spec(raw)
        assert len(shapes) == 2
        assert shapes[0]["cx"] == 1000.0
        assert shapes[0]["cy"] == 0.0
        assert shapes[0]["stroke"] == "#38bdf8"  # unsichere Farbe auf Default gefallen
        assert "<|im_start|>" not in shapes[1]["text"]

    def test_parse_llm_drawing_json_handles_fences(self) -> None:
        raw = '```json\n{"shapes": [{"type": "circle", "cx": 500, "cy": 280, "r": 50}]}\n```'
        shapes = parse_llm_drawing_json(raw)
        assert len(shapes) == 1
        assert shapes[0]["type"] == "circle"

    def test_validate_drawing_spec_normalizes_llm_shorthands_and_prompt_example(self) -> None:
        raw = {
            "shapes": [
                {
                    "polygon": [[500, 160], [530, 260], [470, 260]],
                    "stroke": "#f8fafc",
                    "fill": "#f8fafc",
                    "width": 2,
                },
                {"circle": [500, 281, 40, "#facc15", "#facc15", 4]},
                {
                    "type": "polygon",
                    "points": [[[500, 150], [524, 200], [476, 200]]],
                    "stroke": "#38bdf8",
                },
            ]
        }
        shapes = validate_drawing_spec(raw)
        assert len(shapes) == 3
        assert shapes[0]["type"] == "polygon" and len(shapes[0]["points"]) == 3
        assert shapes[1]["type"] == "circle" and shapes[1]["r"] == 40.0
        assert shapes[1]["fill"] == "#facc15"
        assert shapes[2]["type"] == "polygon" and len(shapes[2]["points"]) == 3

        sys_prompt, _user_prompt = build_drawing_llm_prompt("Rakete", (500.0, 281.0))
        assert '"type":"circle"' in sys_prompt

    def test_parse_llm_drawing_json_recovers_truncated_shapes(self) -> None:
        truncated = (
            '{"shapes":['
            '{"type":"circle","cx":500,"cy":281,"r":40,"stroke":"#facc15","fill":"#facc15","width":4},'
            '{"type":"polygon","points":[[500,100],[460,220],[540,220]],"stroke":"#f8fafc","fill":"#f8fafc","width":3},'
            '{"type":"rect","x":440,"y":250,"w'
        )
        shapes = parse_llm_drawing_json(truncated)
        assert len(shapes) == 2
        assert shapes[0]["type"] == "circle"
        assert shapes[1]["type"] == "polygon"

    def test_fallback_drawings_and_anchor_resolution(self) -> None:
        anchor = resolve_target_anchor("mal eine Rakete oben rechts")
        assert anchor[0] > 600 and anchor[1] < 250
        rocket = build_fallback_drawing("Rakete", anchor)
        assert len(rocket) >= 4

        heat_anchor = resolve_target_anchor("mal genau da eine Krone hin", heat_xy=(0.25, 0.75))
        assert abs(heat_anchor[0] - 250.0) < 2.0
        assert abs(heat_anchor[1] - 421.5) < 2.0

        cleaned, draw_p = extract_draw_tag('Mach ich! <draw prompt="Panda mit Hut"/>')
        assert cleaned == "Mach ich!"
        assert draw_p == "Panda mit Hut"


class TestHeatClient:
    def test_parse_heat_message_and_target_memory(self) -> None:
        ev = parse_heat_message(
            '{"type": "click", "id": "166166593", "x": "0.354", "y": "0.736"}', now=50.0
        )
        assert ev is not None
        assert ev.twitch_user_id == "166166593"
        assert abs(ev.x - 0.354) < 1e-4

        anon = parse_heat_message(
            '{"type": "click", "id": "A12345", "x": "1.5", "y": "-0.2"}', now=51.0
        )
        assert anon is not None
        assert anon.twitch_user_id is None
        assert anon.x == 1.0 and anon.y == 0.0

        received: list[HeatClickEvent] = []

        async def _on_click(item: HeatClickEvent) -> None:
            received.append(item)

        client = HeatClient("166166593", on_click=_on_click)
        ok = asyncio.run(
            client.handle_raw_message(
                '{"type": "click", "id": "166166593", "x": "0.4", "y": "0.6"}', now=100.0
            )
        )
        assert ok is True
        assert len(received) == 1
        assert client.get_recent_click("166166593", now=120.0) == (0.4, 0.6)
        # Rate-limit blockiert sofortigen Doppelklick innerhalb von 0.25s
        spam = asyncio.run(
            client.handle_raw_message(
                '{"type": "click", "id": "166166593", "x": "0.4", "y": "0.6"}', now=100.05
            )
        )
        assert spam is False


class TestOverlayServerHTTP:
    def test_overlay_server_starts_serves_static_and_blocks_csrf(self, tmp_path) -> None:
        import aiohttp

        async def _scenario() -> None:
            srv = OverlayServer(host="127.0.0.1", port=0, sounds_dir=tmp_path)
            await srv.start()
            # Port dynamisch auslesen
            assert srv._site is not None
            sockets = srv._site._server.sockets  # type: ignore[union-attr]
            port = sockets[0].getsockname()[1]
            base = f"http://127.0.0.1:{port}"
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(f"{base}/overlay") as r1:
                        assert r1.status == 200
                        assert "overlay-canvas" in await r1.text()
                    async with session.get(f"{base}/overlay.js") as r2:
                        assert r2.status == 200
                    # Ohne X-PandaBot-Local Header -> 403 CSRF-Schutz!
                    async with session.post(f"{base}/api/test", json={"action": "clear"}) as r3:
                        assert r3.status == 403
                    # Mit Header -> 200 OK
                    async with session.post(
                        f"{base}/api/test",
                        json={"action": "draw", "prompt": "Panda"},
                        headers={"X-PandaBot-Local": "1"},
                    ) as r4:
                        assert r4.status == 200
                        body = await r4.json()
                        assert body["ok"] is True
                        assert body["shapes"] >= 5
            finally:
                await srv.stop()

        asyncio.run(_scenario())


def test_windows_batch_launchers_use_crlf_and_safe_ascii() -> None:
    """Windows .bat-Dateien MÜSSEN CRLF und reines ASCII haben (sonst frisst cmd.exe Zeichen)."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    for name in ("start_gui.bat", "start_pandabot.bat"):
        raw = (root / name).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{name} darf kein UTF-8 BOM haben"
        assert b"\r\n" in raw, f"{name} muss CRLF enthalten"
        # Kein einzelnes LF ohne vorangehendes CR
        assert b"\n" not in raw.replace(b"\r\n", b""), f"{name} enthält Unix-LF statt CRLF"
        assert all(b < 128 for b in raw), f"{name} muss reines 7-Bit-ASCII bleiben"


def test_natural_draw_prompt_ignores_german_modal_particle_mal() -> None:
    """Deutsches Füllwort 'mal' darf niemals versehentlich den Zeichen-Modus auslösen."""
    from pandabot import extract_natural_draw_prompt

    # Keine Zeichenwünsche -> None
    assert (
        extract_natural_draw_prompt(
            "Kannst du mal kurz aktuell im Netz recherchieren, was neu in Python 3.14 ist?"
        )
        is None
    )
    assert extract_natural_draw_prompt("Sag mal was geht heute im Stream?") is None
    assert extract_natural_draw_prompt("Erzähl mir mal einen Witz") is None
    assert extract_natural_draw_prompt("Schau mal im Internet nach wie das Wetter wird") is None
    assert extract_natural_draw_prompt("Guck mal da oben") is None

    # Echte Zeichenwünsche -> Motiv inkl. Ortsangabe erhalten!
    m1 = extract_natural_draw_prompt("mal mir genau dort einen coolen Panda mit Sonnenbrille")
    assert m1 is not None
    assert "genau dort" in m1.lower() and "panda" in m1.lower()

    m2 = extract_natural_draw_prompt("zeichne mir oben rechts eine Rakete")
    assert m2 is not None
    assert "oben rechts" in m2.lower() and "rakete" in m2.lower()

    m3 = extract_natural_draw_prompt("male bitte ein Herz")
    assert m3 is not None and "herz" in m3.lower()

    m4 = extract_natural_draw_prompt("kannst du mir einen Stern aufs Overlay malen?")
    assert m4 is not None and "stern" in m4.lower()

    # Exakte User-Formulierungen inkl. Tippfehler ('kannnst') & Possessivpronomen
    m5 = extract_natural_draw_prompt(
        "kannnst du bitte ne 2d darstellung unseres sonnensystems malen"
    )
    assert m5 is not None and "sonnensystems" in m5.lower()

    m6 = extract_natural_draw_prompt("mal mir das sonnensystem in 2d")
    assert m6 is not None and "sonnensystem" in m6.lower()

    m7 = extract_natural_draw_prompt("mal mir unser sonnensystem")
    assert m7 is not None and "sonnensystem" in m7.lower()

    # Theorie-/Metafragen über Malen dürfen NICHT zeichnen
    assert extract_natural_draw_prompt("kannst du überhaupt malen?") is None
    assert extract_natural_draw_prompt("wie lernt man gut zeichnen?") is None

    # Prozeduraler 2D-Sonnensystem-Fallback inkl. großer Orbit-Ellipsen (>260px)
    solar = build_fallback_drawing("2d darstellung unseres sonnensystems", (500.0, 281.0))
    assert len(solar) >= 15
    assert any(s.get("type") == "ellipse" and float(s.get("rx", 0)) > 300 for s in solar)
