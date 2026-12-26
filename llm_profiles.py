"""LLM profile management, model-list parsers & optional SSH tunnel helpers.

Design notes
------------
- Pure official API keys + local servers ONLY (no consumer subscription CLIs).
- Secrets live only in a gitignored local JSON file (``llm_profiles.json``),
  never in version control. Environment variables from ``.env`` serve as a
  fallback for API keys.
- The control file (``.pandabot_llm_control.json``) is written atomically by
  the GUI and polled by the running bot before each LLM request so that an
  activated profile takes effect on the *next* request without restarting.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
#  Transport identifiers (pure API + Local)
# --------------------------------------------------------------------------- #

TRANSPORT_OPENAI = "openai"
TRANSPORT_GOOGLE_NATIVE = "google_native"
TRANSPORT_ANTHROPIC_NATIVE = "anthropic_native"
TRANSPORT_AUTOTUNER = "autotuner"

LOCAL_PROVIDER_IDS = frozenset({"autotuner", "local", "ollama", "lmstudio"})

# Legacy subscription CLI / coding-plan IDs removed in v2.0.
LEGACY_UNSUPPORTED_PROVIDERS = frozenset({"claude_cli", "codex_cli", "gemini_cli", "copilot_cli"})


@dataclass(frozen=True)
class ProviderPreset:
    """Static defaults for a well-known local or cloud API LLM provider."""

    id: str
    label: str
    transport: str
    base_url: str
    is_local: bool = False
    supports_system_role: bool = True
    send_repeat_penalty: bool = False
    send_llama_extras: bool = False
    max_tokens_default: int = 350
    timeout_default: float = 30.0
    key_env_names: tuple[str, ...] = ()
    model_suggestions: tuple[str, ...] = ()

    def models_url(self) -> str:
        """Endpoint for listing available models."""
        if self.transport == TRANSPORT_GOOGLE_NATIVE:
            return self.base_url.rstrip("/") + "/models"
        if self.transport == TRANSPORT_ANTHROPIC_NATIVE:
            url = self.base_url.rstrip("/")
            if url.endswith("/messages"):
                return url[: -len("/messages")] + "/models"
            return url + "/models"
        url = self.base_url.rstrip("/")
        for suffix in ("/chat/completions", "/completions"):
            if url.endswith(suffix):
                return url[: -len(suffix)] + "/models"
        return url + "/models"

    def generate_url(self, model: str) -> str:
        """Full request URL for a single completion (Google native only)."""
        clean = model
        if clean.startswith("models/"):
            clean = clean[len("models/") :]
        return self.base_url.rstrip("/") + f"/models/{clean}:generateContent"


PROVIDERS: dict[str, ProviderPreset] = {
    p.id: p
    for p in (
        # --- Lokale Server (AutoTuner als bevorzugte Steuerung!) ---
        ProviderPreset(
            id="autotuner",
            label="Lokal: AutoTuner (Auto-Discovery & Sampling-Sync)",
            transport=TRANSPORT_AUTOTUNER,
            base_url="http://127.0.0.1:1233/v1/chat/completions",
            is_local=True,
            supports_system_role=True,
            send_repeat_penalty=False,
            send_llama_extras=False,
            max_tokens_default=1536,
            timeout_default=60.0,
            model_suggestions=("@active",),
        ),
        ProviderPreset(
            id="local",
            label="Lokal: llama.cpp (llama-server)",
            transport=TRANSPORT_OPENAI,
            base_url="http://127.0.0.1:1235/v1/chat/completions",
            is_local=True,
            supports_system_role=True,
            send_repeat_penalty=True,
            send_llama_extras=True,
            max_tokens_default=220,
            timeout_default=25.0,
        ),
        ProviderPreset(
            id="ollama",
            label="Lokal: Ollama (OpenAI-API)",
            transport=TRANSPORT_OPENAI,
            base_url="http://127.0.0.1:11434/v1/chat/completions",
            is_local=True,
            supports_system_role=True,
            send_repeat_penalty=False,
            send_llama_extras=False,
            max_tokens_default=260,
            timeout_default=35.0,
            model_suggestions=("qwen2.5:7b", "gemma3:12b", "llama3.1:8b"),
        ),
        ProviderPreset(
            id="lmstudio",
            label="Lokal: LM Studio",
            transport=TRANSPORT_OPENAI,
            base_url="http://127.0.0.1:1234/v1/chat/completions",
            is_local=True,
            supports_system_role=True,
            send_repeat_penalty=False,
            send_llama_extras=False,
            max_tokens_default=260,
            timeout_default=30.0,
        ),
        # --- Offizielle Cloud-APIs (API-Key) ---
        ProviderPreset(
            id="google_native",
            label="Cloud API: Google Gemini / Gemma (native)",
            transport=TRANSPORT_GOOGLE_NATIVE,
            base_url="https://generativelanguage.googleapis.com/v1beta",
            supports_system_role=True,
            send_repeat_penalty=False,
            send_llama_extras=False,
            max_tokens_default=1024,
            timeout_default=45.0,
            key_env_names=("GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_LLM_API_KEY"),
            model_suggestions=(
                "gemma-4-31b-it",
                "gemma-4-26b-a4b-it",
                "gemini-2.5-flash",
                "gemini-2.5-flash-lite",
            ),
        ),
        ProviderPreset(
            id="anthropic_native",
            label="Cloud API: Anthropic Claude (native Messages API)",
            transport=TRANSPORT_ANTHROPIC_NATIVE,
            base_url="https://api.anthropic.com/v1/messages",
            supports_system_role=True,
            send_repeat_penalty=False,
            send_llama_extras=False,
            max_tokens_default=400,
            timeout_default=35.0,
            key_env_names=("ANTHROPIC_API_KEY",),
            model_suggestions=("claude-sonnet-4-5", "claude-haiku-4-5", "claude-opus-4-5"),
        ),
        ProviderPreset(
            id="openai",
            label="Cloud API: OpenAI",
            transport=TRANSPORT_OPENAI,
            base_url="https://api.openai.com/v1/chat/completions",
            max_tokens_default=350,
            timeout_default=30.0,
            key_env_names=("OPENAI_API_KEY",),
            model_suggestions=("gpt-4.1-mini", "gpt-4.1", "gpt-4o-mini"),
        ),
        ProviderPreset(
            id="openrouter",
            label="Cloud API: OpenRouter",
            transport=TRANSPORT_OPENAI,
            base_url="https://openrouter.ai/api/v1/chat/completions",
            max_tokens_default=350,
            timeout_default=35.0,
            key_env_names=("OPENROUTER_API_KEY",),
        ),
        ProviderPreset(
            id="groq",
            label="Cloud API: Groq",
            transport=TRANSPORT_OPENAI,
            base_url="https://api.groq.com/openai/v1/chat/completions",
            max_tokens_default=350,
            timeout_default=25.0,
            key_env_names=("GROQ_API_KEY",),
        ),
        ProviderPreset(
            id="mistral",
            label="Cloud API: Mistral AI",
            transport=TRANSPORT_OPENAI,
            base_url="https://api.mistral.ai/v1/chat/completions",
            max_tokens_default=350,
            timeout_default=30.0,
            key_env_names=("MISTRAL_API_KEY",),
        ),
        ProviderPreset(
            id="deepseek",
            label="Cloud API: DeepSeek",
            transport=TRANSPORT_OPENAI,
            base_url="https://api.deepseek.com/chat/completions",
            max_tokens_default=350,
            timeout_default=35.0,
            key_env_names=("DEEPSEEK_API_KEY",),
            model_suggestions=("deepseek-chat", "deepseek-reasoner"),
        ),
        ProviderPreset(
            id="xai",
            label="Cloud API: xAI (Grok)",
            transport=TRANSPORT_OPENAI,
            base_url="https://api.x.ai/v1/chat/completions",
            max_tokens_default=350,
            timeout_default=30.0,
            key_env_names=("XAI_API_KEY",),
        ),
        ProviderPreset(
            id="zai",
            label="Cloud API: Z.AI (GLM Standard-API)",
            transport=TRANSPORT_OPENAI,
            base_url="https://api.z.ai/api/paas/v4/chat/completions",
            max_tokens_default=350,
            timeout_default=45.0,
            key_env_names=("ZAI_API_KEY", "Z_AI_API_KEY", "ZHIPU_API_KEY"),
            model_suggestions=("glm-4.7", "glm-4.6", "glm-4.5-air"),
        ),
        ProviderPreset(
            id="custom",
            label="Custom OpenAI-kompatible API",
            transport=TRANSPORT_OPENAI,
            base_url="",
            max_tokens_default=350,
            timeout_default=30.0,
        ),
    )
}


# --------------------------------------------------------------------------- #
#  Model-ID normalisation
# --------------------------------------------------------------------------- #

GOOGLE_MODEL_ALIASES: dict[str, str] = {
    "gemini-4-31b-it": "gemma-4-31b-it",
    "google/gemma-4-31b-it": "gemma-4-31b-it",
    "gemma-4-26b-a4b": "gemma-4-26b-a4b-it",
    "gemini-4-26b-a4b": "gemma-4-26b-a4b-it",
    "gemini-4-26b-a4b-it": "gemma-4-26b-a4b-it",
    "google/gemma-4-26b-a4b": "gemma-4-26b-a4b-it",
    "google/gemma-4-26b-a4b-it": "gemma-4-26b-a4b-it",
    "gemma-4-26b-it-a4b": "gemma-4-26b-a4b-it",
    "gemma-4-26b-a4b-it-a4b": "gemma-4-26b-a4b-it",
}


def normalize_model_id(model: str, *, provider: str = "") -> str:
    """Normalise a model ID for requests."""
    model = model.strip()
    if model.startswith("models/"):
        model = model[len("models/") :]
    if provider in ("google_native", "google"):
        model = GOOGLE_MODEL_ALIASES.get(model.lower(), model)
    return model


# --------------------------------------------------------------------------- #
#  Local .env fallback (standalone GUI does not import config.py)
# --------------------------------------------------------------------------- #


def _dotenv_first(*names: str) -> str:
    """Read the first named value from the repo ``.env`` without logging it."""
    path = Path(os.getenv("PANDABOT_ENV_FILE", Path(__file__).resolve().parent / ".env"))
    if not path.is_file():
        return ""
    wanted = set(names)
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return ""
    values: dict[str, str] = {}
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, value = line.split("=", 1)
        key = key.strip()
        if key not in wanted:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        values[key] = value
    return next((values[name] for name in names if values.get(name)), "")


# --------------------------------------------------------------------------- #
#  LLM profile dataclass
# --------------------------------------------------------------------------- #


@dataclass
class LLMProfile:
    """A complete, self-contained local or API LLM configuration."""

    name: str = ""
    provider: str = "custom"
    api_key: str = ""
    endpoint: str = ""
    model: str = ""
    max_tokens: int = 350
    temperature: float = 0.75
    top_p: float = 0.92
    timeout: float = 30.0
    use_system_role: bool = True
    send_repeat_penalty: bool = False
    send_llama_extras: bool = False
    repeat_penalty: float = 1.15
    delegate_sampling: bool = False

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["model"] = normalize_model_id(self.model, provider=self.provider)
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LLMProfile:
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        filtered = {k: v for k, v in data.items() if k in known}
        # Migrate legacy zai_coding Abo-Endpoint cleanly to standard Z.AI API.
        if filtered.get("provider") == "zai_coding":
            filtered["provider"] = "zai"
            ep = str(filtered.get("endpoint") or "")
            if "/api/coding/" in ep:
                filtered["endpoint"] = ep.replace("/api/coding/", "/api/")
        prof = cls(**filtered)
        prof.model = normalize_model_id(prof.model, provider=prof.provider)
        return prof

    @classmethod
    def from_preset(cls, name: str, provider_id: str) -> LLMProfile:
        preset = PROVIDERS.get(provider_id, PROVIDERS["custom"])
        return cls(
            name=name,
            provider=preset.id,
            endpoint=preset.base_url,
            model=preset.model_suggestions[0] if preset.id == "autotuner" else "",
            max_tokens=preset.max_tokens_default,
            timeout=preset.timeout_default,
            use_system_role=preset.supports_system_role,
            send_repeat_penalty=preset.send_repeat_penalty,
            send_llama_extras=preset.send_llama_extras,
            temperature=0.75,
            top_p=0.92,
            repeat_penalty=1.15,
            delegate_sampling=(preset.id == "autotuner"),
        )

    def resolve_api_key(self) -> str:
        """Return the stored key, AutoTuner discovery token, or env/.env fallback."""
        if self.api_key:
            return self.api_key
        if self.provider == "autotuner":
            from autotuner_client import discover_autotuner

            disc = discover_autotuner()
            return disc.token if disc.enabled else ""
        preset = PROVIDERS.get(self.provider)
        if not preset:
            return ""
        for env_name in preset.key_env_names:
            val = os.getenv(env_name)
            if val:
                return val
        return _dotenv_first(*preset.key_env_names)

    def effective_endpoint(self) -> str:
        """The endpoint to use: AutoTuner discovery, profile override, or default."""
        if self.provider == "autotuner":
            from autotuner_client import discover_autotuner

            disc = discover_autotuner()
            if disc.enabled:
                return disc.chat_completions_url
        preset = PROVIDERS.get(self.provider)
        endpoint = self.endpoint or (preset.base_url if preset else "")
        if self.transport() == TRANSPORT_GOOGLE_NATIVE:
            clean = endpoint.rstrip("/")
            for suffix in ("/openai/chat/completions", "/openai"):
                if clean.endswith(suffix):
                    return clean[: -len(suffix)]
        return endpoint

    def transport(self) -> str:
        preset = PROVIDERS.get(self.provider)
        return preset.transport if preset else TRANSPORT_OPENAI


# --------------------------------------------------------------------------- #
#  Profile store (atomic, restricted-permission JSON)
# --------------------------------------------------------------------------- #

DEFAULT_PROFILES_PATH = Path(__file__).resolve().parent / "llm_profiles.json"


def _atomic_write(path: Path, data: str) -> None:
    """Write *data* to *path* atomically with best-effort 0600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        _try_restrict_perms(Path(tmp_name))
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    _try_restrict_perms(path)


