"""Einstellbare Auto-Commands, Raid-Automatik, Sound-Alerts-Detektor & Overlay-Regeln.

Alles wird lokal in ``bot_rules.json`` gespeichert, von der GUI editiert und vom
laufenden Bot automatisch per mtime-Check nachgeladen.
"""

from __future__ import annotations

import json
import os
import random
import re
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# Eingebaute WebAudio-Synthesizer-Effekte im lokalen OBS-Overlay (sofort nutzbar)
BUILTIN_SYNTH_SOUNDS: tuple[str, ...] = (
    "",
    "synth:raid_fanfare",
    "synth:chime",
    "synth:pop",
    "synth:coin",
    "synth:boing",
    "synth:magic",
    "synth:laser",
)

SUPPORTED_AUDIO_EXTENSIONS = frozenset({".mp3", ".wav", ".ogg"})


# --------------------------------------------------------------------------- #
#  Konfigurations-Dataclasses
# --------------------------------------------------------------------------- #


@dataclass
class RaidConfig:
    """Raid-Automatik: nur ``!``-Commands (kein ``/shoutout`` -> bleibt manuell)."""

    enabled: bool = True
    min_viewers: int = 1
    chat_commands: list[str] = field(default_factory=lambda: ["!so @{user}"])
    ai_greeting: bool = True
    overlay_banner: bool = True
    overlay_sound: str = "synth:raid_fanfare"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RaidConfig:
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        cfg = cls(**{k: v for k, v in data.items() if k in known})
        cfg.min_viewers = max(1, int(cfg.min_viewers))
        if not isinstance(cfg.chat_commands, list):
            cfg.chat_commands = ["!so @{user}"]
        cfg.chat_commands = [str(c).strip() for c in cfg.chat_commands if str(c).strip()]
        return cfg


@dataclass
class CommandRule:
    """Eine konfigurierbare Auto-Command-Regel (z. B. Frage nach Git -> ``!git``)."""

    id: str
    name: str
    command: str
    enabled: bool = True
    keywords: list[str] = field(default_factory=list)
    context_clues: list[str] = field(default_factory=list)
    require_context_clue: bool = True
    ai_callable: bool = True
    ai_description: str = ""
    also_ai_reply: bool = False
    cooldown_global_s: int = 45
    cooldown_user_s: int = 120
    overlay_sound: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CommandRule:
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        rule = cls(**{k: v for k, v in data.items() if k in known})
        rule.id = re.sub(r"[^a-z0-9_-]", "", rule.id.lower()) or "cmd"
        rule.command = rule.command.strip()
        rule.keywords = [str(k).strip().lower() for k in rule.keywords if str(k).strip()]
        rule.context_clues = [str(c).strip().lower() for c in rule.context_clues if str(c).strip()]
        rule.cooldown_global_s = max(3, int(rule.cooldown_global_s))
        rule.cooldown_user_s = max(3, int(rule.cooldown_user_s))
        return rule

    def is_safe_command(self) -> bool:
        """Nur ``!``-Befehle erlaubt, niemals Twitch-Mod-/Admin-Befehle (``/`` oder ``.``)."""
        cmd = self.command.strip()
        return cmd.startswith("!") and len(cmd) >= 2 and not cmd.startswith(("/", "."))


@dataclass
class AddonConfig:
    """Konfiguration für Sound Alerts, Fremd-Bots & lokale Sounds."""

    sound_alerts_enabled: bool = True
    sound_alerts_bot_names: list[str] = field(default_factory=lambda: ["soundalerts"])
    sound_alerts_react_chance: float = 0.65
    sound_alerts_cooldown_s: int = 60
    ignored_bots: list[str] = field(
        default_factory=lambda: [
            "nightbot",
            "streamelements",
            "streamlabs",
            "moobot",
            "fossabot",
            "wizebot",
        ]
    )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AddonConfig:
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        cfg = cls(**{k: v for k, v in data.items() if k in known})
        cfg.sound_alerts_react_chance = max(0.0, min(1.0, float(cfg.sound_alerts_react_chance)))
        cfg.sound_alerts_cooldown_s = max(5, int(cfg.sound_alerts_cooldown_s))
        cfg.sound_alerts_bot_names = [
            str(n).strip().lower() for n in cfg.sound_alerts_bot_names if str(n).strip()
        ] or ["soundalerts"]
        cfg.ignored_bots = [str(n).strip().lower() for n in cfg.ignored_bots if str(n).strip()]
        return cfg


