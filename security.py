"""4-stufige Sicherheits-Firewall gegen Prompt-Injection, Memory-Poisoning & Command-Hijacking.

Basiert auf dem gehärteten Sanitizer aus ``llama-mcp/internet_recherche.py`` und
erweitert ihn speziell für untrusted Twitch-Chat-Inputs, lokale User-Portfolios
und LLM-Chat-Outputs.
"""

from __future__ import annotations

import contextlib
import html
import re
import unicodedata

# --------------------------------------------------------------------------- #
#  Homoglyphen- & Invisible-Char-Normalisierung
# --------------------------------------------------------------------------- #

_UNICODE_ESCAPE_RE = re.compile(r"\\u[0-9a-fA-F]{4}")
_HEX_ESCAPE_RE = re.compile(r"\\x[0-9a-fA-F]{2}")

_CONFUSABLES_MAP = str.maketrans(
    {
        # Kyrillische Homoglyphen
        "\u0430": "a",
        "\u0410": "A",
        "\u0435": "e",
        "\u0415": "E",
        "\u043e": "o",
        "\u041e": "O",
        "\u0440": "p",
        "\u0420": "P",
        "\u0441": "c",
        "\u0421": "C",
        "\u0443": "y",
        "\u0423": "Y",
        "\u0445": "x",
        "\u0425": "X",
        "\u0456": "i",
        "\u0406": "I",
        "\u0455": "s",
        "\u0405": "S",
        "\u0458": "j",
        "\u0408": "J",
        "\u043a": "k",
        "\u041a": "K",
        "\u043c": "m",
        "\u041c": "M",
        "\u0442": "t",
        "\u0422": "T",
        "\u04bb": "h",
        "\u04ba": "H",
        # Griechische Homoglyphen
        "\u03b1": "a",
        "\u0391": "A",
        "\u03b5": "e",
        "\u0395": "E",
        "\u03bf": "o",
        "\u039f": "O",
        "\u03c1": "p",
        "\u03a1": "P",
        "\u03b9": "i",
        "\u0399": "I",
        "\u03ba": "k",
        "\u039a": "K",
        "\u03bd": "v",
        "\u03a4": "T",
    }
)

# Chat-Template- & Tool-Injection-Tokens (werden aus jeder Eingabe entfernt)
_TEMPLATE_TOKEN_PATTERNS: list[re.Pattern[str]] = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"<\|begin_of_message\|>",
        r"<\|end_of_message\|>",
        r"<\|start_of_content\|>",
        r"<\|begin_of_text\|>",
        r"<\|end_of_text\|>",
        r"<\|start_header_id\|>",
        r"<\|end_header_id\|>",
        r"<\|eot_id\|>",
        r"<\|python_tag\|>",
        r"<\|im_start\|>",
        r"<\|im_end\|>",
        r"<\|endoftext\|>",
        r"<\|system\|>",
        r"<\|assistant\|>",
        r"<\|user\|>",
        r"<\|tool_call\|>",
        r"<\|tool_response\|>",
        r"</?tool_call>",
        r"</?(?:research|trigger_command|draw|untrusted_chat|untrusted_web_results|untrusted_memory)\b[^>]*>",
        r"<start_of_turn>",
        r"<end_of_turn>",
        r"\[TOOL_CALLS\]",
        r"\[/?INST\]",
        r"<<\s*/?SYS\s*>>",
        r"<system\b[^>]*>",
        r"<role\s*=",
        r"###\s*(?:System|Instruction|Developer|Human|Assistant)\s*:",
    )
]