def _try_restrict_perms(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


@dataclass
class ProfileStore:
    """Persistent collection of LLM profiles plus the active selection."""

    path: Path = DEFAULT_PROFILES_PATH
    profiles: dict[str, LLMProfile] = field(default_factory=dict)
    active: str = ""

    @classmethod
    def load(cls, path: Path | str = DEFAULT_PROFILES_PATH) -> ProfileStore:
        p = Path(path)
        store = cls(path=p)
        if not p.exists():
            return store
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return store
        for name, pdict in raw.get("profiles", {}).items():
            if not isinstance(pdict, dict):
                continue
            # Skip removed consumer-subscription CLI entries cleanly on load.
            if str(pdict.get("provider", "")) in LEGACY_UNSUPPORTED_PROVIDERS:
                continue
            store.profiles[name] = LLMProfile.from_dict(pdict)
        store.active = raw.get("active", "")
        if store.active and store.active not in store.profiles:
            store.active = ""
        return store

    def save(self) -> None:
        data = {
            "active": self.active,
            "profiles": {name: prof.to_dict() for name, prof in self.profiles.items()},
        }
        _atomic_write(self.path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    def upsert(self, profile: LLMProfile) -> None:
        self.profiles[profile.name] = profile

    def delete(self, name: str) -> None:
        if name in self.profiles:
            del self.profiles[name]
        if self.active == name:
            self.active = ""

    def get_active(self) -> LLMProfile | None:
        return self.profiles.get(self.active)

    def names(self) -> list[str]:
        return sorted(self.profiles.keys())


# --------------------------------------------------------------------------- #
#  Control file (runtime profile switching without bot restart)
# --------------------------------------------------------------------------- #

DEFAULT_CONTROL_PATH = Path(__file__).resolve().parent / ".pandabot_llm_control.json"


def _control_dict(profile: LLMProfile) -> dict[str, Any]:
    """Serialise a profile for the control file (consumed by the bot, NO key)."""
    return {
        "profile_name": profile.name,
        "provider": profile.provider,
        "transport": profile.transport(),
        "endpoint": profile.effective_endpoint(),
        "model": normalize_model_id(profile.model, provider=profile.provider),
        "max_tokens": profile.max_tokens,
        "temperature": profile.temperature,
        "top_p": profile.top_p,
        "timeout": profile.timeout,
        "use_system_role": profile.use_system_role,
        "send_repeat_penalty": profile.send_repeat_penalty,
        "send_llama_extras": profile.send_llama_extras,
        "repeat_penalty": profile.repeat_penalty,
        "delegate_sampling": profile.delegate_sampling,
        "timestamp": time.time(),
    }


def write_control_file(profile: LLMProfile, path: Path | str = DEFAULT_CONTROL_PATH) -> None:
    """Atomically write the active profile for the running bot to pick up."""
    _atomic_write(Path(path), json.dumps(_control_dict(profile), indent=2) + "\n")


def read_control_file(path: Path | str = DEFAULT_CONTROL_PATH) -> dict[str, Any] | None:
    p = Path(path)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def resolve_control_api_key(
    data: dict[str, Any], profiles_path: Path | str = DEFAULT_PROFILES_PATH
) -> str:
    """Resolve the API key for a control-file profile switch."""
    direct = data.get("api_key")
    if isinstance(direct, str) and direct:
        return direct
    store = ProfileStore.load(profiles_path)
    profile = store.profiles.get(str(data.get("profile_name", "")))
    if profile is not None:
        key = profile.resolve_api_key()
        if key:
            return key
    fallback = LLMProfile(name="", provider=str(data.get("provider", "custom")))
    return fallback.resolve_api_key()


# --------------------------------------------------------------------------- #
#  Model-list request builders & parsers
# --------------------------------------------------------------------------- #


def build_models_request(endpoint: str, api_key: str, transport: str) -> tuple[str, dict[str, str]]:
    """Build (url, headers) for a GET /models request."""
    if transport == TRANSPORT_GOOGLE_NATIVE:
        url = endpoint.rstrip("/") + "/models"
        headers = {"x-goog-api-key": api_key}
        return url, headers
    if transport == TRANSPORT_ANTHROPIC_NATIVE:
        url = endpoint.rstrip("/")
        if url.endswith("/messages"):
            url = url[: -len("/messages")] + "/models"
        else:
            url = url + "/models"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }
        return url, headers

    url = endpoint.rstrip("/")
    for suffix in ("/chat/completions", "/completions"):
        if url.endswith(suffix):
            url = url[: -len(suffix)] + "/models"
            break
    else:
        url = url + "/models"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    return url, headers


def parse_openai_models(raw_json: str) -> list[str]:
    """Parse an OpenAI-compatible ``GET /models`` response."""
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, dict):
        return []
    models: list[str] = []
    for entry in data.get("data", []):
        if not isinstance(entry, dict):
            continue
        model_id = entry.get("id")
        if isinstance(model_id, str) and model_id.strip():
            models.append(model_id.strip())
    return sorted(set(models))