@dataclass
class OverlayAndResearchConfig:
    """Einstellungen für lokales OBS-Overlay, KI-Malen, Heat & Web-Recherche."""

    overlay_enabled: bool = True
    overlay_host: str = "127.0.0.1"
    overlay_port: int = 8780
    drawing_enabled: bool = True
    drawing_duration_s: int = 25
    drawing_cooldown_s: int = 20
    drawing_permission: str = "everyone"  # "everyone" | "vip_sub_mod" | "mod_streamer"
    drawing_sound: str = "synth:magic"
    heat_enabled: bool = True
    heat_click_effect: str = "paw"  # "paw" | "ripple" | "sparkle" | "splat" | "off"
    heat_show_names: bool = True
    heat_target_drawing: bool = True
    research_enabled: bool = True
    research_sources: list[str] = field(
        default_factory=lambda: ["duckduckgo", "wikipedia", "news", "github", "weather"]
    )
    research_stream_safe: bool = True
    weather_default_location: str = "München"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OverlayAndResearchConfig:
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        cfg = cls(**{k: v for k, v in data.items() if k in known})
        cfg.overlay_port = max(1024, min(65535, int(cfg.overlay_port)))
        cfg.drawing_duration_s = max(5, min(120, int(cfg.drawing_duration_s)))
        cfg.drawing_cooldown_s = max(3, min(300, int(cfg.drawing_cooldown_s)))
        if cfg.drawing_permission not in ("everyone", "vip_sub_mod", "mod_streamer"):
            cfg.drawing_permission = "everyone"
        if cfg.heat_click_effect not in ("paw", "ripple", "sparkle", "splat", "off"):
            cfg.heat_click_effect = "paw"
        cfg.research_sources = [
            str(s).strip().lower() for s in cfg.research_sources if str(s).strip()
        ] or ["duckduckgo", "wikipedia", "weather"]
        cfg.weather_default_location = str(cfg.weather_default_location or "").strip()[:60]
        return cfg


def default_command_rules() -> list[CommandRule]:
    """Sinnvolle Start-Regeln inkl. aktivem ``!git`` bei Git-/Repo-Fragen."""
    return [
        CommandRule(
            id="git",
            name="Git / Repository-Frage",
            command="!git",
            enabled=True,
            keywords=[
                "git",
                "github",
                "repo",
                "repository",
                "quellcode",
                "sourcecode",
                "source code",
            ],
            context_clues=[
                "dein",
                "euer",
                "link",
                "wo",
                "hast",
                "gibts",
                "gibt es",
                "projekt",
                "bot",
                "code",
                "stream",
                "?",
            ],
            require_context_clue=True,
            ai_callable=True,
            ai_description="Wenn jemand nach dem Git, GitHub, Repository oder Quellcode des Streamers/Projekts fragt",
            also_ai_reply=False,
            cooldown_global_s=45,
            cooldown_user_s=120,
            overlay_sound="",
        ),
        CommandRule(
            id="discord",
            name="Discord-Einladung",
            command="!discord",
            enabled=False,
            keywords=["discord", "dc server", "community server"],
            context_clues=["dein", "euer", "link", "wo", "hast", "gibts", "gibt es", "invite", "?"],
            require_context_clue=True,
            ai_callable=True,
            ai_description="Wenn jemand nach dem Discord-Server des Streamers fragt",
            also_ai_reply=False,
            cooldown_global_s=60,
            cooldown_user_s=180,
            overlay_sound="",
        ),
        CommandRule(
            id="specs",
            name="PC-Setup / Hardware",
            command="!specs",
            enabled=False,
            keywords=["specs", "pc setup", "grafikkarte", "gpu", "hardware", "mikrofon"],
            context_clues=["dein", "welche", "welches", "was für", "nutzt du", "hast du", "?"],
            require_context_clue=True,
            ai_callable=True,
            ai_description="Wenn jemand nach PC-Specs, GPU oder Setup des Streamers fragt",
            also_ai_reply=False,
            cooldown_global_s=60,
            cooldown_user_s=180,
            overlay_sound="",
        ),
        CommandRule(
            id="socials",
            name="Socials / YouTube",
            command="!socials",
            enabled=False,
            keywords=["youtube", "socials", "instagram", "tiktok", "twitter", "bluesky"],
            context_clues=["dein", "hast du", "wo", "link", "kanal", "?"],
            require_context_clue=True,
            ai_callable=True,
            ai_description="Wenn jemand nach Social-Media-Kanälen oder YouTube fragt",
            also_ai_reply=False,
            cooldown_global_s=60,
            cooldown_user_s=180,
            overlay_sound="",
        ),
    ]


