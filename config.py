"""Zentrale Konfiguration für PandaBot.

Liest Werte aus Umgebungsvariablen bzw. einer ``.env``-Datei. So bleiben
Secrets (Client-ID/Secret, API-Keys) aus dem Code heraus und müssen nicht
versioniert werden. Kopiere ``.env.example`` zu ``.env`` und trage deine
Werte ein.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field

try:
    from dotenv import load_dotenv  # type: ignore[import-not-found]

    load_dotenv()
except ModuleNotFoundError:  # python-dotenv ist optional
    pass


def _require(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(
            f"Pflicht-Variable '{name}' fehlt. Lege eine .env an "
            f"(siehe .env.example) oder setze sie als Umgebungsvariable."
        )
    return value


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.lower() not in ("0", "false", "no", "off")


def _env_float(name: str, default: float) -> float:
    """Float aus der Umgebung; bei Tippfehlern Default statt Crash beim Import."""
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        return float(value)
    except ValueError:
        print(
            f"WARNUNG: {name}={value!r} ist keine gültige Zahl - nutze Default {default}.",
            file=sys.stderr,
        )
        return default


def _env_int(name: str, default: int) -> int:
    """Int aus der Umgebung; bei Tippfehlern Default statt Crash beim Import."""
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        return int(value)
    except ValueError:
        print(
            f"WARNUNG: {name}={value!r} ist keine gültige Ganzzahl - nutze Default {default}.",
            file=sys.stderr,
        )
        return default


def _first_env(*names: str) -> str | None:
    for name in names:
        value = os.getenv(name)
        if value:
            return value
    return None


def _google_native_base_url(url: str) -> str:
    """Migrate old OpenAI-compatible Google URLs to the native API base."""
    clean = url.strip().rstrip("/")
    for suffix in ("/openai/chat/completions", "/openai"):
        if clean.endswith(suffix):
            return clean[: -len(suffix)]
    return clean


@dataclass
class Settings:
    # --- Twitch / App ---
    client_id: str = field(default_factory=lambda: _require("TWITCH_CLIENT_ID"))
    client_secret: str = field(default_factory=lambda: _require("TWITCH_CLIENT_SECRET"))
    bot_id: str = field(default_factory=lambda: _require("TWITCH_BOT_ID"))
    owner_id: str = field(default_factory=lambda: _require("TWITCH_OWNER_ID"))

    channel_name: str = field(default_factory=lambda: os.getenv("TWITCH_CHANNEL", "dawasteh"))
    bot_name: str = field(default_factory=lambda: os.getenv("TWITCH_BOT_NAME", "PandaBot"))

    # --- LLM (lokaler llama-server/Ollama/LM Studio oder offizielle Cloud-APIs) ---
    llm_backend: str = field(default_factory=lambda: os.getenv("LLM_BACKEND", "ask"))
    llm_backend_label: str = "lokaler llama-server"
    llm_url: str = field(
        default_factory=lambda: os.getenv(
            "LLM_SERVER_URL", "http://127.0.0.1:1235/v1/chat/completions"
        )
    )
    llm_model: str = field(default_factory=lambda: os.getenv("LLM_MODEL", "local-model"))
    llm_api_key: str | None = field(default_factory=lambda: _first_env("LLM_API_KEY"))
    llm_temperature: float = field(default_factory=lambda: _env_float("LLM_TEMPERATURE", 0.75))
    llm_top_p: float = field(default_factory=lambda: _env_float("LLM_TOP_P", 0.92))
    llm_repeat_penalty: float = field(
        default_factory=lambda: _env_float("LLM_REPEAT_PENALTY", 1.15)
    )
    llm_send_repeat_penalty: bool = field(
        default_factory=lambda: _env_bool("LLM_SEND_REPEAT_PENALTY", True)
    )
    llm_send_llama_extras: bool = field(
        default_factory=lambda: _env_bool("LLM_SEND_LLAMA_EXTRAS", True)
    )
    llm_use_system_role: bool = field(
        default_factory=lambda: _env_bool("LLM_USE_SYSTEM_ROLE", True)
    )
    # Transport: "autotuner", "openai", "google_native" oder "anthropic_native".
    llm_transport: str = field(default_factory=lambda: os.getenv("LLM_TRANSPORT", "openai"))
    llm_delegate_sampling: bool = field(
        default_factory=lambda: _env_bool("LLM_DELEGATE_SAMPLING", False)
    )
    llm_max_tokens: int = field(default_factory=lambda: _env_int("LLM_MAX_TOKENS", 220))
    llm_timeout: float = field(default_factory=lambda: _env_float("LLM_TIMEOUT", 25))

    # --- Google/Gemma Online-Profil ---
    google_llm_url: str = field(
        default_factory=lambda: os.getenv(
            "GOOGLE_LLM_SERVER_URL",
            "https://generativelanguage.googleapis.com/v1beta",
        )
    )
    google_llm_model: str = field(
        default_factory=lambda: os.getenv("GOOGLE_LLM_MODEL", "gemma-4-31b-it")
    )
    google_llm_max_tokens: int = field(
        default_factory=lambda: _env_int("GOOGLE_LLM_MAX_TOKENS", 512)
    )
    google_llm_timeout: float = field(default_factory=lambda: _env_float("GOOGLE_LLM_TIMEOUT", 45))
    google_api_key: str | None = field(
        default_factory=lambda: _first_env("GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_LLM_API_KEY")
    )
    anthropic_api_key: str | None = field(default_factory=lambda: _first_env("ANTHROPIC_API_KEY"))
    deepseek_api_key: str | None = field(default_factory=lambda: _first_env("DEEPSEEK_API_KEY"))

    # --- Verhalten & Konversation ---
    history_length: int = field(default_factory=lambda: _env_int("HISTORY_LENGTH", 40))
    idle_threshold: int = field(default_factory=lambda: _env_int("IDLE_THRESHOLD", 900))
    idle_jitter: int = field(default_factory=lambda: _env_int("IDLE_JITTER", 90))
    idle_max_solo_messages: int = field(
        default_factory=lambda: _env_int("IDLE_MAX_SOLO_MESSAGES", 1)
    )
    context_ttl: int = field(default_factory=lambda: _env_int("CONTEXT_TTL", 120))
    max_message_length: int = 480  # Twitch-Limit ist 500; etwas Puffer.
    user_memory_dir: str = field(default_factory=lambda: os.getenv("USER_MEMORY_DIR", "uservault"))
    user_memory_enabled: bool = field(
        default_factory=lambda: _env_bool("USER_MEMORY_ENABLED", True)
    )
    obs_archive_dir: str = field(default_factory=lambda: os.getenv("OBS_ARCHIVE_DIR", ""))

    # --- Reichhaltige Chatter-Portfolios (Auto-Summary) ---
    profile_summary_after: int = field(default_factory=lambda: _env_int("PROFILE_SUMMARY_AFTER", 2))
    profile_summary_interval: int = field(
        default_factory=lambda: _env_int("PROFILE_SUMMARY_INTERVAL", 5)
    )
    profile_interactions_kept: int = field(
        default_factory=lambda: _env_int("PROFILE_INTERACTIONS_KEPT", 12)
    )
    profile_max_notes: int = field(default_factory=lambda: _env_int("PROFILE_MAX_NOTES", 12))

    # --- Lokale Config-Dateien, OBS-Overlay, Heat & Web-Recherche ---
    persona_path: str = field(
        default_factory=lambda: os.getenv("PANDABOT_PERSONA_FILE", "persona.json")
    )
    rules_path: str = field(
        default_factory=lambda: os.getenv("PANDABOT_RULES_FILE", "bot_rules.json")
    )
    sounds_dir: str = field(default_factory=lambda: os.getenv("PANDABOT_SOUNDS_DIR", "sounds"))
    overlay_enabled: bool = field(default_factory=lambda: _env_bool("OVERLAY_ENABLED", True))
    overlay_host: str = field(default_factory=lambda: os.getenv("OVERLAY_HOST", "127.0.0.1"))
    overlay_port: int = field(default_factory=lambda: _env_int("OVERLAY_PORT", 8780))
    heat_enabled: bool = field(default_factory=lambda: _env_bool("HEAT_ENABLED", True))
    research_enabled: bool = field(default_factory=lambda: _env_bool("RESEARCH_ENABLED", True))

    def _normalized_google_model(self) -> str:
        """Normalisiert häufige Vertipper/Aliase für das Google-Online-Profil."""
        model = self.google_llm_model.strip()
        aliases = {
            "gemini-4-31b-it": "gemma-4-31b-it",
            "google/gemma-4-31b-it": "gemma-4-31b-it",
            "gemini-4-26b-a4b": "gemma-4-26b-a4b-it",
            "google/gemma-4-26b-a4b": "gemma-4-26b-a4b-it",
            "gemma-4-26b-a4b": "gemma-4-26b-a4b-it",
            "gemma-4-26b-it-a4b": "gemma-4-26b-a4b-it",
            "gemma-4-26b-a4b-it-a4b": "gemma-4-26b-a4b-it",
            "google/gemma-4-26b-a4b-it": "gemma-4-26b-a4b-it",
        }
        return aliases.get(model.lower(), model)

    def apply_llm_backend(self, backend: str, *, online_model: str | None = None) -> None:
        """Aktiviert zur Laufzeit das lokale oder Google/Gemma-LLM-Profil."""
        normalized = backend.strip().lower()
        if normalized in ("0", "at", "autotuner", "auto-tuner"):
            from autotuner_client import discover_autotuner

            disc = discover_autotuner()
            self.llm_backend = "autotuner"
            self.llm_transport = "autotuner"
            self.llm_url = disc.chat_completions_url
            self.llm_model = "@active"
            self.llm_api_key = disc.token or None
            self.llm_delegate_sampling = True
            self.llm_send_repeat_penalty = False
            self.llm_send_llama_extras = False
            self.llm_use_system_role = True
            self.llm_max_tokens = max(1536, self.llm_max_tokens)
            self.llm_timeout = max(60.0, self.llm_timeout)
            self.llm_backend_label = f"AutoTuner Control API ({disc.base_url})"
            return

        if normalized in ("1", "l", "local", "lokal", "llama", "llama-server"):
            self.llm_backend = "local"
            self.llm_backend_label = f"lokaler llama-server ({self.llm_model} @ {self.llm_url})"
            return

        if normalized in (
            "2",
            "3",
            "o",
            "online",
            "google",
            "gemini",
            "gemma",
            "gemma-4-31b-it",
            "gemma-4-26b-a4b",
            "gemma-4-26b-a4b-it",
        ):
            api_key = self.google_api_key or self.llm_api_key
            if not api_key:
                raise RuntimeError(
                    "Online-LLM gewählt, aber kein Google API Key gefunden. "
                    "Setze GOOGLE_API_KEY oder GEMINI_API_KEY in deiner .env."
                )
            if online_model:
                self.google_llm_model = online_model
            elif normalized == "3":
                self.google_llm_model = "gemma-4-26b-a4b-it"
            self.llm_backend = "online"
            self.google_llm_model = self._normalized_google_model()
            self.llm_backend_label = f"Google Gemini API ({self.google_llm_model})"
            self.llm_url = _google_native_base_url(self.google_llm_url)
            self.llm_model = self.google_llm_model
            self.llm_api_key = api_key
            self.llm_max_tokens = max(512, self.google_llm_max_tokens)
            self.llm_timeout = self.google_llm_timeout
            self.llm_send_repeat_penalty = False
            self.llm_send_llama_extras = False
            self.llm_use_system_role = _env_bool("LLM_USE_SYSTEM_ROLE", True)
            self.llm_transport = "google_native"
            return

        raise ValueError("LLM_BACKEND muss 'ask', 'local' oder 'online' sein.")


settings = Settings()
