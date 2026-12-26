# 🐼 DaWastehBot / PandaBot v2

Ein lokaler, modularer **KI-Chatbot, Zuschauer-Portfolio-Manager & interaktives OBS-Overlay** für Twitch (TwitchIO 3 / EventSub).

## Highlights des Overhauls (v2)

- **Natürlicher Gesprächsfluss & Anti-Interview-Schutz:**
  - **Gesprächsfenster (Follow-Up-Modus)** + native **Twitch-Reply-Erkennung**: Zuschauer können direkt auf Bot-Fragen antworten, ohne jedes Mal `@PandaBot` zu tippen.
  - **Fragen-Bremse:** Verhindert nervige Standard-Gegenfragen am Ende jeder Nachricht.
  - **Anfrage-Queue statt Verwerfen:** Wenn das lokale LLM gerade rechnet, werden weitere Erwähnungen sauber eingereiht (dedupliziert pro User).
  - **Persistenter Anti-Repeat-Speicher (`uservault/_bot_state.json`):** Idle-Beiträge und Opener wiederholen sich auch nach Bot-Neustarts nicht mehr.
- **Einstellbare Persönlichkeit (`persona.json`, Live-Hot-Reload):**
  - 5 Presets (*Bayrisch-Locker (Default, optimiert)*, *Tech-Nerd*, *Freches Maskottchen*, *Late-Night Co-Host*, *Gaming Hype-Buddy*).
  - Frei einstellbar in der GUI: Rolle, Dialekt, Humor-Slider, Antwortlänge, Gegenfragen-Modus, Eigeninitiative, Streamer-Fakten, Regeln & **Trocken-Test-Chat ohne Twitch**.
- **Echte lokale Zuschauer-Portfolios & privates 2-Stufen-Streamer-RAG (`uservault/`, gitignored):**
  - **Zuschauer-Portfolios (`user_portfolio.py`):** Merkt sich Rollen (Streamer, Mod, VIP, Sub, Raider, Stammgast), Chat- & Bot-Verlauf, Raids, Heat-Klicks, Sprache und Themen – inkl. **geschützter manueller Streamer-Notizen** in der GUI.
  - **Privates Streamer-RAG (`streamer_knowledge.py`):** Liest optional ein lokales OBS-Streamarchiv rein über Datei-/Ordner-Metadaten ein (Live-Streams, Stunden, Kategorien, Crossovers, exakte Ordinal-Zähler wie *„der wievielte Stream XY ist heute?“*), zählt neue Live-Streams automatisch mit und merkt sich neue Kanal-Fakten strikt nur vom Streamer (`owner_id`). Alle Daten bleiben rein lokal in `uservault/` (gitignored).
- **4-stufige Prompt-Injection-Firewall, Live-Wetter & integrierte Web-Recherche (`security.py`, `web_research.py`):**
  - Portiert die gehärtete Zero-TOCTOU SSRF-/DNS-Rebinding- & Prompt-Sanitizer-Engine aus `llama-mcp/internet_recherche.py` **direkt in den Bot** – kein separater MCP-Server nötig und **keinerlei Dateisystem-Zugriff**.
  - **Stream-Safe IP-Schutz (Default AN):** Nutzt nur feste Such-APIs (DuckDuckGo, Wikipedia, News, GitHub, arXiv, GESTIS, **Open-Meteo Wettervorhersage**) und öffnet niemals beliebige Zuschauer-Links – deine private Heim-IP bleibt geschützt!
  - **Wettervorhersage ohne IP-Ortung:** Open-Meteo liefert aktuelle & morgige Temperaturen/Regenwahrscheinlichkeit (mit konfigurierbarem Standard-Ort in Tab 6, niemals IP-Geolocation).
  - **Nativer Twitch-Helix-Kalender:** Liest Streamplan und aktiven Twitch-Urlaubsmodus direkt aus der Twitch-Helix-API für Fragen wie *„Wann ist wieder Stream?“*.
  - Output-Firewall blockiert hart `/`- und `.`-Moderationsbefehle sowie fremde URLs.