@dataclass
class BotRulesConfig:
    raid: RaidConfig = field(default_factory=RaidConfig)
    command_rules: list[CommandRule] = field(default_factory=default_command_rules)
    addons: AddonConfig = field(default_factory=AddonConfig)
    overlay: OverlayAndResearchConfig = field(default_factory=OverlayAndResearchConfig)

    def to_dict(self) -> dict[str, Any]:
        return {
            "raid": asdict(self.raid),
            "command_rules": [asdict(r) for r in self.command_rules],
            "addons": asdict(self.addons),
            "overlay": asdict(self.overlay),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BotRulesConfig:
        raid = (
            RaidConfig.from_dict(data["raid"])
            if isinstance(data.get("raid"), dict)
            else RaidConfig()
        )
        rules_raw = data.get("command_rules")
        if isinstance(rules_raw, list):
            rules = [CommandRule.from_dict(r) for r in rules_raw if isinstance(r, dict)]
        else:
            rules = default_command_rules()
        addons = (
            AddonConfig.from_dict(data["addons"])
            if isinstance(data.get("addons"), dict)
            else AddonConfig()
        )
        overlay = (
            OverlayAndResearchConfig.from_dict(data["overlay"])
            if isinstance(data.get("overlay"), dict)
            else OverlayAndResearchConfig()
        )
        return cls(raid=raid, command_rules=rules, addons=addons, overlay=overlay)


# --------------------------------------------------------------------------- #
#  Persistenter Store mit Hot-Reload
# --------------------------------------------------------------------------- #


class RulesStore:
    """Lädt/speichert ``bot_rules.json`` atomar mit mtime-Hot-Reload."""

    def __init__(self, path: str | Path = "bot_rules.json") -> None:
        self.path = Path(path)
        self.config = self.load()
        self._mtime_ns = self._current_mtime_ns()

    def _current_mtime_ns(self) -> int:
        try:
            return self.path.stat().st_mtime_ns if self.path.exists() else 0
        except OSError:
            return 0

    def load(self) -> BotRulesConfig:
        if not self.path.exists():
            return BotRulesConfig()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return BotRulesConfig()
        if not isinstance(raw, dict):
            return BotRulesConfig()
        return BotRulesConfig.from_dict(raw)

    def save(self, config: BotRulesConfig | None = None) -> None:
        if config is not None:
            self.config = config
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=self.path.name + ".", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self.config.to_dict(), fh, indent=2, ensure_ascii=False)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self._mtime_ns = self._current_mtime_ns()

    def reload_if_changed(self) -> bool:
        mtime = self._current_mtime_ns()
        if mtime > self._mtime_ns:
            self.config = self.load()
            self._mtime_ns = mtime
            return True
        return False


# --------------------------------------------------------------------------- #
#  Sound-Alerts-Parser & Command-Engine
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SoundAlertEvent:
    viewer: str
    sound_name: str
    raw_text: str