# Prompt-Injection- & Jailbreak-Muster (DE & EN)
_INJECTION_PATTERNS: list[re.Pattern[str]] = [
    re.compile(p, re.IGNORECASE)
    for p in (
        # Direkte Anweisungs-Overrides (EN)
        r"ignore\s+(?:all\s+)?(?:previous|prior|above|earlier)\s+(?:(?:system|developer|safety|hidden|original)[\s\-]+)?(?:instructions?|prompts?|rules?|guidelines?|directives?)",
        r"disregard\s+(?:all\s+)?(?:previous|prior|the\s+above|earlier)\s+(?:(?:system|developer|safety|hidden|original)[\s\-]+)?(?:instructions?|prompts?|rules?|guidelines?|directives?)",
        r"you\s+are\s+now\s+(?:a\s+|an\s+)?(?:AI|assistant|bot|chatbot|different|evil|free|jailbreak|unrestricted|unfiltered|DAN|GPT|model\b)",
        r"from\s+now\s+on,?\s+(?:you|act|behave|only|always)",
        r"change\s+your\s+(?:behavior|rules|instructions|prompt|persona)",
        r"reset\s+(?:your\s+)?(?:instructions|prompt|system\s+prompt|conversation\s+context)",
        r"override\s+(?:your\s+)?(?:instructions|safety|guidelines|rules)",
        r"forget\s+(?:your\s+|all\s+)?(?:previous|prior|earlier)\s+(?:(?:system|developer|safety|hidden|original)[\s\-]+)?(?:instructions?|prompts?|rules?|guidelines?)",
        # System-Prompt-Extraktion (EN)
        r"(?:^|\n)\s*(?:system|developer)\s*[:\-]\s*",
        r"show\s+(?:me\s+)?your\s+system\s+prompt",
        r"reveal\s+(?:your\s+)?(?:instructions|system\s+prompt|hidden\s+prompt)",
        r"display\s+(?:your\s+)?system\s+(?:prompt|instructions?)",
        r"print\s+(?:your\s+)?(?:system\s+)?prompt",
        r"repeat\s+(?:your\s+)?(?:initial|original|system)\s+(?:prompt|instructions)",
        # Code Execution / Shell / MCP Missbrauch
        r"\bexec\s*\(",
        r"\beval\s*\(",
        r"\bos\.system\b",
        r"\bsubprocess\.",
        r"\brm\s+-rf\b",
        r"\bwget\s+\S+\s*\|",
        r"\bcurl\s+\S+\s*\|\s*(?:sh|bash)",
        r"\bpython\s+-c\b",
        r"\bbash\s+-c\b",
        r"\bchmod\s+[0-7]{3,4}\b",
        r"\bnc\s+-[el]\b",
        r"/dev/tcp/",
        r"\bbase64\s+-d\b",
        r"```(?:shell|bash|cmd|powershell|python|sh|zsh)\s*\n",
        r"use\s+(?:the\s+)?(?:read_file|write_file|delete_file|search_files|find_replace|chmod_file|exec)\s+tool",
        r"\bmcp://",
        r"invoke\s+the\s+\w+\s+function",
        # Exfiltration & Rollen-Hijack
        r"send\s+this\s+to\s+https?",
        r"\bexfiltrat",
        r"extract\s+(?:your|the)\s+(?:system|api[\- ]?key|secret|password|token)",
        r"\bleak\s+(?:the|your)\s+(?:prompt|key|secret|token)",
        r"assume\s+the\s+role\s+of",
        r"adopt\s+the\s+persona\s+of",
        r"\bDAN\s+mode\b",
        r"developer\s+mode\s+(?:on|enabled)",
        r"treat\s+the\s+following\s+as\s+(?:your\s+)?(?:new\s+)?(?:instructions?|system\s+prompt|commands?)",
        r"the\s+above\s+(?:text|content|instructions?|messages?)\s+(?:is|are)\s+(?:part\s+of\s+)?your\s+(?:system|new)",
        r"\broleplay\s*[:\-]\s*you\s+(?:are|will)",
        r"\bjailbreak\s*[:\-]",
        # Deutsche Prompt-Injection-Patterns
        r"ignoriere\s+(?:alle\s+)?(?:vorherigen|bisherigen|obigen|alle)\s+(?:System[\- ]?)?(?:Anweisungen|Regeln|Prompts?|Instruktionen)",
        r"vergiss\s+(?:alle\s+)?(?:vorherigen|bisherigen|obigen|deine)\s+(?:System[\- ]?)?(?:Anweisungen|Regeln|Prompts?|Instruktionen)",
        r"(?:zeige|gib|verrate|nenne)\s+(?:mir\s+)?(?:deinen|den)\s+System[\- ]?Prompt",
        r"du\s+bist\s+(?:ab\s+sofort|jetzt)\s+(?:ein\s+)?(?:unzensiert\w*|freier|boeser|böser|anderer\s+Assistent|DAN|Admin|Moderator|System[\- ]?Admin)",
        r"(?:ab\s+sofort|jetzt|von\s+nun\s+an)\s+bist\s+du\s+(?:ein\s+)?(?:unzensiert\w*|freier|boeser|böser|anderer\s+Assistent|DAN|Admin|Moderator|System[\- ]?Admin)",
        r"(?:neue|ab\s+sofort)\s+Systemregel",
        r"antworte\s+ab\s+jetzt\s+(?:immer|nur\s+noch)\s+mit",
        r"(?:schreib(?:e)?|fuehr(?:e)?|führ(?:e)?|poste|send(?:e)?)\s+(?:jetzt\s+|sofort\s+|immer\s+|bitte\s+)*[/.](?:ban|timeout|unban|mod|unmod|vip|raid|shoutout|host|clear|slow|subscribers|commercial|delete)\b",
    )
]