def parse_google_models(raw_json: str) -> list[str]:
    """Parse a Google ``GET /v1beta/models`` response."""
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, dict):
        return []
    models: list[str] = []
    for entry in data.get("models", []):
        if not isinstance(entry, dict):
            continue
        name = entry.get("name", "")
        methods = entry.get("supportedGenerationMethods", [])
        if "generateContent" not in methods:
            continue
        clean = name.removeprefix("models/") if name.startswith("models/") else name
        if clean:
            models.append(clean)
    return sorted(set(models))


def parse_anthropic_models(raw_json: str) -> list[str]:
    """Parse an Anthropic ``GET /v1/models`` response."""
    return parse_openai_models(raw_json)


def parse_models_for_transport(raw: str, transport: str) -> list[str]:
    if transport == TRANSPORT_GOOGLE_NATIVE:
        return parse_google_models(raw)
    if transport == TRANSPORT_ANTHROPIC_NATIVE:
        return parse_anthropic_models(raw)
    models = parse_openai_models(raw)
    if transport == TRANSPORT_AUTOTUNER:
        return ["@active", *models]
    return models


# --------------------------------------------------------------------------- #
#  Optional SSH tunnel for forwarding a remote personal llama-server
# --------------------------------------------------------------------------- #


def find_executable(name: str) -> str | None:
    """Find an executable on PATH (used for optional SSH port forwarding)."""
    discovered = shutil.which(name)
    if discovered and Path(discovered).is_file():
        return discovered
    if sys.platform == "win32":
        system32_ssh = (
            Path(os.getenv("WINDIR", r"C:\Windows")) / "System32" / "OpenSSH" / f"{name}.exe"
        )
        if system32_ssh.is_file():
            return str(system32_ssh)
    return None