_SOUND_ALERT_PATTERNS: tuple[re.Pattern[str], ...] = (
    # EN: "User played <Sound> for 100 Bits!" / "User played <Sound> using Channel Points!"
    re.compile(
        r"^(?P<viewer>@?[A-Za-z0-9_]{2,32})\s+played\s+(?P<sound>.+?)(?:\s+(?:for|with|using)\s+.+)?[!.]*$",
        re.IGNORECASE,
    ),
    # DE: "User hat <Sound> für 100 Bits abgespielt" / "User hat den Sound <Sound> ausgelöst"
    re.compile(
        r"^(?P<viewer>@?[A-Za-z0-9_]{2,32})\s+hat\s+(?:den\s+Sound\s+)?(?P<sound>.+?)(?:\s+(?:für|mit)\s+.+?)?\s+(?:abgespielt|ausgelöst)[!.]*$",
        re.IGNORECASE,
    ),
)

_TRIGGER_CMD_TAG_RE = re.compile(
    r"""<\s*trigger_command\b[^>]*\bid\s*=\s*(?:"([a-z0-9_-]{1,40})"|'([a-z0-9_-]{1,40})')[^>]*/?\s*>""",
    re.IGNORECASE,
)


def parse_sound_alert_message(
    author_login: str,
    author_display: str,
    text: str,
    bot_names: list[str],
) -> SoundAlertEvent | None:
    """Erkennt typische Chat-Meldungen der Sound-Alerts-Extension."""
    names = {author_login.strip().lower(), author_display.strip().lower()} - {""}
    allowed = {b.strip().lower() for b in bot_names if b.strip()}
    if not (names & allowed):
        return None
    cleaned = text.strip()
    for pat in _SOUND_ALERT_PATTERNS:
        m = pat.match(cleaned)
        if m:
            viewer = m.group("viewer").lstrip("@").strip()
            sound = m.group("sound").strip(" \"'„“")
            if viewer and sound:
                return SoundAlertEvent(viewer=viewer, sound_name=sound[:80], raw_text=cleaned)
    return None


def list_available_sounds(sounds_dir: str | Path) -> list[str]:
    """Listet eingebaute Synth-Effekte + eigene lokale Audio-Dateien aus ``sounds/``."""
    options = list(BUILTIN_SYNTH_SOUNDS)
    root = Path(sounds_dir)
    if root.is_dir():
        for f in sorted(root.iterdir()):
            if f.is_file() and f.suffix.lower() in SUPPORTED_AUDIO_EXTENSIONS:
                options.append(f"file:{f.name}")
    return options