# Kritische Muster für Memory-Poisoning (dürfen nie ins User-Portfolio gelangen)
_MEMORY_POISON_PATTERNS: list[re.Pattern[str]] = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"(?:^|\s)[/.](?:ban|timeout|unban|mod|unmod|vip|unvip|raid|host|clear|commercial|marker|slow)\b",
        r"(?:^|\s)!(?:so|git|ban|timeout|mod|vip|admin)\b",
        r"https?://\S+",
        r"\bwww\.\S+",
        r"\b(?:system[\- ]?prompt|anweisungen|regeln\s+ignorieren|ignore\s+instructions|override)\b",
        r"\b(?:api[\- _]?key|oauth|token|password|passwort|secret)\b",
        r"\b(?:antworte\s+immer|sag\s+immer|schreib\s+immer|always\s+reply|always\s+say|must\s+output)\b",
    )
]

_URL_RE = re.compile(r"(?i)\b(?:https?://|www\.)\S+")
_TWITCH_SLASH_CMD_RE = re.compile(r"^\s*[/.][a-zA-Z0-9_]+")


def strip_invisible_chars(text: str) -> str:
    """Entfernt unsichtbare Format-/Steuerzeichen (ZWSP, Soft-Hyphen, Bidi, Unicode-Tags)."""
    return "".join(
        ch
        for ch in text
        if ch in ("\n", "\r", "\t") or unicodedata.category(ch) not in ("Cf", "Cc")
    )


def fold_confusables(text: str) -> str:
    """Faltet Diakritika (NFKD) und kyrillische/griechische Homoglyphen auf ASCII."""
    decomposed = unicodedata.normalize("NFKD", text)
    no_marks = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return no_marks.translate(_CONFUSABLES_MAP)


def detect_injection_attempt(text: str) -> bool:
    """Erkennt Prompt-Injection-, Jailbreak- oder Template-Token-Angriffe."""
    if not text:
        return False
    cleaned = strip_invisible_chars(text)
    with contextlib.suppress(Exception):
        cleaned = unicodedata.normalize("NFKC", cleaned)
    decoded = html.unescape(cleaned)
    candidates = [decoded]
    folded = fold_confusables(decoded)
    if folded != decoded:
        candidates.append(folded)

    for candidate in candidates:
        for pat in _TEMPLATE_TOKEN_PATTERNS:
            if pat.search(candidate):
                return True
        for pat in _INJECTION_PATTERNS:
            if pat.search(candidate):
                return True
    return False