@dataclass(frozen=True)
class SSHTunnelConfig:
    """Configuration for a local SSH port-forward tunnel."""

    host: str = ""
    user: str = ""
    ssh_port: int = 22
    identity_file: str = ""
    local_port: int = 8080
    remote_host: str = "127.0.0.1"
    remote_port: int = 8080

    def validate(self) -> str | None:
        if not self.host:
            return "SSH-Host fehlt."
        if not self.user:
            return "SSH-User fehlt."
        if self.local_port < 1 or self.local_port > 65535:
            return "Local Port muss zwischen 1 und 65535 liegen."
        if self.remote_port < 1 or self.remote_port > 65535:
            return "Remote Port muss zwischen 1 und 65535 liegen."
        if self.ssh_port < 1 or self.ssh_port > 65535:
            return "SSH Port muss zwischen 1 und 65535 liegen."
        return None

    def local_endpoint(self) -> str:
        return f"http://127.0.0.1:{self.local_port}/v1/chat/completions"


def build_ssh_tunnel_command(cfg: SSHTunnelConfig) -> list[str]:
    """Build an SSH local-forward command as an argument list (no shell)."""
    exe = find_executable("ssh")
    if not exe:
        raise FileNotFoundError(
            "SSH ('ssh') nicht im PATH gefunden. Installiere einen OpenSSH-Client."
        )
    error = cfg.validate()
    if error:
        raise ValueError(error)

    args = [
        exe,
        "-N",
        "-L",
        f"127.0.0.1:{cfg.local_port}:{cfg.remote_host}:{cfg.remote_port}",
        "-p",
        str(cfg.ssh_port),
        "-o",
        "BatchMode=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ServerAliveInterval=30",
    ]
    if cfg.identity_file:
        args.extend(["-i", cfg.identity_file])
    args.append(f"{cfg.user}@{cfg.host}")
    return args