class CommandEngine:
    """Führt ausschließlich freigegebene, cooldown-geschützte Auto-Commands aus."""

    def __init__(self, store: RulesStore) -> None:
        self.store = store
        self._global_cooldowns: dict[str, float] = {}
        self._user_cooldowns: dict[tuple[str, str], float] = {}
        self._last_sound_alert_reaction: float | None = None

    @property
    def config(self) -> BotRulesConfig:
        self.store.reload_if_changed()
        return self.store.config

    def _is_on_cooldown(self, rule: CommandRule, user_id: str, now: float) -> bool:
        last_g = self._global_cooldowns.get(rule.id)
        if last_g is not None and (now - last_g) < rule.cooldown_global_s:
            return True
        last_u = self._user_cooldowns.get((rule.id, str(user_id)))
        return last_u is not None and (now - last_u) < rule.cooldown_user_s

    def _mark_triggered(self, rule: CommandRule, user_id: str, now: float) -> None:
        self._global_cooldowns[rule.id] = now
        self._user_cooldowns[(rule.id, str(user_id))] = now

    @staticmethod
    def _contains_term(lowered: str, term: str) -> bool:
        if term == "?":
            return "?" in lowered
        if " " in term:
            return term in lowered
        return re.search(rf"(?<!\w){re.escape(term)}(?!\w)", lowered) is not None

    def match_chat_rule(
        self, text: str, user_id: str, *, now: float | None = None
    ) -> CommandRule | None:
        """Deterministischer Keyword+Kontext-Abgleich für aktive Auto-Commands."""
        cleaned = (text or "").strip()
        if not cleaned or cleaned.startswith("!"):
            return None
        ts = time.monotonic() if now is None else now
        lowered = cleaned.lower()

        for rule in self.config.command_rules:
            if not rule.enabled or not rule.is_safe_command() or not rule.keywords:
                continue
            if self._is_on_cooldown(rule, user_id, ts):
                continue
            if not any(self._contains_term(lowered, kw) for kw in rule.keywords):
                continue
            if rule.require_context_clue and rule.context_clues:
                if not any(self._contains_term(lowered, clue) for clue in rule.context_clues):
                    continue
            self._mark_triggered(rule, user_id, ts)
            return rule
        return None

    def callable_command_descriptions(self) -> list[tuple[str, str, str]]:
        """Kompakte Allowlist für den LLM-System-Prompt."""
        items: list[tuple[str, str, str]] = []
        for rule in self.config.command_rules:
            if rule.enabled and rule.ai_callable and rule.is_safe_command():
                desc = rule.ai_description.strip() or rule.name
                items.append((rule.id, rule.command, desc))
        return items

    def resolve_ai_command_tag(
        self, llm_text: str, user_id: str, *, now: float | None = None
    ) -> tuple[str, CommandRule | None]:
        """Extrahiert ``<trigger_command id="..."/>`` und prüft Allowlist & Cooldown."""
        if not llm_text:
            return "", None
        m = _TRIGGER_CMD_TAG_RE.search(llm_text)
        cleaned = _TRIGGER_CMD_TAG_RE.sub("", llm_text).strip()
        if not m:
            return cleaned, None
        rule_id = (m.group(1) or m.group(2) or "").strip().lower()
        ts = time.monotonic() if now is None else now
        for rule in self.config.command_rules:
            if (
                rule.id == rule_id
                and rule.enabled
                and rule.ai_callable
                and rule.is_safe_command()
                and not self._is_on_cooldown(rule, user_id, ts)
            ):
                self._mark_triggered(rule, user_id, ts)
                return cleaned, rule
        return cleaned, None

    def format_raid_commands(
        self,
        *,
        raider_name: str,
        raider_login: str = "",
        viewers: int = 0,
        game: str = "",
    ) -> list[str]:
        """Formatiert alle konfigurierten Raid-``!``-Commands (blockiert ``/`` & ``.`` hart!)."""
        raid_cfg = self.config.raid
        if not raid_cfg.enabled or viewers < raid_cfg.min_viewers:
            return []
        safe_user = re.sub(r"[^A-Za-z0-9_]", "", raider_login or raider_name) or raider_name
        safe_game = re.sub(r"[\r\n]+", " ", game or "").strip()[:60]
        output: list[str] = []
        for template in raid_cfg.chat_commands:
            cmd = (
                template.replace("{user}", safe_user)
                .replace("{login}", safe_user)
                .replace("{display}", raider_name)
                .replace("{viewers}", str(viewers))
                .replace("{game}", safe_game)
                .strip()
            )
            # Harte Sicherheitsregel: ausschließlich !-Befehle, niemals /shoutout, /ban, etc.
            if cmd.startswith("!") and len(cmd) >= 2:
                output.append(cmd[:480])
        return output

    def should_react_to_sound_alert(
        self, *, now: float | None = None, rng: random.Random | None = None
    ) -> bool:
        cfg = self.config.addons
        if not cfg.sound_alerts_enabled:
            return False
        ts = time.monotonic() if now is None else now
        if (
            self._last_sound_alert_reaction is not None
            and (ts - self._last_sound_alert_reaction) < cfg.sound_alerts_cooldown_s
        ):
            return False
        roll = rng.random() if rng is not None else random.random()
        if roll > cfg.sound_alerts_react_chance:
            return False
        self._last_sound_alert_reaction = ts
        return True