- **Reine lokale Server, native AutoTuner-Anbindung & offizielle Cloud-APIs (ohne Abo-CLIs):**
  - **AutoTuner Control API (`autotuner_client.py`):** Erkennt laufenden AutoTuner automatisch über `~/.autotuner/control_api.json` (Zero-Config, Token bleibt lokal bei AutoTuner), übernimmt automatisch das aktuell geladene Modell inkl. **Sampling-Passthrough** (`Temp`, `Top-P`, `Top-K`, `Repeat-Penalty`) und bietet direkt in Tab 6:
    - **GPU-/Geräte-Dropdown:** `Auto`, `R9700`, `RX 9070 XT`, `CPU` (inkl. automatischem `ngl=0`-Slot-Reset beim Rückwechsel auf GPU).
    - **Kontext-Limit:** `Auto`, `16k`, `32k`, `64k`, `[Benutzerdefiniert]` (spart massiv VRAM bei 128k–1M-Modellen).
    - **Modellspezifischer Thinking-Schieberegler:** Liest unterstützte Reasoning-Stufen (`Default`, `Off`, `On`, `Min`, `Low`, `Med`, `High`, `XHigh`, `Max`) direkt aus dem GGUF-`tokenizer.chat_template` und zeigt nicht verfügbare Stufen klar durchgestrichen an.
  - Weitere lokale Server: `llama.cpp (llama-server)`, `Ollama`, `LM Studio` (+ optional SSH-Tunnel auf eigenen Server).
  - Offizielle API-Keys: Google Gemini/Gemma (nativ), Anthropic Claude (native Messages API), OpenAI, OpenRouter, Groq, Mistral, DeepSeek, xAI, Z.AI Standard-API, Custom OpenAI.
- **Einstellbare Auto-Commands, Raid-Automatik & Sound Alerts (`bot_rules.json`):**
  - **Raids (EventSub `channel.raid`, 0 Mod-Rechte nötig):** Sendet konfigurierbare `!`-Commands (z. B. `!so @{user}` – `/shoutout` bleibt bewusst manuell!), persönliche KI-Begrüßung mit letztem Spiel des Raiders + OBS-Overlay Raid-Banner & Fanfare.
  - **Auto-Commands:** z. B. `!git` bei Fragen nach Git/Repo/Quellcode (Keyword+Kontext **und** KI-Intent-Allowlist) mit globalem & User-Cooldown.
  - **Sound Alerts & lokale Sounds:** Reagiert optional trocken-witzig auf Sound-Alerts-Chatmeldungen, ignoriert Fremd-Bots (`Nightbot`, `StreamElements`, …) und spielt eigene Sounds (`sounds/*.mp3|wav|ogg`) sowie eingebaute WebAudio-Effekte direkt im OBS-Overlay ab.
- **Heat (`heat.j38.net`) & KI-Malen auf dem Stream-Screen (`overlay_server.py`, `heat_client.py`):**
  - Lokale OBS Browser-Source (`http://127.0.0.1:8780/overlay`, transparent).
  - Zuschauer lassen den Bot per `!mal <Motiv>` oder `@PandaBot mal einen Panda oben rechts` live Strich für Strich zeichnen (strikt validiertes JSON-Vektor-Schema, kein XSS + charmante Fallback-Kunstwerke).
  - Heat-Klicks zeigen Pfoten/Ripples/Sparkles auf dem Overlay und erlauben **Klick-Ziel-Malen** (*Zuschauer klickt im Stream + schreibt „@PandaBot mal genau da eine Krone hin“*).

---

## Schnellstart

### 1. Installation
```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
pip install -r requirements-gui.txt
```

### 2. `.env` konfigurieren
Kopiere `.env.example` zu `.env` und trage deine Twitch-App-Daten (`TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET`, `TWITCH_BOT_ID`, `TWITCH_OWNER_ID`) sowie optional deine API-Keys ein.

