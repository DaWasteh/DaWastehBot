"""Gesprächsfluss, Follow-Up-Fenster, Fragen-Bremse & persistenter Anti-Repeat-Speicher.

Behebt die drei Kernprobleme typischer Twitch-KI-Bots:
1. Ignorieren von Rückantworten, weil Zuschauer nicht jedes Mal ``@PandaBot`` tippen.
2. Ständige generische Gegenfragen am Ende jeder Antwort ("Interview-Modus").
3. Immer gleiche Idle-Fragen nach Bot-Neustarts.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from collections import deque
from collections.abc import Sequence
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
#  Abwechslungsreiche Idle-Themen-Winkel (keine endlosen Standard-Fragen)
# --------------------------------------------------------------------------- #

IDLE_TOPIC_ANGLES: tuple[str, ...] = (
    "Mach eine kurze, trockene Beobachtung passend zur aktuellen Stream-Kategorie oder zum Thema – ohne Fragezeichen am Ende.",
    "Wirf einen charmanten, leicht absurden Mini-Hot-Take aus Tech, Gaming oder Alltag in den Raum (1-2 Sätze, locker).",
    "Erzähl einen extrem kurzen, überraschenden Mini-Fakt oder eine trockene Randnotiz passend zum Stream-Vibe.",
    "Mach eine witzige, entspannte Status-Bemerkung als Chat-Maskottchen, die organisch ein Gespräch ermöglicht, ohne nach Aktivität zu betteln.",
    "Wirf eine konkrete, witzige Entweder-Oder-Spinnerei oder ein kleines Gedankenspiel in den Raum (nicht generisch wie 'Was macht ihr heute?').",
    "Kommentier locker die Stimmung oder das aktuelle Thema aus dem Verlauf mit einem frischen Dreh.",
)


# --------------------------------------------------------------------------- #
#  Persistenter Anti-Repeat-Speicher (überlebt Neustarts!)
# --------------------------------------------------------------------------- #


class BotPersistentState:
    """Speichert letzte Bot-Nachrichten, Opener und Themen-Index auf Disk."""

    def __init__(self, path: str | Path, *, max_items: int = 40) -> None:
        self.path = Path(path)
        self.max_items = max_items
        self.recent_messages: deque[str] = deque(maxlen=max_items)
        self.recent_openers: deque[str] = deque(maxlen=max_items)
        self.angle_index: int = 0
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return
        for msg in raw.get("recent_messages", [])[-self.max_items :]:
            if isinstance(msg, str) and msg.strip():
                self.recent_messages.append(msg.strip())
        for op in raw.get("recent_openers", [])[-self.max_items :]:
            if isinstance(op, str) and op.strip():
                self.recent_openers.append(op.strip())
        try:
            self.angle_index = int(raw.get("angle_index", 0))
        except (TypeError, ValueError):
            self.angle_index = 0

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "recent_messages": list(self.recent_messages),
            "recent_openers": list(self.recent_openers),
            "angle_index": self.angle_index,
        }
        fd, tmp = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=self.path.name + ".", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    @staticmethod
    def normalize(text: str) -> str:
        return re.sub(r"[^\w]+", " ", (text or "").lower()).strip()

    @staticmethod
    def opener_of(text: str) -> str:
        words = re.findall(r"\S+", (text or "").strip())
        return " ".join(words[:8]).lower()

    def remember(self, text: str, *, persist: bool = True) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        norm = self.normalize(cleaned)
        if not any(self.normalize(prev) == norm for prev in list(self.recent_messages)[-4:]):
            self.recent_messages.append(cleaned)
        opener = self.opener_of(cleaned)
        if opener and opener not in list(self.recent_openers)[-4:]:
            self.recent_openers.append(opener)
        if persist:
            try:
                self.save()
            except OSError:
                pass

    def is_repeat(self, text: str) -> bool:
        norm = self.normalize(text)
        if not norm:
            return False
        for prev in self.recent_messages:
            p = self.normalize(prev)
            if not p:
                continue
            if norm == p:
                return True
            if len(norm) >= 18 and SequenceMatcher(None, norm, p).ratio() >= 0.85:
                return True
        return False

    def is_opener_repeat(self, text: str) -> bool:
        opener = self.opener_of(text)
        if not opener:
            return False
        for prev in self.recent_openers:
            if SequenceMatcher(None, opener, prev).ratio() >= 0.68:
                return True
        return False

    def next_idle_angle(self) -> str:
        angle = IDLE_TOPIC_ANGLES[self.angle_index % len(IDLE_TOPIC_ANGLES)]
        self.angle_index = (self.angle_index + 1) % len(IDLE_TOPIC_ANGLES)
        try:
            self.save()
        except OSError:
            pass
        return angle


# --------------------------------------------------------------------------- #
#  Fragen-Bremse (Anti-Interview-Modus)
# --------------------------------------------------------------------------- #

_GENERIC_FILLER_TAIL_QUESTIONS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i)(?:\s+|^)(?:und\s+(?:wie\s+sieht'?s\s+bei\s+dir|was\s+meinst\s+du|was\s+denkst\s+du|wie\s+findest\s+du\s+das|bei\s+dir|du)\s*\?)\s*$"
    ),
    re.compile(
        r"(?i)(?:\s+|^)(?:was\s+(?:meinst|denkst|hältst)\s+du\s+(?:dazu|davon)\s*\?|wie\s+siehst\s+du\s+das\s*\?|wie\s+geht'?s\s+dir\s+so\s*\?)\s*$"
    ),
    re.compile(
        r"(?i)(?:\s+|^)(?:what\s+do\s+you\s+think\s*\?|how\s+about\s+you\s*\?|and\s+you\s*\?)\s*$"
    ),
)


class QuestionFatigueGuard:
    """Verhindert, dass der Bot ständig generische Gegenfragen abfeuert."""

    def __init__(self, window: int = 5) -> None:
        self._recent_had_question: deque[bool] = deque(maxlen=window)

    def record_bot_reply(self, text: str) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        self._recent_had_question.append(cleaned.endswith("?"))

    def should_forbid_question(self, question_tendency: str) -> bool:
        if question_tendency == "nie":
            return True
        if question_tendency == "selten":
            # Mindestens 3 Nicht-Frage-Antworten Abstand nach einer Bot-Frage.
            recent = list(self._recent_had_question)[-3:]
            return any(recent)
        # "normal": max. 2 Fragen in den letzten 4 Antworten
        return sum(1 for flag in list(self._recent_had_question)[-4:] if flag) >= 2

    @staticmethod
    def strip_filler_question(text: str, *, force_no_question: bool) -> str:
        """Schneidet angeklebte generische Standard-Gegenfragen sauber ab."""
        cleaned = (text or "").strip()
        if not cleaned:
            return cleaned
        for pat in _GENERIC_FILLER_TAIL_QUESTIONS:
            stripped = pat.sub("", cleaned).strip()
            if stripped and len(stripped) >= 12:
                cleaned = stripped
        if force_no_question and cleaned.endswith("?"):
            # Wenn mehrere Sätze da sind und nur der letzte eine Frage ist, entferne ihn.
            sentences = re.split(r"(?<=[.!?])\s+", cleaned)
            if len(sentences) >= 2 and sentences[-1].endswith("?"):
                candidate = " ".join(sentences[:-1]).strip()
                if len(candidate) >= 14:
                    cleaned = candidate
        return cleaned


# --------------------------------------------------------------------------- #
#  Aktives Gesprächsfenster (Follow-Up) & Proaktiver Einwurf
# --------------------------------------------------------------------------- #

_OTHER_MENTION_RE = re.compile(r"(?:^|\s)@([A-Za-z0-9_]{2,32})\b")
_LOW_SIGNAL_CHAT_RE = re.compile(
    r"(?i)^(?:lol|lmao|lul|kekw|haha+|hehe+|xd+|gg|wp|nice|ok|okay|jo|ja|nein|ne|rip|f|uff|pog|pogchamp|hi|hey|moin|servus|hallo|bye|tschau|gn8|lurk|👍+|😂+|🔥+|❤️+)[!?.]*$"
)


class FollowUpTracker:
    """Entscheidet natürlich, wann der Bot ohne explizites ``@PandaBot`` mitreden darf."""

    def __init__(self, *, max_followup_turns: int = 2) -> None:
        self.max_followup_turns = max_followup_turns
        self.last_bot_reply_ts: float = 0.0
        self.last_target_user_id: str | None = None
        self.bot_asked_question: bool = False
        self.followup_turns_used: int = 0
        self.last_proactive_ts: float = 0.0
        self._recent_human_messages: deque[float] = deque(maxlen=15)

    def note_human_message(self, now: float | None = None) -> None:
        self._recent_human_messages.append(time.monotonic() if now is None else now)

    def mark_bot_spoke(
        self,
        *,
        target_user_id: str | None,
        bot_text: str,
        was_followup: bool = False,
        now: float | None = None,
    ) -> None:
        ts = time.monotonic() if now is None else now
        self.last_bot_reply_ts = ts
        self.last_target_user_id = str(target_user_id) if target_user_id else None
        self.bot_asked_question = (bot_text or "").strip().endswith("?")
        if was_followup:
            self.followup_turns_used += 1
        else:
            self.followup_turns_used = 0

    def mark_proactive_used(self, now: float | None = None) -> None:
        self.last_proactive_ts = time.monotonic() if now is None else now

    def should_engage(
        self,
        *,
        user_id: str,
        text: str,
        bot_trigger_names: set[str],
        is_reply_to_bot: bool,
        engagement_mode: str,
        follow_up_window_s: int,
        proactive_cooldown_s: int,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Prüft, ob der Bot auf eine unmarkierte Chat-Nachricht eingehen soll."""
        ts = time.monotonic() if now is None else now
        cleaned = (text or "").strip()
        if not cleaned or cleaned.startswith("!"):
            return False, ""

        # Wenn der Zuschauer explizit jemand ANDEREN @-erwähnt, nicht reingrätschen.
        mentions = {m.lower() for m in _OTHER_MENTION_RE.findall(cleaned)}
        if mentions and not (mentions & bot_trigger_names):
            return False, ""

        # 1) Native Twitch-Antwort direkt auf eine Bot-Nachricht zählt immer!
        if is_reply_to_bot:
            return True, "twitch_reply"

        if engagement_mode == "mentions_only":
            return False, ""

        # 2) Aktives Gesprächsfenster (Follow-Up)
        elapsed = ts - self.last_bot_reply_ts if self.last_bot_reply_ts > 0 else 1e9
        if elapsed <= follow_up_window_s and self.followup_turns_used < self.max_followup_turns:
            if not _LOW_SIGNAL_CHAT_RE.match(cleaned) and len(cleaned) >= 4:
                same_user = (
                    self.last_target_user_id is not None
                    and str(user_id) == self.last_target_user_id
                )
                if same_user:
                    return True, "follow_up"
                # Wenn der Bot eine offene Frage in den Raum gestellt hat, darf
                # jeder Zuschauer darauf antworten und bekommt eine Reaktion.
                if self.bot_asked_question and elapsed <= min(60, follow_up_window_s):
                    return True, "follow_up_answer"

        # 3) Proaktiver Mitredner-Modus (nur selten, bei gehaltvollen Aussagen/Fragen)
        if engagement_mode == "proactive":
            since_proactive = ts - self.last_proactive_ts if self.last_proactive_ts > 0 else 1e9
            since_bot = ts - self.last_bot_reply_ts if self.last_bot_reply_ts > 0 else 1e9
            if (
                since_proactive >= proactive_cooldown_s
                and since_bot >= 90
                and len(cleaned) >= 24
                and not _LOW_SIGNAL_CHAT_RE.match(cleaned)
                and ("?" in cleaned or len(cleaned.split()) >= 6)
            ):
                return True, "proactive"

        return False, ""


# --------------------------------------------------------------------------- #
#  Fremd-Bot-Filter (keine Endlosschleifen mit Nightbot/StreamElements/etc.)
# --------------------------------------------------------------------------- #

DEFAULT_IGNORED_BOTS: frozenset[str] = frozenset(
    {
        "nightbot",
        "streamelements",
        "streamlabs",
        "moobot",
        "fossabot",
        "wizebot",
        "kofistreambot",
        "pokemoncommunitygame",
        "sery_bot",
        "commanderroot",
        "triggerfyre",
    }
)


class KnownBotsFilter:
    """Filtert bekannte Drittanbieter-Bots heraus."""

    @staticmethod
    def is_ignored_bot(
        *,
        login: str = "",
        display_name: str = "",
        extra_bots: Sequence[str] = (),
    ) -> bool:
        candidates = {login.strip().lower(), display_name.strip().lower()} - {""}
        if not candidates:
            return False
        blocked = set(DEFAULT_IGNORED_BOTS) | {
            b.strip().lower() for b in extra_bots if b and b.strip()
        }
        return bool(candidates & blocked)
