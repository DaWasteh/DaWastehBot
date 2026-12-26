"""Tests for llm_profiles.py: pure API/local profiles, parsers, control file, SSH."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from llm_profiles import (
    GOOGLE_MODEL_ALIASES,
    PROVIDERS,
    TRANSPORT_ANTHROPIC_NATIVE,
    LLMProfile,
    ProfileStore,
    SSHTunnelConfig,
    build_models_request,
    build_ssh_tunnel_command,
    normalize_model_id,
    parse_anthropic_models,
    parse_google_models,
    parse_openai_models,
    read_control_file,
    resolve_control_api_key,
    write_control_file,
)


class TestNormalizeModelId:
    def test_strips_models_prefix(self) -> None:
        assert normalize_model_id("models/gemma-4-31b-it") == "gemma-4-31b-it"

    def test_google_alias_a4b(self) -> None:
        assert (
            normalize_model_id("gemma-4-26b-a4b", provider="google_native") == "gemma-4-26b-a4b-it"
        )

    def test_google_alias_gemini_typo(self) -> None:
        assert normalize_model_id("gemini-4-31b-it", provider="google") == "gemma-4-31b-it"

    def test_non_google_unchanged(self) -> None:
        assert normalize_model_id("gpt-4o", provider="openai") == "gpt-4o"

    def test_known_aliases_all_normalize(self) -> None:
        for alias, expected in GOOGLE_MODEL_ALIASES.items():
            assert normalize_model_id(alias, provider="google_native") == expected


class TestProfileStore:
    def test_load_empty(self, tmp_path: Path) -> None:
        store = ProfileStore.load(tmp_path / "nonexistent.json")
        assert store.profiles == {}
        assert store.active == ""

    def test_save_and_reload(self, tmp_path: Path) -> None:
        path = tmp_path / "profiles.json"
        store = ProfileStore(path=path)
        prof = LLMProfile(
            name="Test",
            provider="anthropic_native",
            api_key="sk-ant-test",
            endpoint="https://api.anthropic.com/v1/messages",
            model="claude-sonnet-4-5",
        )
        store.upsert(prof)
        store.active = "Test"
        store.save()

        reloaded = ProfileStore.load(path)
        assert "Test" in reloaded.profiles
        assert reloaded.active == "Test"
        assert reloaded.profiles["Test"].api_key == "sk-ant-test"
        assert reloaded.profiles["Test"].transport() == TRANSPORT_ANTHROPIC_NATIVE

    def test_legacy_cli_profiles_skipped_and_zai_coding_migrated(self, tmp_path: Path) -> None:
        path = tmp_path / "profiles.json"
        path.write_text(
            json.dumps(
                {
                    "active": "Abo: Claude Code",
                    "profiles": {
                        "Abo: Claude Code": {"name": "Abo: Claude Code", "provider": "claude_cli"},
                        "ZAI Old": {
                            "name": "ZAI Old",
                            "provider": "zai_coding",
                            "endpoint": "https://api.z.ai/api/coding/paas/v4/chat/completions",
                            "model": "glm-4.7",
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        store = ProfileStore.load(path)
        assert "Abo: Claude Code" not in store.profiles
        assert store.active == ""
        assert store.profiles["ZAI Old"].provider == "zai"
        assert store.profiles["ZAI Old"].endpoint == "https://api.z.ai/api/paas/v4/chat/completions"

    def test_delete(self, tmp_path: Path) -> None:
        path = tmp_path / "profiles.json"
        store = ProfileStore(path=path)
        store.upsert(LLMProfile(name="A", provider="custom"))
        store.upsert(LLMProfile(name="B", provider="custom"))
        store.active = "A"
        store.delete("A")
        assert "A" not in store.profiles
        assert store.active == ""
        assert "B" in store.profiles


class TestLLMProfileAndPresets:
    def test_no_subscription_cli_presets_exist(self) -> None:
        for cid in ("claude_cli", "codex_cli", "gemini_cli", "copilot_cli", "zai_coding"):
            assert cid not in PROVIDERS

    def test_local_and_cloud_api_presets_exist(self) -> None:
        for pid in (
            "local",
            "ollama",
            "lmstudio",
            "google_native",
            "anthropic_native",
            "openai",
            "deepseek",
            "zai",
        ):
            assert pid in PROVIDERS

    def test_resolve_api_key_env_and_dotenv_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text('ANTHROPIC_API_KEY="dotenv-ant"\n', encoding="utf-8")
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.setenv("PANDABOT_ENV_FILE", str(env_file))
        prof = LLMProfile(name="Claude", provider="anthropic_native", api_key="")
        assert prof.resolve_api_key() == "dotenv-ant"

    def test_old_google_openai_endpoint_is_migrated(self) -> None:
        prof = LLMProfile(
            name="Google",
            provider="google_native",
            endpoint="https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        )
        assert prof.effective_endpoint() == "https://generativelanguage.googleapis.com/v1beta"

    def test_models_requests_and_parsers(self) -> None:
        url, headers = build_models_request(
            "https://api.anthropic.com/v1/messages", "sk-ant", TRANSPORT_ANTHROPIC_NATIVE
        )
        assert url == "https://api.anthropic.com/v1/models"
        assert headers["x-api-key"] == "sk-ant"
        assert headers["anthropic-version"] == "2023-06-01"
        assert parse_anthropic_models(json.dumps({"data": [{"id": "claude-sonnet-4-5"}]})) == [
            "claude-sonnet-4-5"
        ]
        assert parse_openai_models(json.dumps({"data": [{"id": "gpt-4o"}]})) == ["gpt-4o"]
        assert parse_google_models(
            json.dumps(
                {
                    "models": [
                        {
                            "name": "models/gemma-4-31b-it",
                            "supportedGenerationMethods": ["generateContent"],
                        },
                        {"name": "models/embed", "supportedGenerationMethods": ["embedContent"]},
                    ]
                }
            )
        ) == ["gemma-4-31b-it"]


class TestControlFileAndSSH:
    def test_control_file_omits_secret_key(self, tmp_path: Path) -> None:
        path = tmp_path / "control.json"
        prof = LLMProfile(
            name="Online",
            provider="google_native",
            api_key="super-secret",
            model="gemma-4-31b-it",
        )
        write_control_file(prof, path)
        data = read_control_file(path)
        assert data is not None
        assert "super-secret" not in path.read_text(encoding="utf-8")
        assert not data.get("api_key")

    def test_resolve_key_from_store(self, tmp_path: Path) -> None:
        p = tmp_path / "llm_profiles.json"
        store = ProfileStore(path=p)
        store.upsert(LLMProfile(name="Online", provider="openai", api_key="sk-stored"))
        store.save()
        assert (
            resolve_control_api_key({"profile_name": "Online", "provider": "openai"}, p)
            == "sk-stored"
        )

    def test_ssh_tunnel_validation_and_command(self) -> None:
        assert SSHTunnelConfig(host="", user="u").validate() is not None
        cfg = SSHTunnelConfig(host="example.com", user="bot", local_port=1235, remote_port=1235)
        assert cfg.validate() is None
        assert cfg.local_endpoint() == "http://127.0.0.1:1235/v1/chat/completions"
        try:
            args = build_ssh_tunnel_command(cfg)
        except FileNotFoundError:
            pytest.skip("ssh not installed")
        assert "-N" in args
        assert "BatchMode=yes" in args
        assert "bot@example.com" in args
