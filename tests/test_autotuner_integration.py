"""Tests für autotuner_client.py und die AutoTuner-Anbindung in llm_profiles & pandabot."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import autotuner_client as at
from config import settings
from llm_profiles import (
    PROVIDERS,
    TRANSPORT_AUTOTUNER,
    LLMProfile,
    write_control_file,
)
from pandabot import LLMClient

TOKEN = "test-autotuner-bearer-token-123456"


class _MockAutoTunerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, _fmt: str, *_args: object) -> None:
        return

    def _auth_ok(self) -> bool:
        return self.headers.get("Authorization") == f"Bearer {TOKEN}"

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if not self._auth_ok():
            self._send_json(401, {"error": {"message": "unauthorised"}})
            return
        if self.path == "/api/v1/status":
            self._send_json(
                200,
                {
                    "status": "ready",
                    "ready": True,
                    "managed_by": "manual",
                    "active_model": "qwen4-35b-a3b--test",
                    "alias": "Qwen4-35B-A3B",
                    "backend_url": "http://127.0.0.1:1235",
                    "endpoint": f"http://127.0.0.1:{self.server.server_address[1]}",
                    "active_runtime": "vulkan-b13414",
                    "devices": [
                        {
                            "index": 2,
                            "name": "AMD Radeon AI PRO R9700",
                            "vendor": "amd",
                            "backend": "vulkan",
                            "device": "Vulkan1",
                        }
                    ],
                    "launch": {
                        "thinking": True,
                        "reasoning_effort": "auto",
                        "ctx_size": 32768,
                        "gpu_layers": 999,
                        "sampling": {
                            "temperature": 1.0,
                            "top_k": 20,
                            "top_p": 0.95,
                            "min_p": 0.0,
                            "repeat_penalty": 1.0,
                            "presence_penalty": 0.0,
                        },
                    },
                },
            )
            return
        if self.path == "/api/v1/models":
            self._send_json(
                200,
                {
                    "models": [
                        {
                            "id": "qwen4-35b-a3b--test",
                            "name": "Qwen4-35B-A3B",
                            "quant": "Q6_K_XL",
                            "params_b": 35.0,
                            "context_window": 32768,
                            "reasoning": True,
                            "is_moe": True,
                            "runnable": True,
                        },
                        {
                            "id": "diffusion-non-server",
                            "name": "Diffusion",
                            "runnable": False,
                        },
                    ]
                },
            )
            return
        if self.path == "/api/v1/runtimes":
            self._send_json(
                200,
                {
                    "runtimes": [
                        {
                            "id": "vulkan-b13414",
                            "label": "llama.cpp Vulkan",
                            "backend": "vulkan",
                            "build": "b13414",
                            "is_default": True,
                            "available": True,
                        }
                    ]
                },
            )
            return
        if self.path.startswith("/api/v1/models/") and self.path.endswith("/settings"):
            self._send_json(
                200,
                {"profile_slot": "custom1", "mode": "manual", "launch_options": {"thinking": True}},
            )
            return
        self._send_json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:  # noqa: N802
        if not self._auth_ok():
            self._send_json(401, {"error": {"message": "unauthorised"}})
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        self.server.captured_posts.append((self.path, body))  # type: ignore[attr-defined]
        if self.path == "/api/v1/switch":
            self._send_json(200, {"status": "ready", "active_model": body.get("model_id")})
            return
        if self.path.startswith("/api/v1/models/") and (
            self.path.endswith("/settings/reset") or self.path.endswith("/settings")
        ):
            self._send_json(200, {"status": "ok", "body": body})
            return
        if self.path == "/api/v1/stop":
            self._send_json(200, {"status": "stopped"})
            return
        if self.path == "/v1/chat/completions":
            self._send_json(
                200,
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "reasoning_content": "Interne Ueberlegung",
                                "content": "Servus aus dem AutoTuner!",
                            }
                        }
                    ]
                },
            )
            return
        self._send_json(404, {"error": {"message": "not found"}})


@pytest.fixture
def mock_autotuner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockAutoTunerHandler)
    server.captured_posts = []  # type: ignore[attr-defined]
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    disc_file = tmp_path / "control_api.json"
    disc_file.write_text(
        json.dumps(
            {
                "schema": 1,
                "enabled": True,
                "base_url": f"http://127.0.0.1:{port}",
                "port": port,
                "token": TOKEN,
                "version": "5.8.7",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AUTOTUNER_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AUTOTUNER_CONTROL_API_KEY", raising=False)
    try:
        yield port, server.captured_posts, disc_file  # type: ignore[attr-defined]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_discovery_rejects_non_loopback_host(tmp_path: Path) -> None:
    bad = tmp_path / "control_api.json"
    bad.write_text(
        json.dumps({"enabled": True, "base_url": "http://192.168.1.99:1233", "token": TOKEN}),
        encoding="utf-8",
    )
    disc = at.discover_autotuner(bad)
    assert disc.enabled is False


def test_autotuner_client_status_models_runtimes_switch_stop(mock_autotuner) -> None:
    _port, posts, _disc = mock_autotuner
    st = at.fetch_status()
    assert st.reachable is True
    assert st.ready is True
    assert st.alias == "Qwen4-35B-A3B"
    assert st.thinking is True
    assert st.sampling["temperature"] == 1.0
    summary = at.format_sampling_summary(st)
    assert "Temp 1.0" in summary and "Top-P 0.95" in summary and "Thinking: AN" in summary

    models = at.fetch_models()
    assert [m.id for m in models] == ["qwen4-35b-a3b--test"]

    runtimes = at.fetch_runtimes()
    assert len(runtimes) == 1 and runtimes[0].id == "vulkan-b13414"

    res_sw = at.switch_model("qwen4-35b-a3b--test", runtime_id="vulkan-b13414")
    assert res_sw["status"] == "ready"
    res_stop = at.stop_model(force=True)
    assert res_stop["status"] == "stopped"
    assert any(path == "/api/v1/switch" for path, _ in posts)
    assert any(path == "/api/v1/stop" for path, _ in posts)


def test_autotuner_profile_omits_sampling_and_model_for_active_passthrough(
    mock_autotuner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _port, posts, _disc = mock_autotuner
    assert "autotuner" in PROVIDERS
    prof = LLMProfile.from_preset("AutoTuner (Live)", "autotuner")
    assert prof.transport() == TRANSPORT_AUTOTUNER
    assert prof.delegate_sampling is True
    assert prof.model == "@active"
    assert prof.resolve_api_key() == TOKEN

    # Token darf NIEMALS in die Control-Datei geschrieben werden!
    ctrl_path = tmp_path / "control.json"
    write_control_file(prof, ctrl_path)
    assert TOKEN not in ctrl_path.read_text(encoding="utf-8")

    # LLMClient-Aufruf prüfen: kein temperature/top_p/repeat_penalty/stop/model überschrieben!
    monkeypatch.setattr(settings, "llm_transport", "autotuner")
    monkeypatch.setattr(settings, "llm_model", "@active")
    monkeypatch.setattr(settings, "llm_delegate_sampling", True)
    monkeypatch.setattr(settings, "llm_send_llama_extras", True)
    monkeypatch.setattr(settings, "llm_max_tokens", 1536)
    monkeypatch.setattr(settings, "llm_timeout", 15.0)

    async def _run() -> str | None:
        client = LLMClient()
        try:
            return await client.complete("Du bist PandaBot.", [("user", "DaWasteh: Servus!")])
        finally:
            await client.close()

    reply = asyncio.run(_run())
    assert reply == "Servus aus dem AutoTuner!"

    chat_posts = [body for path, body in posts if path == "/v1/chat/completions"]
    assert len(chat_posts) == 1
    sent = chat_posts[0]
    assert "model" not in sent
    assert "temperature" not in sent
    assert "top_p" not in sent
    assert "repeat_penalty" not in sent
    assert "stop" not in sent
    assert "chat_template_kwargs" not in sent
    # Kein <think></think> Assistant-Prefill im Verlauf!
    assert all(m["role"] != "assistant" for m in sent["messages"])

    # Im raw_json_mode (KI-Zeichnen) wird Thinking deaktiviert & max_tokens >= 2800 gesetzt!
    async def _run_raw_json() -> str | None:
        client = LLMClient()
        try:
            return await client.complete(
                "Gib JSON aus.", [("user", "Zeichne ein Sonnensystem")], raw_json_mode=True
            )
        finally:
            await client.close()

    raw_reply = asyncio.run(_run_raw_json())
    assert raw_reply is not None
    raw_posts = [body for path, body in posts if path == "/v1/chat/completions"]
    assert len(raw_posts) == 2
    sent_json = raw_posts[1]
    assert sent_json["max_tokens"] >= 2800
    assert sent_json["chat_template_kwargs"] == {"enable_thinking": False, "thinking": False}
    assert sent_json["reasoning_budget"] == 0


def test_device_target_settings_and_format_active_devices(tmp_path: Path) -> None:
    cfg_path = tmp_path / "autotuner_settings.json"
    cfg_path.write_text(json.dumps({"theme": "dark", "port": 1233}), encoding="utf-8")

    assert at.get_forced_device(cfg_path) == "auto"

    assert at.set_forced_device("R9700", cfg_path) == "R9700"
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["forced_gpu"] == "R9700"
    assert saved["theme"] == "dark"  # bestehende AutoTuner-Keys bleiben erhalten
    assert at.get_forced_device(cfg_path) == "R9700"

    assert at.set_forced_device("rx9070xt", cfg_path) == "RX 9070 XT"
    assert at.get_forced_device(cfg_path) == "RX 9070 XT"

    assert at.set_forced_device("CPU (Nur Prozessor / RAM)", cfg_path) == "cpu"
    saved_cpu = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "forced_gpu" not in saved_cpu
    assert at.get_forced_device(cfg_path) == "cpu"

    assert at.set_forced_device("auto", cfg_path) == "auto"
    saved_auto = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "forced_gpu" not in saved_auto
    assert at.get_forced_device(cfg_path) == "auto"

    st_single = at.AutoTunerStatus(
        reachable=True, ready=True, active_devices=["AMD Radeon AI PRO R9700"], gpu_layers=999
    )
    assert at.format_active_devices(st_single) == "R9700"
    st_dual = at.AutoTunerStatus(
        reachable=True,
        ready=True,
        active_devices=["AMD Radeon AI PRO R9700", "AMD Radeon RX 9070 XT"],
        gpu_layers=999,
    )
    assert at.format_active_devices(st_dual) == "R9700 + RX 9070 XT"
    st_cpu = at.AutoTunerStatus(
        reachable=True,
        ready=True,
        active_devices=["AMD Radeon AI PRO R9700"],
        gpu_layers=0,
    )
    assert at.format_active_devices(st_cpu) == "CPU (ngl=0)"


def test_switch_model_device_target_gpu_pinning_and_cpu_slot_reset(
    mock_autotuner, tmp_path: Path
) -> None:
    _port, posts, _disc = mock_autotuner
    st = at.fetch_status()
    assert st.active_devices == ["AMD Radeon AI PRO R9700"]
    assert st.gpu_layers == 999
    assert at.format_active_devices(st) == "R9700"

    cfg_path = tmp_path / "autotuner_settings.json"

    # 1. Wechsel auf RX 9070 XT: forced_gpu setzen & force_restart=True
    at.switch_model(
        "qwen4-35b-a3b--test",
        runtime_id="vulkan-b13414",
        device_target="RX 9070 XT",
        settings_path=cfg_path,
    )
    assert json.loads(cfg_path.read_text(encoding="utf-8"))["forced_gpu"] == "RX 9070 XT"
    sw1 = [body for path, body in posts if path == "/api/v1/switch"][-1]
    assert sw1["force_restart"] is True
    assert "settings" not in sw1

    # 2. Wechsel auf CPU: forced_gpu weg, custom4 ngl=0 & vorherigen Slot (custom1) merken
    at.switch_model("qwen4-35b-a3b--test", device_target="cpu", settings_path=cfg_path)
    cfg_after_cpu = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "forced_gpu" not in cfg_after_cpu
    assert cfg_after_cpu["pandabot_cpu_models"]["qwen4-35b-a3b--test"] == "custom1"
    sw2 = [body for path, body in posts if path == "/api/v1/switch"][-1]
    assert sw2["force_restart"] is True
    assert sw2["settings"] == {"profile_slot": "custom4", "mode": "manual", "ngl": 0}

    # 3. Wechsel zurück auf R9700: custom4 resetten, custom1 wiederwählen & forced_gpu=R9700
    at.switch_model("qwen4-35b-a3b--test", device_target="R9700", settings_path=cfg_path)
    cfg_after_gpu = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cfg_after_gpu["forced_gpu"] == "R9700"
    assert "pandabot_cpu_models" not in cfg_after_gpu
    assert any(
        path.endswith("/settings/reset") and body == {"profile_slot": "custom4"}
        for path, body in posts
    )
    assert any(
        path.endswith("/settings") and body == {"profile_slot": "custom1"} for path, body in posts
    )


def test_context_limit_settings_and_switch_model_transitions(
    mock_autotuner, tmp_path: Path
) -> None:
    _port, posts, _disc = mock_autotuner
    cfg_path = tmp_path / "autotuner_settings.json"

    # Parsing & Persistence
    assert at.get_forced_context(cfg_path) == ("auto", at.DEFAULT_CUSTOM_CTX)
    assert at.try_parse_context_tokens("24k") == 24576
    assert at.try_parse_context_tokens("24576") == 24576
    assert at.try_parse_context_tokens("500") is None
    assert at.try_parse_context_tokens("abc") is None

    assert at.set_forced_context("16k", settings_path=cfg_path) == ("16k", 16384)
    assert at.set_forced_context("32k", settings_path=cfg_path) == ("32k", 32768)
    assert at.set_forced_context("64k", settings_path=cfg_path) == ("64k", 65536)
    assert at.set_forced_context("[Benutzerdefiniert]", "20k", settings_path=cfg_path) == (
        "custom",
        20480,
    )
    assert at.get_forced_context(cfg_path) == ("custom", 20480)
    assert at.set_forced_context("Auto", settings_path=cfg_path) == ("auto", None)

    st = at.fetch_status()
    assert "Ctx 32k" in at.format_sampling_summary(st)

    # 1. GPU + 16k -> mode="auto", ctx=16384 (kein ngl=0)
    at.switch_model(
        "qwen4-35b-a3b--test",
        device_target="R9700",
        ctx_mode="16k",
        settings_path=cfg_path,
    )
    sw1 = [body for path, body in posts if path == "/api/v1/switch"][-1]
    assert sw1["force_restart"] is True
    assert sw1["settings"] == {"profile_slot": "custom4", "mode": "auto", "ctx": 16384}

    # 2. CPU + 32k -> reset custom4 zuerst, dann mode="manual", ngl=0, ctx=32768
    posts.clear()
    at.switch_model(
        "qwen4-35b-a3b--test",
        device_target="cpu",
        ctx_mode="32k",
        settings_path=cfg_path,
    )
    assert any(path.endswith("/settings/reset") for path, _ in posts)
    sw2 = [body for path, body in posts if path == "/api/v1/switch"][-1]
    assert sw2["settings"] == {"profile_slot": "custom4", "mode": "manual", "ngl": 0, "ctx": 32768}

    # 3. Zurück auf R9700 + Benutzerdefiniert 24576 -> reset custom4 (ngl=0 weg!), mode="auto", ctx=24576
    posts.clear()
    at.switch_model(
        "qwen4-35b-a3b--test",
        device_target="R9700",
        ctx_mode="custom",
        ctx_tokens=24576,
        settings_path=cfg_path,
    )
    assert any(path.endswith("/settings/reset") for path, _ in posts)
    sw3 = [body for path, body in posts if path == "/api/v1/switch"][-1]
    assert sw3["settings"] == {"profile_slot": "custom4", "mode": "auto", "ctx": 24576}

    # 4. Zurück auf Auto + Auto -> reset custom4, stellt custom1 wieder her, kein settings-Override
    posts.clear()
    at.switch_model(
        "qwen4-35b-a3b--test",
        device_target="auto",
        ctx_mode="auto",
        settings_path=cfg_path,
    )
    assert any(path.endswith("/settings/reset") for path, _ in posts)
    assert any(
        path.endswith("/settings") and body == {"profile_slot": "custom1"} for path, body in posts
    )
    sw4 = [body for path, body in posts if path == "/api/v1/switch"][-1]
    assert "settings" not in sw4


def test_parse_chat_template_thinking_across_model_families(tmp_path: Path) -> None:
    import struct

    # 1. Qwen4: Off, Low, High, XHigh (kein Medium, kein Max)
    qwen4_tmpl = (
        "{%- set enable_thinking = enable_thinking | default(none) -%}\n"
        "{%- set reasoning_effort = reasoning_effort | default(none) -%}\n"
        "{%- if reasoning_effort is not none and reasoning_effort not in ('xhigh', 'high', 'low', 'off') -%}\n"
        "{{- raise_exception('Supported efforts are xhigh, high, low and off.') -}}\n"
    )
    c_qwen4 = at.parse_chat_template_thinking(qwen4_tmpl, supports_thinking_hint=True)
    assert c_qwen4.supports_thinking is True and c_qwen4.is_binary is False
    assert c_qwen4.can_disable is True
    assert c_qwen4.levels == ("default", "off", "low", "high", "xhigh")
    assert c_qwen4.resolve_slot("medium") is None and c_qwen4.resolve_slot("max") is None

    # 2. Muse-Glimmer-1.5: Low, Med, High, XHigh (KEIN Off, KEIN Max!)
    muse_tmpl = (
        "{%- set reasoning_effort = reasoning_effort | default('xhigh', true) -%}\n"
        "{%- set reasoning_effort_map = {'low': 8, 'medium': 32, 'high': 256, 'xhigh': 512} -%}\n"
        "{{- raise_exception('Expected one of: low, medium, high, xhigh.') -}}\n"
    )
    c_muse = at.parse_chat_template_thinking(muse_tmpl, supports_thinking_hint=True)
    assert c_muse.supports_thinking is True and c_muse.can_disable is False
    assert c_muse.levels == ("default", "low", "medium", "high", "xhigh")
    assert c_muse.resolve_slot("off") is None and c_muse.resolve_slot("max") is None

    # 3. Qwen3.8: Off, Low, Med, XHigh (alias 'high' -> 'xhigh' wird nicht doppelt gelistet)
    qwen38_tmpl = (
        "{%- if enable_thinking is undefined or enable_thinking is true %}\n"
        "{%- set resolved_reasoning_effort = reasoning_effort|default('xhigh') %}\n"
        "{%- if resolved_reasoning_effort == 'high' %}\n"
        "{%- set resolved_reasoning_effort = 'xhigh' %}\n"
        "{%- if resolved_reasoning_effort not in ('xhigh', 'medium', 'low') %}\n"
    )
    c_qwen38 = at.parse_chat_template_thinking(qwen38_tmpl, supports_thinking_hint=True)
    assert c_qwen38.levels == ("default", "off", "low", "medium", "xhigh")

    # 4. Inkling-2-Mini: Off (via none), Min, Low, Med, High, XHigh, Max
    inkling_tmpl = (
        '{%- set effort_map = {"none": 0.0, "minimal": 0.1, "low": 0.2, "medium": 0.7, '
        '"high": 0.9, "xhigh": 0.99, "max": 0.99} -%}\n'
        "{%- set eff = reasoning_effort if reasoning_effort is defined else 0.9 -%}\n"
    )
    c_ink = at.parse_chat_template_thinking(inkling_tmpl, supports_thinking_hint=True)
    assert c_ink.levels == ("default", "off", "minimal", "low", "medium", "high", "xhigh", "max")

    # 5. Gemma-4 / ThinkingCap-Qwen3.6: binäres Thinking (Default, Off, On)
    gemma_tmpl = "{%- set enable_thinking = enable_thinking | default(false) -%}\n<|channel>thought"
    c_gemma = at.parse_chat_template_thinking(gemma_tmpl, supports_thinking_hint=True)
    assert c_gemma.supports_thinking is True and c_gemma.is_binary is True
    assert c_gemma.levels == ("default", "off", "on")

    # 6. Nicht-Thinking-Modell (z. B. Llama-3.3)
    c_llama = at.parse_chat_template_thinking(
        "{%- for m in messages %}{{ m.content }}{% endfor %}", supports_thinking_hint=False
    )
    assert c_llama.supports_thinking is False

    # 7. Direkter GGUF-v3 Binär-Header-Fallback (für frisch geladene GGUFs ohne Cache!)
    gguf_file = tmp_path / "fresh_muse.gguf"
    k_bytes = b"tokenizer.chat_template"
    v_bytes = muse_tmpl.encode("utf-8")
    payload = (
        b"GGUF"
        + struct.pack("<IQQ", 3, 0, 1)
        + struct.pack("<Q", len(k_bytes))
        + k_bytes
        + struct.pack("<I", 8)
        + struct.pack("<Q", len(v_bytes))
        + v_bytes
    )
    gguf_file.write_bytes(payload)
    assert at.read_gguf_chat_template(gguf_file, settings_dir=tmp_path) == muse_tmpl


def test_switch_model_thinking_level_and_restore(mock_autotuner, tmp_path: Path) -> None:
    _port, posts, _disc = mock_autotuner
    cfg_path = tmp_path / "autotuner_settings.json"

    # 1. Thinking auf 'low' setzen -> reasoning='low' + launch_options.thinking=True
    at.switch_model(
        "qwen4-35b-a3b--test",
        thinking_level="low",
        settings_path=cfg_path,
    )
    sw1 = [body for path, body in posts if path == "/api/v1/switch"][-1]
    assert sw1["settings"] == {
        "profile_slot": "custom4",
        "mode": "auto",
        "reasoning": "low",
        "launch_options": {"thinking": True},
    }

    # 2. Thinking auf 'off' setzen -> reasoning='off' + launch_options.thinking=False
    posts.clear()
    at.switch_model(
        "qwen4-35b-a3b--test",
        thinking_level="off",
        settings_path=cfg_path,
    )
    sw2 = [body for path, body in posts if path == "/api/v1/switch"][-1]
    assert sw2["settings"] == {
        "profile_slot": "custom4",
        "mode": "auto",
        "reasoning": "off",
        "launch_options": {"thinking": False},
    }

    # 3. Zurück auf 'default' -> stellt custom1 & ursprüngliches launch_options.thinking=True wieder her!
    posts.clear()
    at.switch_model(
        "qwen4-35b-a3b--test",
        thinking_level="default",
        settings_path=cfg_path,
    )
    assert any(path.endswith("/settings/reset") for path, _ in posts)
    assert any(
        path.endswith("/settings")
        and body == {"profile_slot": "custom1", "launch_options": {"thinking": True}}
        for path, body in posts
    )
    sw3 = [body for path, body in posts if path == "/api/v1/switch"][-1]
    assert "settings" not in sw3
