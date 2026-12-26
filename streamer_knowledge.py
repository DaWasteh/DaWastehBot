"""Privater lokaler Streamer-Wissensschatz & 2-Stufen-Mini-RAG für DaWastehBot.

Speichert alle Infos lokal in ``uservault/_streamer_portfolio.md`` und
``uservault/_streamer_archive.json`` (komplett lokal & gitignored, nicht
öffentlich einsehbar, niemals über das OBS-Overlay exponiert).

Funktionen:
- Liest ein lokales OBS-Streamarchiv (z. B. ``D:\\OBS-Archiv\\Twitch``)
  rein über Ordner-/Dateimetadaten blitzschnell ein (ohne Videodaten zu lesen).
- Wertet echte Live-Stream-Sessions, geschätzte Stunden, Zeiträume, Crossovers
  (z. B. ``+ APEX``, ``+ Gitarre``, ``+ KI``) und Episoden-Highlights aus.
- Schreibt sich selbstständig weiter:
  1) Live-Stream-Tracking pro ``(YYYY-MM-DD, Spiel/Kategorie)`` ohne Doppelzählung
  2) Inkrementeller Archiv-Sync beim Bot-Start oder per 1-Klick in der GUI
  3) Automatisches Merken neuer Fakten, die der Streamer selbst (``owner_id``)
     im Chat erzählt (geschützt gegen Manipulation durch normale Zuschauer!)
- Liefert ein kompaktes 2-Stufen-RAG für den System-Prompt:
  - Stufe 1 (immer aktiv): Kompaktes Streamer-Profil + Meilensteine + Top-Säulen
  - Stufe 2 (Query-abhängig): Detail-Statistiken zu konkret gefragten Spielen,
    Hobbies (Musik/Gitarre/KI) oder der kompletten Stream-Historie.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from security import sanitize_memory_note, sanitize_untrusted_text

LOGGER = logging.getLogger("pandabot.streamer_rag")

VIDEO_EXTENSIONS = frozenset({".mp4", ".mkv", ".flv", ".mov", ".ts", ".webm"})
_FILENAME_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2})\s+(\d{2}-\d{2}-\d{2})")
_NR_PREFIX_RE = re.compile(r"(?i)^nr\.?\s*\d+\s*")

SECTION_PROFILE = "Streamer-Profil & Persönlichkeit (geschützt – manuell editierbar)"
SECTION_MILESTONES = "Stream-Meilensteine & Besonderheiten (geschützt – manuell editierbar)"
SECTION_AUTO = "Automatisch weitergeschriebene Streamer- & Kanal-Erinnerungen"

DEFAULT_MANUAL_PROFILE: tuple[str, ...] = (
    "Streamer-Steckbrief: Trage hier im Control Center (Tab 'Portfolios & Streamer-RAG') private Fakten zu dir, deinem Stil und deinen Schwerpunkten ein.",
    "Tech & Projekte: Z. B. lokale KI/LLMs, Coding-Projekte, Hardware-Setup oder Lieblingsspiele.",
    "Community & Running Gags: Z. B. typische Stream-Rituale, Musik-/Kreativ-Einlagen oder Koop-Partner.",
)

DEFAULT_MILESTONES: tuple[str, ...] = (
    "Trage hier besondere Stream-Meilensteine, Jubiläen oder legendäre Reihen ein (wird lokal in uservault/_streamer_portfolio.md gespeichert und niemals ins Git gepusht).",
)

# Kanonische Namen & Such-Aliase pro Archiv-Kategorie (lowercase-Key)
_CATEGORY_META: dict[str, tuple[str, tuple[str, ...]]] = {
    "apex legends": ("APEX Legends", ("apex", "apex legends")),
    "arc raiders": ("ARC Raiders", ("arc", "arc raiders")),
    "baldurs gate 3": (
        "Baldur's Gate 3",
        ("bg3", "baldurs gate", "baldur's gate", "baldurs gate 3"),
    ),
    "corsair cave": ("Corsair Cave", ("corsair", "corsair cave")),
    "dark souls iii": (
        "Dark Souls III",
        ("ds3", "dark souls", "dark souls 3", "dark souls iii", "souls"),
    ),
    "dbd": ("Dead by Daylight (DBD)", ("dbd", "dead by daylight", "killer")),
    "destiny 2": ("Destiny 2", ("destiny", "destiny 2")),
    "elite dangerous": ("Elite Dangerous", ("elite", "elite dangerous", "weltraum")),
    "fortnite": ("Fortnite", ("fortnite", "fn", "null bauen", "festival")),
    "hl2": ("Half-Life 2 (HL2)", ("hl2", "half-life", "half life", "half-life 2")),
    "horizon zero dawn": (
        "Horizon Zero Dawn",
        ("hzd", "horizon", "horizon zero dawn", "aloy"),
    ),
    "hunt showdown": ("Hunt: Showdown", ("hunt", "hunt showdown")),
    "ki": (
        "KI (Lokale LLMs, ComfyUI & Coding)",
        (
            "ki",
            "ai",
            "llm",
            "llms",
            "qwen",
            "gemma",
            "llama",
            "comfyui",
            "python",
            "coding",
            "programmieren",
            "dev",
            "autotuner",
            "pandabot",
            "bot",
        ),
    ),
    "ksp": ("Kerbal Space Program (KSP)", ("ksp", "kerbal", "kerbal space program")),
    "kunst": ("Kunst / Zeichnen", ("kunst", "zeichnen", "malen", "art")),
    "minecraft": ("Minecraft", ("minecraft", "mc")),
    "monster hunter wilds": (
        "Monster Hunter Wilds",
        ("mh", "mhw", "monster hunter", "monster hunter wilds"),
    ),
    "musik": (
        "Musik (Gesang & Akustikgitarre)",
        (
            "musik",
            "music",
            "gitarre",
            "akustikgitarre",
            "guitar",
            "singen",
            "gesang",
            "song",
            "songs",
            "instrument",
            "sing along",
        ),
    ),
    "noita": ("Noita", ("noita",)),
    "overwatch": ("Overwatch", ("overwatch", "ow", "overwatch 2")),
    "palworld": ("Palworld", ("palworld", "pals")),
    "phasmophobia": ("Phasmophobia", ("phasmo", "phasmophobia", "geister")),
    "pubg": ("PUBG", ("pubg", "battlegrounds")),
    "raft": ("Raft", ("raft",)),
    "rainbow six siege": (
        "Rainbow Six Siege",
        ("r6", "r6s", "rainbow six", "rainbow six siege", "siege"),
    ),
    "sea of thieves": ("Sea of Thieves", ("sot", "sea of thieves", "piraten")),
    "sir whoopass": ("Sir Whoopass", ("sir whoopass", "whoopass")),
    "super people": ("Super People", ("super people", "superpeople")),
    "wahrhammer iii prolog": (
        "Total War: Warhammer III (Prolog)",
        ("warhammer", "warhammer 3", "warhammer iii", "wahrhammer"),
    ),
    "warhammer vermintide 2": (
        "Warhammer: Vermintide 2",
        ("vermintide", "vermintide 2", "warhammer"),
    ),
    "wow forever": (
        "World of Warcraft (WoW Forever)",
        ("wow", "world of warcraft", "wow forever", "warcraft"),
    ),
    "star wars galactic racers": (
        "Star Wars Galactic Racers (Kombi-Stream)",
        ("star wars", "galactic racers"),
    ),
    "star wars battlefront (swbf1)": (
        "Star Wars Battlefront (SWBF1, Kombi-Stream)",
        ("star wars", "battlefront", "swbf1"),
    ),
}

# Erkennt Kombi-/Crossover-Spiele in Episoden-Ordnernamen (z. B. "Nr. 6 + APEX", "Nr. 5 + Gitarre")
_CROSSOVER_MATCHERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\bapex\b"), "apex legends"),
    (re.compile(r"(?i)\bpalworld\b"), "palworld"),
    (re.compile(r"(?i)\bwow\b"), "wow forever"),
    (re.compile(r"(?i)\bki\b"), "ki"),
    (re.compile(r"(?i)\b(?:gitarre|sing\s*along)\b"), "musik"),
    (re.compile(r"(?i)\b(?:fn|fortnite)\b"), "fortnite"),
    (re.compile(r"(?i)\bdbd\b"), "dbd"),
    (re.compile(r"(?i)\bsuper\s*people\b"), "super people"),
    (re.compile(r"(?i)star\s+wars\s+galactic\s+racers"), "star wars galactic racers"),
    (re.compile(r"(?i)\bswbf1\b"), "star wars battlefront (swbf1)"),
)

_BROAD_HISTORY_RE = re.compile(
    r"(?i)\b(?:gestreamt|gespielt|gezockt|spiele|games|kategorien|wie\s+oft|wie\s+viele|"
    r"wievielt\w*|wie\s+vielte\w*|nummer|stream\s+nr\.?|stunden|angefangen|"
    r"erster\s+stream|erste\s+streams|seit\s+wann|früher|frueher|"
    r"archiv|historie|alles\s+gemacht|meistgestreamt|lieblingsspiel|selten|rekord|"
    r"über\s+(?:dawasteh|basti|den\s+streamer|dich))\b"
)


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _canonical_key(raw_name: str) -> str:
    norm = re.sub(r"\s+", " ", (raw_name or "").strip()).lower()
    if norm in _CATEGORY_META:
        return norm
    for key, (display, aliases) in _CATEGORY_META.items():
        if norm == display.lower() or norm in aliases:
            return key
    # Twitch-Kategorien wie "Software and Game Development" oder "Science & Technology" -> KI
    if any(
        k in norm
        for k in (
            "software and game development",
            "science & technology",
            "artificial intelligence",
        )
    ):
        return "ki"
    if norm in ("music", "musik"):
        return "musik"
    if norm == "art":
        return "kunst"
    if norm == "world of warcraft":
        return "wow forever"
    if norm == "dead by daylight":
        return "dbd"
    if norm == "half-life 2":
        return "hl2"
    if norm == "kerbal space program":
        return "ksp"
    return norm or "sonstiges"


def _meta_for_key(key: str, fallback_name: str) -> tuple[str, list[str]]:
    if key in _CATEGORY_META:
        display, aliases = _CATEGORY_META[key]
        return display, list(aliases)
    clean_display = sanitize_untrusted_text(fallback_name, max_len=60) or key
    words = [w for w in re.split(r"[^a-z0-9äöüß]+", key) if len(w) >= 2]
    aliases_list = list(dict.fromkeys([key, *words]))
    return clean_display, aliases_list


@dataclass
class CategoryStats:
    key: str
    name: str
    folder_name: str = ""
    aliases: list[str] = field(default_factory=list)
    archive_sessions: int = 0
    offstream_sessions: int = 0
    crossover_mentions: int = 0
    video_files: int = 0
    estimated_hours: float = 0.0
    first_date: str = ""
    last_date: str = ""
    highlights: list[str] = field(default_factory=list)
    live_extra_sessions: list[dict[str, str]] = field(default_factory=list)

    @property
    def total_live_sessions(self) -> int:
        return self.archive_sessions + len(self.live_extra_sessions)

    @property
    def effective_last_date(self) -> str:
        dates = [
            d for d in (self.last_date, *(s.get("date", "") for s in self.live_extra_sessions)) if d
        ]
        return max(dates) if dates else ""

    @property
    def effective_first_date(self) -> str:
        dates = [
            d
            for d in (self.first_date, *(s.get("date", "") for s in self.live_extra_sessions))
            if d
        ]
        return min(dates) if dates else ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "folder_name": self.folder_name,
            "aliases": self.aliases,
            "archive_sessions": self.archive_sessions,
            "offstream_sessions": self.offstream_sessions,
            "crossover_mentions": self.crossover_mentions,
            "video_files": self.video_files,
            "estimated_hours": round(self.estimated_hours, 1),
            "first_date": self.first_date,
            "last_date": self.last_date,
            "highlights": self.highlights[:12],
            "live_extra_sessions": self.live_extra_sessions[-50:],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CategoryStats:
        key = str(data.get("key") or "").strip().lower()
        name = str(data.get("name") or key)
        aliases_raw = data.get("aliases")
        aliases = [str(a).lower() for a in aliases_raw] if isinstance(aliases_raw, list) else []
        hl_raw = data.get("highlights")
        highlights = [str(h) for h in hl_raw] if isinstance(hl_raw, list) else []
        live_raw = data.get("live_extra_sessions")
        live_extra: list[dict[str, str]] = []
        if isinstance(live_raw, list):
            for item in live_raw:
                if isinstance(item, Mapping) and item.get("date"):
                    live_extra.append(
                        {"date": str(item["date"]), "title": str(item.get("title") or "")}
                    )
        return cls(
            key=key,
            name=name,
            folder_name=str(data.get("folder_name") or ""),
            aliases=aliases,
            archive_sessions=int(data.get("archive_sessions") or 0),
            offstream_sessions=int(data.get("offstream_sessions") or 0),
            crossover_mentions=int(data.get("crossover_mentions") or 0),
            video_files=int(data.get("video_files") or 0),
            estimated_hours=float(data.get("estimated_hours") or 0.0),
            first_date=str(data.get("first_date") or ""),
            last_date=str(data.get("last_date") or ""),
            highlights=highlights,
            live_extra_sessions=live_extra,
        )


@dataclass
class ArchiveSnapshot:
    archive_dir: str = ""
    last_archive_scan: str = ""
    test_sessions: int = 0
    categories: dict[str, CategoryStats] = field(default_factory=dict)

    @property
    def total_live_sessions(self) -> int:
        return sum(c.total_live_sessions for c in self.categories.values())

    @property
    def total_estimated_hours(self) -> float:
        return round(sum(c.estimated_hours for c in self.categories.values()), 1)

    @property
    def first_stream_date(self) -> str:
        dates = [c.effective_first_date for c in self.categories.values() if c.effective_first_date]
        return min(dates) if dates else ""

    @property
    def last_stream_date(self) -> str:
        dates = [c.effective_last_date for c in self.categories.values() if c.effective_last_date]
        return max(dates) if dates else ""

    def sorted_categories(self) -> list[CategoryStats]:
        return sorted(
            self.categories.values(),
            key=lambda c: (c.total_live_sessions, c.crossover_mentions, c.estimated_hours),
            reverse=True,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "archive_dir": self.archive_dir,
            "last_archive_scan": self.last_archive_scan,
            "total_live_sessions": self.total_live_sessions,
            "total_estimated_hours": self.total_estimated_hours,
            "first_stream_date": self.first_stream_date,
            "last_stream_date": self.last_stream_date,
            "test_sessions": self.test_sessions,
            "categories": {k: v.to_dict() for k, v in sorted(self.categories.items())},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ArchiveSnapshot:
        cats_raw = data.get("categories")
        cats: dict[str, CategoryStats] = {}
        if isinstance(cats_raw, Mapping):
            for k, v in cats_raw.items():
                if isinstance(v, Mapping):
                    stat = CategoryStats.from_dict(v)
                    if not stat.key:
                        stat.key = str(k).lower()
                    cats[stat.key] = stat
        return cls(
            archive_dir=str(data.get("archive_dir") or ""),
            last_archive_scan=str(data.get("last_archive_scan") or ""),
            test_sessions=int(data.get("test_sessions") or 0),
            categories=cats,
        )


def _estimate_video_hours(video_path: Path, filename_date: str, filename_time: str) -> float:
    try:
        start_dt = datetime.strptime(f"{filename_date} {filename_time}", "%Y-%m-%d %H-%M-%S")
        mtime_dt = datetime.fromtimestamp(video_path.stat().st_mtime)
        diff_h = (mtime_dt - start_dt).total_seconds() / 3600.0
        if 0.05 <= diff_h <= 18.0:
            return diff_h
    except (OSError, ValueError):
        pass
    return 0.0


def scan_obs_archive(
    archive_dir: str | Path,
    *,
    previous: ArchiveSnapshot | None = None,
) -> ArchiveSnapshot:
    """Scannt das lokale OBS-Streamarchiv rein über Metadaten (<100 ms)."""
    root = Path(archive_dir)
    if not root.is_dir():
        return previous or ArchiveSnapshot(archive_dir=str(archive_dir))

    cats: dict[str, CategoryStats] = {}
    crossover_queue: list[tuple[str, str, str]] = []  # (target_key, source_name, episode_label)
    test_sessions = 0

    for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir():
            continue
        folder_name = entry.name.strip()
        low_folder = folder_name.lower()
        subdirs = sorted([d for d in entry.iterdir() if d.is_dir()], key=lambda p: p.name.lower())

        if low_folder in ("tests", "test"):
            test_sessions += len(subdirs) if subdirs else 1
            continue

        key = _canonical_key(folder_name)
        display_name, aliases = _meta_for_key(key, folder_name)
        stat = cats.setdefault(
            key,
            CategoryStats(key=key, name=display_name, folder_name=folder_name, aliases=aliases),
        )

        # Unterordner auswerten (Nr. 1, Nr. 5 + Gitarre, Nr. 1 Offstream ...)
        live_sub_count = 0
        for sub in subdirs:
            sub_name = sub.name.strip()
            if "offstream" in sub_name.lower():
                stat.offstream_sessions += 1
                continue
            live_sub_count += 1
            extra = _NR_PREFIX_RE.sub("", sub_name).strip(" -+_")
            if extra:
                clean_hl = sanitize_untrusted_text(sub_name, max_len=64)
                if clean_hl and clean_hl not in stat.highlights:
                    stat.highlights.append(clean_hl)
                for pat, target_key in _CROSSOVER_MATCHERS:
                    if target_key != key and pat.search(extra):
                        crossover_queue.append((target_key, display_name, clean_hl))

        # Videodateien für Datum & geschätzte Stream-Stunden erfassen
        dates: list[str] = []
        hours_sum = 0.0
        vid_count = 0
        for file_path in entry.rglob("*"):
            if not file_path.is_file() or file_path.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            if "offstream" in file_path.parent.name.lower():
                continue
            vid_count += 1
            m = _FILENAME_TS_RE.search(file_path.name)
            if m:
                d_str, t_str = m.group(1), m.group(2)
                dates.append(d_str)
                hours_sum += _estimate_video_hours(file_path, d_str, t_str)

        if live_sub_count > 0:
            stat.archive_sessions += live_sub_count
        elif dates:
            stat.archive_sessions += len(set(dates))
        elif vid_count > 0:
            stat.archive_sessions += vid_count

        stat.video_files += vid_count
        stat.estimated_hours += hours_sum
        if dates:
            first_d, last_d = min(dates), max(dates)
            stat.first_date = min(stat.first_date, first_d) if stat.first_date else first_d
            stat.last_date = max(stat.last_date, last_d) if stat.last_date else last_d

    # Crossovers sauber den Ziel-Kategorien gutschreiben (inkl. reiner Gast-Titel wie Star Wars)
    for target_key, source_name, ep_label in crossover_queue:
        if target_key not in cats:
            display_name, aliases = _meta_for_key(target_key, target_key)
            cats[target_key] = CategoryStats(
                key=target_key, name=display_name, folder_name="", aliases=aliases
            )
        target = cats[target_key]
        target.crossover_mentions += 1
        note = f"Kombi-Stream in {source_name} ({ep_label})"
        if note not in target.highlights:
            target.highlights.append(note)

    # Frisch über Live-Helix erfasste Sessions bewahren, sofern sie NACH dem Archiv-Stand liegen
    if previous is not None:
        for old_key, old_cat in previous.categories.items():
            if not old_cat.live_extra_sessions:
                continue
            if old_key in cats:
                cur = cats[old_key]
                kept = [
                    s
                    for s in old_cat.live_extra_sessions
                    if not cur.last_date or s.get("date", "") > cur.last_date
                ]
                cur.live_extra_sessions = kept
            else:
                cats[old_key] = CategoryStats(
                    key=old_cat.key,
                    name=old_cat.name,
                    folder_name=old_cat.folder_name,
                    aliases=list(old_cat.aliases),
                    live_extra_sessions=list(old_cat.live_extra_sessions),
                )

    return ArchiveSnapshot(
        archive_dir=str(root),
        last_archive_scan=datetime.now().strftime("%Y-%m-%d %H:%M"),
        test_sessions=test_sessions,
        categories=cats,
    )


class StreamerKnowledgeStore:
    """Privates, selbst-fortschreibendes Streamer-Portfolio & 2-Stufen-Mini-RAG."""

    def __init__(
        self,
        root_dir: str | Path = "uservault",
        *,
        archive_dir: str = "",
    ) -> None:
        self.root = Path(root_dir)
        self.portfolio_path = self.root / "_streamer_portfolio.md"
        self.archive_path = self.root / "_streamer_archive.json"
        self.default_archive_dir = archive_dir.strip()
        self._md_mtime_ns = 0
        self._json_mtime_ns = 0
        self._profile_bullets: list[str] = []
        self._milestone_bullets: list[str] = []
        self._auto_bullets: list[str] = []
        self._archive: ArchiveSnapshot = ArchiveSnapshot(archive_dir=self.default_archive_dir)
        self._ensure_initialized()
        self.reload()

    # ----- Markdown-Helfer ------------------------------------------------- #

    @staticmethod
    def _initial_markdown() -> str:
        prof = "\n".join(f"- {b}" for b in DEFAULT_MANUAL_PROFILE)
        mile = "\n".join(f"- {b}" for b in DEFAULT_MILESTONES)
        return (
            "# Privates Streamer-Portfolio & Kanal-Wissen (nur lokal – nicht öffentlich)\n\n"
            f"## {SECTION_PROFILE}\n"
            f"{prof}\n\n"
            f"## {SECTION_MILESTONES}\n"
            f"{mile}\n\n"
            f"## {SECTION_AUTO}\n"
        )

    @staticmethod
    def _get_section_bullets(text: str, heading: str) -> list[str]:
        m = re.search(rf"(?ms)^## {re.escape(heading)}\n(.*?)(?=\n## |\Z)", text)
        if not m:
            return []
        out: list[str] = []
        for raw in m.group(1).splitlines():
            line = raw.strip()
            if line.startswith("- "):
                item = line[2:].strip()
                if item:
                    out.append(item)
        return out

    @staticmethod
    def _replace_section(text: str, heading: str, bullets: Sequence[str]) -> str:
        body = "\n".join(f"- {b}" for b in bullets if b.strip())
        section = f"## {heading}\n{body}" if body else f"## {heading}"
        pattern = rf"(?ms)^## {re.escape(heading)}\n.*?(?=\n## |\Z)"
        if re.search(pattern, text):
            return re.sub(pattern, section, text, count=1).rstrip() + "\n"
        return text.rstrip() + "\n\n" + section + "\n"

    def _ensure_initialized(self) -> None:
        if not self.portfolio_path.exists():
            try:
                _atomic_write_text(self.portfolio_path, self._initial_markdown())
            except OSError:
                LOGGER.exception("Konnte initiales Streamer-Portfolio nicht anlegen")

    def _stat_mtime(self, path: Path) -> int:
        try:
            return path.stat().st_mtime_ns if path.exists() else 0
        except OSError:
            return 0

    def reload(self) -> None:
        if self.portfolio_path.exists():
            try:
                raw_md = self.portfolio_path.read_text(encoding="utf-8")
                self._profile_bullets = self._get_section_bullets(raw_md, SECTION_PROFILE)
                self._milestone_bullets = self._get_section_bullets(raw_md, SECTION_MILESTONES)
                self._auto_bullets = self._get_section_bullets(raw_md, SECTION_AUTO)
                self._md_mtime_ns = self._stat_mtime(self.portfolio_path)
            except OSError:
                LOGGER.exception("Konnte _streamer_portfolio.md nicht lesen")
        if self.archive_path.exists():
            try:
                raw_json = json.loads(self.archive_path.read_text(encoding="utf-8"))
                if isinstance(raw_json, Mapping):
                    self._archive = ArchiveSnapshot.from_dict(raw_json)
                    self._json_mtime_ns = self._stat_mtime(self.archive_path)
            except (OSError, json.JSONDecodeError):
                LOGGER.exception("Konnte _streamer_archive.json nicht lesen")

    def reload_if_changed(self) -> bool:
        md_m = self._stat_mtime(self.portfolio_path)
        js_m = self._stat_mtime(self.archive_path)
        if md_m != self._md_mtime_ns or js_m != self._json_mtime_ns:
            self.reload()
            return True
        return False

    @property
    def archive(self) -> ArchiveSnapshot:
        self.reload_if_changed()
        return self._archive

    @property
    def profile_bullets(self) -> list[str]:
        self.reload_if_changed()
        return list(self._profile_bullets)

    @property
    def milestone_bullets(self) -> list[str]:
        self.reload_if_changed()
        return list(self._milestone_bullets)

    @property
    def auto_bullets(self) -> list[str]:
        self.reload_if_changed()
        return list(self._auto_bullets)

    def save_manual_sections(
        self,
        profile_lines: Sequence[str],
        milestone_lines: Sequence[str],
        *,
        auto_lines: Sequence[str] | None = None,
    ) -> None:
        """Speichert geschützte manuelle Streamer-Infos (aus der GUI)."""
        self._ensure_initialized()
        raw = self.portfolio_path.read_text(encoding="utf-8")
        clean_prof = [
            line.strip().lstrip("-*• ").strip()[:280] for line in profile_lines if line.strip()
        ]
        clean_mile = [
            line.strip().lstrip("-*• ").strip()[:280] for line in milestone_lines if line.strip()
        ]
        updated = self._replace_section(raw, SECTION_PROFILE, clean_prof)
        updated = self._replace_section(updated, SECTION_MILESTONES, clean_mile)
        if auto_lines is not None:
            clean_auto = [
                line.strip().lstrip("-*• ").strip()[:260] for line in auto_lines if line.strip()
            ]
            updated = self._replace_section(updated, SECTION_AUTO, clean_auto[-25:])
        _atomic_write_text(self.portfolio_path, updated)
        self.reload()

    def append_auto_fact(self, raw_notes: str) -> int:
        """Hängt vom Bot gelernte Streamer-/Kanal-Fakten sicher an (überschreibt manuelle Teile nie!)."""
        self._ensure_initialized()
        self.reload_if_changed()
        candidates: list[str] = []
        for raw in (raw_notes or "").splitlines():
            stripped = raw.strip().lstrip("-*• ").strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.lower() in {"keine", "keine.", "none", "n/a"}:
                continue
            safe = sanitize_memory_note(stripped)
            if safe:
                candidates.append(safe)
        if not candidates:
            return 0

        existing_all = [
            re.sub(r"[^\w]+", " ", b.lower()).strip()
            for b in (*self._profile_bullets, *self._milestone_bullets, *self._auto_bullets)
        ]
        added: list[str] = []
        for cand in candidates[:3]:
            norm = re.sub(r"[^\w]+", " ", cand.lower()).strip()
            if not norm:
                continue
            if any(
                norm == prev or SequenceMatcher(None, norm, prev).ratio() >= 0.85
                for prev in existing_all
            ):
                continue
            existing_all.append(norm)
            added.append(cand)
        if not added:
            return 0

        merged = (self._auto_bullets + added)[-25:]
        raw_md = self.portfolio_path.read_text(encoding="utf-8")
        updated = self._replace_section(raw_md, SECTION_AUTO, merged)
        _atomic_write_text(self.portfolio_path, updated)
        self.reload()
        LOGGER.info("Streamer-RAG automatisch ergänzt (+%d Fakten)", len(added))
        return len(added)

    # ----- OBS-Archiv-Sync & Live-Stream-Tracking -------------------------- #

    def _save_archive(self, snap: ArchiveSnapshot) -> None:
        self._archive = snap
        _atomic_write_text(
            self.archive_path, json.dumps(snap.to_dict(), indent=2, ensure_ascii=False) + "\n"
        )
        self._json_mtime_ns = self._stat_mtime(self.archive_path)

    def sync_obs_archive(self, archive_dir: str | Path | None = None) -> ArchiveSnapshot:
        """Scannt den OBS-Archiv-Ordner und speichert den RAG-Index atomar."""
        self.reload_if_changed()
        target = str(archive_dir or self._archive.archive_dir or self.default_archive_dir).strip()
        if not target or not Path(target).is_dir():
            return self._archive
        snap = scan_obs_archive(target, previous=self._archive)
        self._save_archive(snap)
        LOGGER.info(
            "OBS-Streamarchiv synchronisiert: %d Live-Streams, ~%.1f Std., %d Kategorien",
            snap.total_live_sessions,
            snap.total_estimated_hours,
            len(snap.categories),
        )
        return snap

    def sync_obs_archive_if_available(self) -> bool:
        """Stiller Sync beim Bot-Start (No-Op, wenn Laufwerk/Ordner nicht existiert)."""
        target = self._archive.archive_dir or self.default_archive_dir
        if not target or not Path(target).is_dir():
            return False
        self.sync_obs_archive(target)
        return True

    def record_live_session(
        self,
        game: str,
        title: str = "",
        *,
        date_str: str | None = None,
    ) -> bool:
        """Zählt einen aktuell laufenden Live-Stream automatisch 1x pro (Tag, Kategorie) mit."""
        clean_game = sanitize_untrusted_text(game, max_len=60)
        if not clean_game or clean_game.lower() in ("unbekannt", "unknown", "none"):
            return False
        self.reload_if_changed()
        day = date_str or datetime.now().strftime("%Y-%m-%d")
        key = _canonical_key(clean_game)
        display_name, aliases = _meta_for_key(key, clean_game)

        cat = self._archive.categories.get(key)
        if cat is None:
            cat = CategoryStats(key=key, name=display_name, aliases=aliases)
            self._archive.categories[key] = cat

        # Wenn der Tag bereits im Archiv oder in live_extra_sessions gezählt wurde -> kein Duplikat!
        if cat.last_date and day <= cat.last_date:
            return False
        if any(s.get("date") == day for s in cat.live_extra_sessions):
            return False

        clean_title = sanitize_untrusted_text(title, max_len=80)
        cat.live_extra_sessions.append({"date": day, "title": clean_title})
        self._save_archive(self._archive)
        LOGGER.info("Live-Stream im Streamer-RAG fortgeschrieben: %s (%s)", cat.name, day)
        return True

    # ----- 2-Stufen-RAG-Retrieval für den System-Prompt -------------------- #

    def format_archive_overview(self) -> str:
        """Kompakte Übersicht für GUI & Statistik."""
        snap = self.archive
        if not snap.categories:
            return "Noch kein OBS-Streamarchiv eingelesen."
        lines = [
            f"Gesamt: {snap.total_live_sessions} Live-Streams | ~{snap.total_estimated_hours:.0f} Std. | "
            f"{len(snap.categories)} Kategorien ({snap.first_stream_date or '?'} bis {snap.last_stream_date or '?'})"
        ]
        for cat in snap.sorted_categories():
            cross = f" (+{cat.crossover_mentions} Kombi)" if cat.crossover_mentions else ""
            hrs = f", ~{cat.estimated_hours:.0f}h" if cat.estimated_hours >= 1.0 else ""
            rng = (
                f" [{cat.effective_first_date}..{cat.effective_last_date}]"
                if cat.effective_first_date
                else ""
            )
            lines.append(f"• {cat.name}: {cat.total_live_sessions}x{cross}{hrs}{rng}")
        return "\n".join(lines)

    def _match_categories(self, search_text: str) -> list[CategoryStats]:
        low = search_text.lower()
        tokens = set(re.findall(r"[a-z0-9äöüß]+", low))
        scored: list[tuple[int, CategoryStats]] = []
        for cat in self._archive.categories.values():
            score = 0
            terms = [cat.name.lower(), cat.key, *cat.aliases]
            for term in terms:
                t = term.strip()
                if not t:
                    continue
                if " " in t:
                    if t in low:
                        score += 6
                elif len(t) <= 3:
                    if t in tokens:
                        score += 5
                elif re.search(rf"\b{re.escape(t)}", low):
                    score += 5
            for hl in cat.highlights:
                hl_low = hl.lower()
                if any(tok in hl_low for tok in tokens if len(tok) >= 5):
                    score += 1
            if score > 0:
                scored.append((score, cat))
        scored.sort(key=lambda pair: (pair[0], pair[1].total_live_sessions), reverse=True)
        return [cat for _, cat in scored[:5]]

    @staticmethod
    def _format_category_detail(cat: CategoryStats) -> str:
        n = cat.total_live_sessions
        cross = f" (+ {cat.crossover_mentions}x als Kombi-Stream)" if cat.crossover_mentions else ""
        bits = [
            f"bisher {n} archivierte Haupt-Streams{cross} -> nächster/heutiger neuer Haupt-Stream wäre Nr. {n + 1}"
        ]
        if cat.estimated_hours >= 1.0:
            bits.append(f"~{cat.estimated_hours:.0f} Std.")
        if cat.effective_first_date and cat.effective_last_date:
            if cat.effective_first_date == cat.effective_last_date:
                bits.append(f"am {cat.effective_first_date}")
            else:
                bits.append(f"{cat.effective_first_date} bis {cat.effective_last_date}")
        line = f"- {cat.name}: " + ", ".join(bits)
        if cat.highlights:
            line += f" | Besonderheiten: {', '.join(cat.highlights[:4])}"
        return line

    def build_prompt_context(
        self,
        query: str = "",
        recent_turns: Sequence[tuple[str, str]] = (),
        *,
        current_game: str = "",
    ) -> str:
        """Erzeugt den kompakten 2-Stufen-RAG-Block für den Bot-Systemprompt."""
        self.reload_if_changed()
        blocks: list[str] = []

        # Stufe 1: Immer aktives Kern-Wissen über den Streamer
        core_lines: list[str] = []
        for b in self._profile_bullets[:6]:
            core_lines.append(f"- {b}")
        for b in self._milestone_bullets[:4]:
            core_lines.append(f"- {b}")
        for b in self._auto_bullets[-6:]:
            core_lines.append(f"- [Neu gelernt] {b}")

        snap = self._archive
        if snap.categories:
            top8 = ", ".join(
                f"{c.name} ({c.total_live_sessions}x)"
                for c in snap.sorted_categories()[:8]
                if c.total_live_sessions > 0
            )
            core_lines.append(
                f"- Kanal-Statistik (seit {snap.first_stream_date or '2021'}): "
                f"{snap.total_live_sessions} archivierte Live-Streams (~{snap.total_estimated_hours:.0f} Std., "
                f"nächster neuer Live-Stream ist insgesamt Nr. {snap.total_live_sessions + 1}) "
                f"in {len(snap.categories)} Kategorien. Top-Formate: {top8}."
            )
            if current_game.strip():
                cur_key = _canonical_key(current_game)
                cur_cat = snap.categories.get(cur_key)
                if cur_cat is not None:
                    core_lines.append(
                        f"- Aktuelle Stream-Kategorie '{cur_cat.name}': bisher "
                        f"{cur_cat.total_live_sessions} archivierte Haupt-Streams "
                        f"(ein neuer Stream heute ist der {cur_cat.total_live_sessions + 1}. "
                        f"{cur_cat.name}-Stream und insgesamt der {snap.total_live_sessions + 1}. "
                        "archivierte Live-Stream des Kanals)."
                    )

        if core_lines:
            blocks.append(
                "Privates Hintergrundwissen über den Streamer & Kanal-Historie "
                "(nutze es natürlich wie ein langjähriger Stammgast, zähle niemals Dateipfade "
                "oder rohe Datenbank-Listen auf und erfinde keine zusätzlichen Zahlen):\n"
                + "\n".join(core_lines)
            )

        # Stufe 2: On-Demand RAG-Treffer nur bei inhaltlich passender Frage
        if snap.categories:
            recent_user_text = " ".join(
                content for role, content in list(recent_turns)[-3:] if role == "user"
            )
            search_blob = f"{query} {recent_user_text}".strip()
            rag_lines: list[str] = []

            if search_blob:
                matched = self._match_categories(search_blob)
                for cat in matched:
                    rag_lines.append(self._format_category_detail(cat))

                if _BROAD_HISTORY_RE.search(search_blob):
                    all_ranked = ", ".join(
                        f"{c.name}: {c.total_live_sessions}x"
                        + (f"+{c.crossover_mentions}Kombi" if c.crossover_mentions else "")
                        for c in snap.sorted_categories()
                    )
                    rag_lines.append(f"- Vollständige Kategorie-Übersicht: {all_ranked}.")
                    # Früheste Streams für "wann angefangen?"
                    earliest = sorted(
                        [c for c in snap.categories.values() if c.effective_first_date],
                        key=lambda c: c.effective_first_date,
                    )[:3]
                    if earliest:
                        early_str = "; ".join(
                            f"{c.name} ab {c.effective_first_date}" for c in earliest
                        )
                        rag_lines.append(f"- Früheste archivierte Streams: {early_str}.")

            if rag_lines:
                blocks.append(
                    "Passende Details aus dem lokalen Stream-Archiv (RAG-Treffer zur aktuellen Frage):\n"
                    + "\n".join(rag_lines)
                )

        return "\n\n".join(blocks)