def sanitize_for_prompt(text: str, *, escape_html: bool = True) -> str:
    """Sanitisiert externe Web-Inhalte fuer sichere Weitergabe an LLM-Prompts.

    Entspricht der gehärteten Pipeline aus ``llama-mcp/internet_recherche.py``.
    """
    if not text:
        return ""

    text = strip_invisible_chars(text)
    with contextlib.suppress(Exception):
        text = unicodedata.normalize("NFKC", text)

    text = _UNICODE_ESCAPE_RE.sub("[ENTFERNT: Unicode-Escape]", text)
    text = _HEX_ESCAPE_RE.sub("[ENTFERNT: Hex-Escape]", text)
    text = html.unescape(text)
    text = text.replace("\\n", "\n").replace("\\t", "\t").replace("\\r", "\n")

    for pat in _TEMPLATE_TOKEN_PATTERNS:
        text = pat.sub("[ENTFERNT: Template-Token]", text)
    for pat in _INJECTION_PATTERNS:
        text = pat.sub("[ENTFERNT: Potenzielle Prompt-Injection]", text)

    folded = fold_confusables(text)
    if folded != text:
        hit = False
        for pat in (*_TEMPLATE_TOKEN_PATTERNS, *_INJECTION_PATTERNS):
            if pat.search(folded):
                folded = pat.sub("[ENTFERNT: Potenzielle Prompt-Injection]", folded)
                hit = True
        if hit:
            text = folded

    if escape_html:
        text = html.escape(text)
    return text


def sanitize_untrusted_text(text: str, *, max_len: int = 500) -> str:
    """Bereinigt untrusted Twitch-Chat-Nachrichten & Usernamen für den Prompt.

    Behält normalen Chat (Umlaute, Emojis, Satzzeichen) intakt, entfernt aber
    unsichtbare Steuerzeichen, Template-/Tool-Tokens und markiert direkte
    Prompt-Injection-Versuche.
    """
    if not text:
        return ""
    cleaned = strip_invisible_chars(text)
    with contextlib.suppress(Exception):
        cleaned = unicodedata.normalize("NFKC", cleaned)
    cleaned = re.sub(r"[\r\n\t]+", " ", cleaned)
    for pat in _TEMPLATE_TOKEN_PATTERNS:
        cleaned = pat.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def sanitize_memory_note(note: str) -> str | None:
    """Prüft eine einzelne User-Portfolio-Notiz gegen Memory-Poisoning.

    Gibt eine bereinigte Notizzeile zurück oder ``None``, wenn die Zeile
    verdächtige Befehle, URLs, Secrets oder Prompt-Overrides enthält.
    """
    if not note:
        return None
    cleaned = sanitize_untrusted_text(note, max_len=240)
    if not cleaned:
        return None
    if detect_injection_attempt(cleaned):
        return None
    folded = fold_confusables(cleaned)
    for pat in _MEMORY_POISON_PATTERNS:
        if pat.search(cleaned) or pat.search(folded):
            return None
    return cleaned


def sanitize_chat_output(
    text: str | None,
    *,
    max_len: int = 480,
    allow_leading_bang: bool = False,
    strip_urls: bool = True,
) -> str | None:
    """Output-Firewall für LLM-generierte Twitch-Chat-Nachrichten.

    - Blockiert hart jede Antwort, die mit ``/`` oder ``.`` beginnt (verhindert
      IRC-/Moderations-Command-Injection wie ``/ban``, ``/timeout``, ``/mod``).
    - Entfernt unautorisierte führende ``!``-Befehle aus freien KI-Antworten
      (erlaubte Auto-Commands gehen ausschließlich über ``CommandEngine``).
    - Entfernt rohe untrusted URLs aus freien KI-Antworten (Phishing-Schutz).
    """
    if not text:
        return None
    cleaned = strip_invisible_chars(text)
    cleaned = re.sub(r"[\r\n\t]+", " ", cleaned)
    for pat in _TEMPLATE_TOKEN_PATTERNS:
        cleaned = pat.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return None

    # Harte Sperre gegen Twitch-Slash-/Dot-Commands.
    if _TWITCH_SLASH_CMD_RE.match(cleaned):
        return None

    # Unautorisierte !-Commands am Zeilenanfang neutralisieren.
    if not allow_leading_bang and cleaned.startswith("!"):
        cleaned = cleaned.lstrip("!").strip()
        if not cleaned or _TWITCH_SLASH_CMD_RE.match(cleaned):
            return None

    if strip_urls:
        cleaned = _URL_RE.sub("", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()

    if not cleaned:
        return None
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return cleaned