### 3. Einmalige Twitch-OAuth (keine Mod-/Adminrechte für den Bot!)
1. `python pandabot.py` starten (öffnet kurz Port `4343`).
2. **Inkognito als Bot-Account:** `http://localhost:4343/oauth?scopes=user:read:chat%20user:write:chat%20user:bot&force_verify=true`
3. **Normal als Kanal-Account:** `http://localhost:4343/oauth?scopes=channel:bot&force_verify=true`

Bestehende `.tio.tokens.json`-Dateien aus v1 funktionieren direkt weiter – kein erneutes Login nötig!

### 4. Control Center starten
```bash
# Windows
start_gui.bat
# oder direkt
python pandabot_gui.py
```

### 5. OBS-Overlay & Heat einrichten (2 Minuten)
1. **OBS Studio:** Quelle hinzufügen → **Browser** → URL: `http://127.0.0.1:8780/overlay`, Breite `1920`, Höhe `1080`, Haken bei *„Audio über OBS steuern“* (für lokale/Synth-Sounds).
2. **Heat (optional):** Im Twitch Creator Dashboard die Erweiterung **Heat** aktivieren – DaWastehBot verbindet sich automatisch mit `wss://heat-api.j38.net/channel/<TWITCH_OWNER_ID>`.
3. Im GUI-Tab **Heat & OBS-Overlay** kannst du jederzeit (auch offline ohne Twitch!) den **Offline-Vorschau-Server** starten und Test-Zeichnungen, Heat-Klicks sowie Sounds ausprobieren.

---

## Projektstruktur

| Datei / Ordner | Zweck |
|----------------|-------|
| `pandabot.py` | Haupt-Bot (TwitchIO 3 EventSub Chat + Raids, LLM-Client, Queue, Idle) |
| `pandabot_gui.py` | 6-Tab Control Center (Dark/Light, AutoTuner GPU/Ctx/Thinking, Hot-Reload, Test-Chat, Overlay-Vorschau) |
| `autotuner_client.py` | Zero-Config AutoTuner Control API Client (GPU-Pinning, Kontext-Limit, GGUF-Template-Thinking-Erkennung) |
| `config.py` | Lädt `.env` / Umgebungsvariablen |
| `llm_profiles.py` | Lokale & Cloud-API-Profile, Modell-Listen-Parser, optionaler SSH-Tunnel |
| `security.py` | 4-stufige Prompt-Injection-, Memory-Poisoning- & Output-Firewall |
| `web_research.py` | Integrierte Zero-TOCTOU Web-Recherche & Open-Meteo Wetter (IP-Safe) |
| `persona.py` | Persönlichkeits-Presets (`persona.json`) & dynamischer System-Prompt |
| `conversation.py` | Follow-Up-Gesprächsfenster, Fragen-Bremse, persistenter Anti-Repeat-Speicher |
| `user_portfolio.py` | Lokale Zuschauer-Portfolios in `uservault/` inkl. manueller Streamer-Notizen |
| `streamer_knowledge.py` | Privates 2-Stufen-Streamer-RAG & OBS-Streamarchiv-Scanner (`uservault/`, gitignored) |
| `commands_engine.py` | Auto-Commands (`!git`), Raid-Automatik (`!so`), Sound-Alerts-Parser (`bot_rules.json`) |
| `overlay_server.py` | Lokaler OBS-Overlay-Server (`127.0.0.1:8780`) & KI-Vektor-Zeichen-Engine (inkl. Truncation-Recovery) |
| `overlay_static/` | HTML/CSS/JS für das transparente OBS-Canvas- & WebAudio-Overlay |
| `heat_client.py` | WebSocket-Client für die Heat-Twitch-Extension |
| `sounds/` | Ablageort für eigene `.mp3` / `.wav` / `.ogg` Soundeffekte |
| `tests/` | Pytest-Suite für alle Sicherheits-, Bot-, Portfolio-, Command- & Overlay-Module |

---

## Qualität & Tests

```bash
ruff check --target-version py311 .
ruff format --check .
mypy --python-version 3.11 --ignore-missing-imports *.py
pytest -q
fallow --no-cache --fail-on-issues
fallow security --no-cache
```
