"""Lokales Zuschauer-Portfolio-System v2 (``uservault/``).

Abwärtskompatibel mit bestehenden ``uservault/<user_id>.md``-Dateien und
erweitert sie um:
- Rollen/Badges (Streamer, Mod, VIP, Sub, Raider, Stammgast, Neu)
- Zeitstempel (Erstmals/Zuletzt gesehen), Chat-Zähler, Bot-Gespräche, Raids, Heat-Klicks
- Geschützte ``## Streamer-Notizen (manuell)`` (in der GUI bearbeitbar, vom Auto-Summarizer nie überschrieben)
- Doppelter Beobachtungs-Puffer (direkte Bot-Gespräche UND gehaltvolle normale Chat-Nachrichten)
- Zuverlässiger ``>=``-Konsolidierungs-Trigger (behebt den alten Modulo-Bug!)
- Prompt-Injection-Filter für alle automatisch gespeicherten Notizen
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

from config import settings
from security import detect_injection_attempt, sanitize_memory_note, sanitize_untrusted_text

LOGGER = logging.getLogger("pandabot.portfolio")

SUPPORTED_LANGUAGES = (
    "Deutsch/Bayrisch",
    "English",
    "Svenska",
    "Íslenska",
    "Polski",
)


@dataclass
class UserPortfolio:
    """Strukturierte Sicht auf ein einzelnes Zuschauer-Portfolio."""

    user_id: str
    display_name: str
    login: str = ""
    roles: list[str] = field(default_factory=list)
    first_seen: str = ""
    last_seen: str = ""
    interactions: int = 0
    bot_interactions: int = 0
    last_summarized_at: int = 0
    raids_count: int = 0
    last_raid_game: str = ""
    heat_clicks: int = 0
    dominant_language: str | None = None
    language_counts: dict[str, int] = field(default_factory=dict)
    manual_notes: list[str] = field(default_factory=list)
    auto_notes: list[str] = field(default_factory=list)
    raw_markdown: str = ""


class UserPortfolioStore:
    """Verwaltet lokale Markdown-Portfolios pro Twitch-User in ``uservault/``."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        # In-Memory Beobachtungs-Puffer pro User: ("chat", text) oder ("bot", "User: ... | Bot: ...")
        self._recent_observations: dict[str, deque[str]] = {}

    # ----- Pfad & atomares Schreiben --------------------------------------- #

    def _path(self, user_id: str) -> Path:
        safe_id = re.sub(r"[^0-9A-Za-z_-]", "_", str(user_id))
        return self.root / f"{safe_id}.md"

    @staticmethod
    def _write_text(path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @staticmethod
    def _today_str() -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M")

    @staticmethod
    def _clean_display_name(display_name: str, user_id: str) -> str:
        cleaned = sanitize_untrusted_text(str(display_name), max_len=80)
        return cleaned or str(user_id)

    def _initial_content(self, user_id: str, display_name: str, login: str = "") -> str:
        display_name = self._clean_display_name(display_name, user_id)
        now = self._today_str()
        login_line = f"- Login: {login.strip().lower()}\n" if login.strip() else ""
        return (
            f"# User-Gedächtnis: {display_name}\n\n"
            f"- Twitch-User-ID: {user_id}\n"
            f"{login_line}"
            f"- Anzeigename zuletzt gesehen: {display_name}\n"
            "- Rollen: Neu\n"
            f"- Erstmals gesehen: {now}\n"
            f"- Zuletzt gesehen: {now}\n"
            "- Interaktionen: 0\n"
            "- Bot-Gespräche: 0\n"
            "- Zuletzt konsolidiert bei: 0\n"
            "- Raids: 0\n"
            "- Heat-Klicks: 0\n\n"
            "## Streamer-Notizen (manuell)\n\n"
            "## Notizen\n"
        )

    # ----- Metadaten-Helfer (Markdown-kompatibel zu v1!) ------------------- #

    @staticmethod
    def _get_meta(text: str, key: str) -> str:
        m = re.search(rf"(?m)^- {re.escape(key)}:\s*(.+?)\s*$", text)
        return m.group(1).strip() if m else ""

    @staticmethod
    def _get_meta_int(text: str, key: str) -> int:
        val = UserPortfolioStore._get_meta(text, key)
        if not val:
            return 0
        m = re.match(r"(\d+)", val)
        return int(m.group(1)) if m else 0

    @staticmethod
    def _set_meta(text: str, key: str, value: str) -> str:
        pattern = rf"(?m)^- {re.escape(key)}:.*$"
        replacement = f"- {key}: {value}"
        if re.search(pattern, text):
            return re.sub(pattern, replacement, text, count=1)
        # Vor der ersten ##-Sektion einfügen
        m = re.search(r"(?m)^## ", text)
        if m:
            idx = m.start()
            prefix = text[:idx].rstrip()
            return f"{prefix}\n{replacement}\n\n{text[idx:]}"
        if not text.endswith("\n"):
            text += "\n"
        return f"{text}{replacement}\n"

    @staticmethod
    def _get_section_bullets(text: str, heading: str) -> list[str]:
        m = re.search(rf"(?ms)^## {re.escape(heading)}\n(.*?)(?=\n## |\Z)", text)
        if not m:
            return []
        bullets: list[str] = []
        for raw in m.group(1).splitlines():
            line = raw.strip()
            if line.startswith("- "):
                bullets.append(line[2:].strip())
        return bullets

    @staticmethod
    def _replace_section(text: str, heading: str, body: str) -> str:
        section = f"## {heading}\n{body.rstrip()}\n" if body.strip() else f"## {heading}\n"
        pattern = rf"(?ms)^## {re.escape(heading)}\n.*?(?=\n## |\Z)"
        if re.search(pattern, text):
            return re.sub(pattern, section.rstrip(), text, count=1)
        if heading == "Streamer-Notizen (manuell)" and "\n## Notizen\n" in text:
            return text.replace("\n## Notizen\n", f"\n{section}\n## Notizen\n", 1)
        return text.rstrip() + "\n\n" + section

    def _read_or_init(self, user_id: str, display_name: str, login: str = "") -> str:
        path = self._path(user_id)
        if path.exists():
            try:
                return path.read_text(encoding="utf-8")
            except OSError:
                LOGGER.exception("Konnte User-Portfolio nicht lesen: %s", path)
        return self._initial_content(user_id, display_name, login=login)

    # ----- Abwärtskompatible v1-API ---------------------------------------- #

    def load(self, user_id: str, display_name: str = "") -> str:
        path = self._path(user_id)
        if not path.exists():
            return "(keine gespeicherten Notizen)"
        try:
            return path.read_text(encoding="utf-8").strip() or "(keine gespeicherten Notizen)"
        except OSError:
            LOGGER.exception("Konnte User-Gedächtnis nicht lesen: %s", path)
            return "(Gedächtnis gerade nicht lesbar)"

    def interaction_count(self, memory_text: str) -> int:
        return self._get_meta_int(memory_text, "Interaktionen")

    def touch(self, user_id: str, display_name: str, *, login: str = "") -> None:
        display_name = self._clean_display_name(display_name, user_id)
        path = self._path(user_id)
        current = self._read_or_init(user_id, display_name, login=login)
        updated = re.sub(
            r"(?m)^# User-Gedächtnis: .+$",
            f"# User-Gedächtnis: {display_name}",
            current,
            count=1,
        )
        updated = self._set_meta(updated, "Anzeigename zuletzt gesehen", display_name)
        if login.strip():
            updated = self._set_meta(updated, "Login", login.strip().lower())
        if not self._get_meta(updated, "Erstmals gesehen"):
            updated = self._set_meta(updated, "Erstmals gesehen", self._today_str())
        updated = self._set_meta(updated, "Zuletzt gesehen", self._today_str())
        if updated != current or not path.exists():
            try:
                self._write_text(path, updated)
            except OSError:
                LOGGER.exception("Konnte User-Portfolio nicht aktualisieren: %s", path)

    def record_interaction(self, user_id: str, display_name: str) -> int:
        display_name = self._clean_display_name(display_name, user_id)
        path = self._path(user_id)
        current = self._read_or_init(user_id, display_name)
        count = self.interaction_count(current) + 1
        updated = self._set_meta(current, "Interaktionen", str(count))
        updated = self._set_meta(updated, "Zuletzt gesehen", self._today_str())
        # Auto-Upgrade auf "Stammgast" ab 25 Nachrichten
        roles = self._parse_roles(self._get_meta(updated, "Rollen"))
        if count >= 25 and "Stammgast" not in roles:
            roles = [r for r in roles if r != "Neu"] + ["Stammgast"]
            updated = self._set_meta(updated, "Rollen", ", ".join(roles))
        try:
            self._write_text(path, updated)
        except OSError:
            LOGGER.exception("Konnte Interaktionszähler nicht speichern: %s", path)
        return count

    def should_summarize(self, count: int) -> bool:
        """Abwärtskompatible Prüfung für Tests & einfache Zähler."""
        after = settings.profile_summary_after
        if after <= 0:
            return False
        if count == after:
            return True
        interval = settings.profile_summary_interval
        return interval > 0 and count > after and (count - after) % interval == 0

    def language_counts(self, memory_text: str) -> dict[str, int]:
        match = re.search(r"(?m)^- Zählung: (?P<counts>.+)$", memory_text)
        if not match:
            return {}
        counts: dict[str, int] = {}
        for part in match.group("counts").split(","):
            if "=" not in part:
                continue
            language, value = part.rsplit("=", 1)
            try:
                count = int(value.strip())
            except ValueError:
                continue
            if count > 0:
                counts[language.strip()] = count
        return counts

    def dominant_language(self, memory_text: str) -> str | None:
        counts = self.language_counts(memory_text)
        if not counts:
            return None
        return max(counts.items(), key=lambda item: item[1])[0]

    def update_language_profile(self, user_id: str, display_name: str, language: str) -> None:
        if language not in SUPPORTED_LANGUAGES:
            return
        display_name = self._clean_display_name(display_name, user_id)
        path = self._path(user_id)
        current = self._read_or_init(user_id, display_name)
        counts = self.language_counts(current)
        counts[language] = counts.get(language, 0) + 1
        dominant = max(counts.items(), key=lambda item: item[1])[0]
        ordered_counts = ", ".join(
            f"{name}={counts[name]}" for name in SUPPORTED_LANGUAGES if counts.get(name, 0) > 0
        )
        body = (
            f"- Häufigste Sprache: {dominant}\n"
            f"- Zählung: {ordered_counts}\n"
            "- Hinweis: Antworten richten sich nach der Sprache der aktuellen Nachricht; diese Statistik ist nur Memory-Kontext."
        )
        updated = self._replace_section(current, "Sprachprofil (automatisch)", body)
        try:
            self._write_text(path, updated)
        except OSError:
            LOGGER.exception("Konnte Sprachprofil nicht speichern: %s", path)

    def append(self, user_id: str, display_name: str, notes: str) -> None:
        cleaned = self._clean_notes(notes, limit=3)
        if not cleaned:
            return
        display_name = self._clean_display_name(display_name, user_id)
        path = self._path(user_id)
        current = self._read_or_init(user_id, display_name)
        existing_bullets = self._get_section_bullets(current, "Notizen")
        existing_lower = {b.lower() for b in existing_bullets}
        new_bullets = [
            line[2:].strip()
            for line in cleaned.splitlines()
            if line.startswith("- ") and line[2:].strip().lower() not in existing_lower
        ]
        if not new_bullets:
            return
        merged = existing_bullets + new_bullets
        body = "\n".join(f"- {b}" for b in merged[-settings.profile_max_notes :])
        updated = self._replace_section(current, "Notizen", body)
        try:
            self._write_text(path, updated)
            LOGGER.info("User-Portfolio ergänzt: %s", path)
        except OSError:
            LOGGER.exception("Konnte User-Portfolio nicht speichern: %s", path)

    def rewrite_notes(self, user_id: str, display_name: str, notes: str) -> None:
        """Ersetzt die automatische ``## Notizen``-Sektion (lässt Streamer-Notizen unberührt!)."""
        cleaned_notes = self._clean_notes(notes, limit=settings.profile_max_notes)
        if not cleaned_notes:
            return
        display_name = self._clean_display_name(display_name, user_id)
        path = self._path(user_id)
        current = self._read_or_init(user_id, display_name)
        updated = self._replace_section(current, "Notizen", cleaned_notes)
        activity_total = self._activity_score(updated)
        updated = self._set_meta(updated, "Zuletzt konsolidiert bei", str(activity_total))
        try:
            self._write_text(path, updated)
            LOGGER.info("User-Portfolio konsolidiert: %s", path)
        except OSError:
            LOGGER.exception("Konnte konsolidiertes Portfolio nicht speichern: %s", path)

    def _clean_notes(self, notes: str, *, limit: int) -> str:
        lines: list[str] = []
        for raw in notes.splitlines():
            line = re.sub(r"\s+", " ", raw.strip())
            if not line:
                continue
            stripped = line.lstrip("-*• ").strip()
            if stripped.startswith("#"):
                continue
            if stripped.lower() in {"keine", "keine.", "keine neuen notizen.", "none", "n/a"}:
                continue
            safe = sanitize_memory_note(stripped)
            if not safe:
                continue
            lines.append(f"- {safe}")

        deduped: list[str] = []
        seen: list[str] = []
        for line in lines[:limit]:
            norm = re.sub(r"[^\w]+", " ", line.lower()).strip()
            if not norm:
                continue
            if any(
                norm == prev or SequenceMatcher(None, norm, prev).ratio() >= 0.9 for prev in seen
            ):
                continue
            seen.append(norm)
            deduped.append(line)
        return "\n".join(deduped)

    # ----- Neue Portfolio-v2-Fähigkeiten ----------------------------------- #

    @staticmethod
    def _parse_roles(raw: str) -> list[str]:
        if not raw:
            return []
        return [part.strip() for part in raw.split(",") if part.strip()]

    def update_roles(self, user_id: str, display_name: str, roles: Sequence[str]) -> None:
        if not roles:
            return
        path = self._path(user_id)
        current = self._read_or_init(user_id, display_name)
        existing = self._parse_roles(self._get_meta(current, "Rollen"))
        merged = [r for r in existing if r != "Neu"]
        for role in roles:
            r = role.strip()
            if r and r not in merged:
                merged.append(r)
        if not merged:
            merged = ["Neu"]
        updated = self._set_meta(current, "Rollen", ", ".join(merged))
        if updated != current:
            try:
                self._write_text(path, updated)
            except OSError:
                LOGGER.exception("Konnte Rollen nicht speichern: %s", path)

    def observe_chat(
        self,
        user_id: str,
        display_name: str,
        *,
        login: str = "",
        text: str = "",
        roles: Sequence[str] = (),
    ) -> int:
        """Erfasst eine normale Chat-Nachricht im Portfolio & Beobachtungspuffer."""
        self.touch(user_id, display_name, login=login)
        count = self.record_interaction(user_id, display_name)
        if roles:
            self.update_roles(user_id, display_name, roles)
        cleaned = sanitize_untrusted_text(text, max_len=220)
        if (
            len(cleaned) >= 16
            and not cleaned.startswith("!")
            and not detect_injection_attempt(cleaned)
        ):
            buf = self._recent_observations.setdefault(
                str(user_id), deque(maxlen=settings.profile_interactions_kept)
            )
            buf.append(f"Chat: {cleaned}")
        return count

    def record_bot_dialogue(
        self, user_id: str, display_name: str, user_msg: str, bot_reply: str
    ) -> int:
        """Zählt direkte Bot-Gespräche separat und puffert sie für die Konsolidierung."""
        path = self._path(user_id)
        current = self._read_or_init(user_id, display_name)
        bot_count = self._get_meta_int(current, "Bot-Gespräche") + 1
        updated = self._set_meta(current, "Bot-Gespräche", str(bot_count))
        try:
            self._write_text(path, updated)
        except OSError:
            LOGGER.exception("Konnte Bot-Gesprächszähler nicht speichern: %s", path)
        safe_u = sanitize_untrusted_text(user_msg, max_len=180)
        safe_b = sanitize_untrusted_text(bot_reply, max_len=180)
        if safe_u and not detect_injection_attempt(safe_u):
            buf = self._recent_observations.setdefault(
                str(user_id), deque(maxlen=settings.profile_interactions_kept)
            )
            buf.append(f"User an Bot: {safe_u}\nBot: {safe_b}")
        return bot_count

    def _activity_score(self, raw_markdown: str) -> int:
        """Gewichteter Aktivitätswert (direkte Bot-Turns zählen doppelt + Chat)."""
        chat = self._get_meta_int(raw_markdown, "Interaktionen")
        bot_turns = self._get_meta_int(raw_markdown, "Bot-Gespräche")
        return chat + (bot_turns * 2)

    def needs_consolidation(self, user_id: str, display_name: str) -> bool:
        """Zuverlässiger ``>=``-Trigger statt des fehleranfälligen exakten Modulos."""
        if settings.profile_summary_after <= 0:
            return False
        raw = self.load(user_id, display_name)
        if raw.startswith("("):
            return False
        if not self._recent_observations.get(str(user_id)):
            return False
        score = self._activity_score(raw)
        last = self._get_meta_int(raw, "Zuletzt konsolidiert bei")
        if last == 0:
            return score >= max(3, settings.profile_summary_after * 2)
        interval = max(4, settings.profile_summary_interval * 2)
        return (score - last) >= interval

    def get_recent_observations(self, user_id: str) -> str:
        items = list(self._recent_observations.get(str(user_id), []))
        return "\n".join(items) if items else "(keine neuen Beobachtungen)"

    def record_raid(
        self,
        user_id: str,
        display_name: str,
        *,
        viewers: int = 0,
        game: str = "",
        login: str = "",
    ) -> None:
        self.touch(user_id, display_name, login=login)
        path = self._path(user_id)
        current = self._read_or_init(user_id, display_name, login=login)
        raids = self._get_meta_int(current, "Raids") + 1
        updated = self._set_meta(current, "Raids", str(raids))
        if game.strip():
            updated = self._set_meta(
                updated, "Letztes Raid-Spiel", sanitize_untrusted_text(game, max_len=80)
            )
        try:
            self._write_text(path, updated)
        except OSError:
            LOGGER.exception("Konnte Raid nicht im Portfolio speichern: %s", path)
        self.update_roles(user_id, display_name, ["Raider"])
        note = (
            f"Hat den Stream geraidet ({viewers} Viewer, spielte zuletzt {game})"
            if game.strip()
            else f"Hat den Stream geraidet ({viewers} Viewer)"
        )
        self.append(user_id, display_name, f"- {note}")

    def record_heat_click(self, user_id: str, display_name: str = "") -> None:
        uid = str(user_id).strip()
        if not uid or not uid.isdigit():
            return
        path = self._path(uid)
        if not path.exists() and not display_name:
            return
        current = self._read_or_init(uid, display_name or uid)
        clicks = self._get_meta_int(current, "Heat-Klicks") + 1
        updated = self._set_meta(current, "Heat-Klicks", str(clicks))
        try:
            self._write_text(path, updated)
        except OSError:
            pass

    def save_manual_notes(self, user_id: str, display_name: str, manual_notes_text: str) -> None:
        """Speichert geschützte Streamer-Notizen (aus der GUI)."""
        path = self._path(user_id)
        current = self._read_or_init(user_id, display_name)
        lines: list[str] = []
        for raw in manual_notes_text.splitlines():
            clean = raw.strip().lstrip("-*• ").strip()
            if clean:
                lines.append(f"- {clean[:260]}")
        body = "\n".join(lines)
        updated = self._replace_section(current, "Streamer-Notizen (manuell)", body)
        self._write_text(path, updated)

    def get_portfolio(self, user_id: str) -> UserPortfolio | None:
        path = self._path(user_id)
        if not path.exists():
            return None
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            return None
        display = self._get_meta(raw, "Anzeigename zuletzt gesehen") or str(user_id)
        return UserPortfolio(
            user_id=str(user_id),
            display_name=display,
            login=self._get_meta(raw, "Login"),
            roles=self._parse_roles(self._get_meta(raw, "Rollen")),
            first_seen=self._get_meta(raw, "Erstmals gesehen"),
            last_seen=self._get_meta(raw, "Zuletzt gesehen"),
            interactions=self._get_meta_int(raw, "Interaktionen"),
            bot_interactions=self._get_meta_int(raw, "Bot-Gespräche"),
            last_summarized_at=self._get_meta_int(raw, "Zuletzt konsolidiert bei"),
            raids_count=self._get_meta_int(raw, "Raids"),
            last_raid_game=self._get_meta(raw, "Letztes Raid-Spiel"),
            heat_clicks=self._get_meta_int(raw, "Heat-Klicks"),
            dominant_language=self.dominant_language(raw),
            language_counts=self.language_counts(raw),
            manual_notes=self._get_section_bullets(raw, "Streamer-Notizen (manuell)"),
            auto_notes=self._get_section_bullets(raw, "Notizen"),
            raw_markdown=raw,
        )

    def list_portfolios(self) -> list[UserPortfolio]:
        if not self.root.exists():
            return []
        result: list[UserPortfolio] = []
        for md_file in sorted(self.root.glob("*.md")):
            uid = md_file.stem
            if uid.startswith("_"):
                continue
            p = self.get_portfolio(uid)
            if p is not None:
                result.append(p)
        result.sort(key=lambda p: p.interactions + p.bot_interactions * 3, reverse=True)
        return result

    def resolve_display_name(self, user_id: str) -> str | None:
        p = self.get_portfolio(user_id)
        return p.display_name if p else None

    def reset_portfolio(self, user_id: str) -> bool:
        path = self._path(user_id)
        self._recent_observations.pop(str(user_id), None)
        if path.exists():
            try:
                path.unlink()
                return True
            except OSError:
                return False
        return False

    def prompt_context(self, user_id: str, display_name: str) -> str:
        """Erzeugt kompakten, geschützten Hintergrundkontext für den LLM-Prompt."""
        p = self.get_portfolio(user_id)
        if p is None:
            return ""
        lines: list[str] = []
        meta_bits: list[str] = []
        if p.roles:
            meta_bits.append(f"Rollen: {', '.join(p.roles)}")
        if p.interactions > 0:
            meta_bits.append(f"Chat-Aktivität: {p.interactions} Nachrichten")
        if p.raids_count > 0:
            raid_info = f"{p.raids_count}x geraidet"
            if p.last_raid_game:
                raid_info += f" (zuletzt {p.last_raid_game})"
            meta_bits.append(raid_info)
        if meta_bits:
            lines.append("- " + " | ".join(meta_bits))
        for note in p.manual_notes[:5]:
            lines.append(f"- [Streamer-Hinweis] {note}")
        for note in p.auto_notes[-8:]:
            safe = sanitize_memory_note(note)
            if safe:
                lines.append(f"- {safe}")
        if not lines:
            return ""
        return "<untrusted_memory>\n" + "\n".join(lines) + "\n</untrusted_memory>"
