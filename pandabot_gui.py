#!/usr/bin/env python3
"""DaWastehBot Control Center v2 (6-Tab GUI).

Plattformübergreifende (Windows/Linux/macOS) tkinter/sv-ttk GUI für:
1. Bot & Live-Log (Start/Stop, Live-Status, OBS-Overlay-Quickbar)
2. Persönlichkeit & Verhalten (5 Presets, Stil-Regler, Trocken-Test-Chat)
3. Commands, Raids & Sounds (!git, Raid !so @{user}, Sound Alerts, lokale Sounds)
4. Zuschauer-Portfolios (Durchsuchen, manuelle Streamer-Notizen, Reset)
5. Heat & OBS-Overlay (Offline-Preview-Server, KI-Malen, Heat-Effekte, Live-Tests)
6. API, Lokale KI & Recherche (reine API-/Lokal-Profile, Web-Recherche, SSH-Tunnel)
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import subprocess as sp

from autotuner_client import (
    AUTOTUNER_ACTIVE_MODEL_SENTINEL,
    CONTEXT_PRESET_TOKENS,
    CONTEXT_TARGETS,
    DEFAULT_CUSTOM_CTX,
    DEVICE_TARGETS,
    MAX_CUSTOM_CTX,
    MIN_CUSTOM_CTX,
    THINKING_LEVEL_LABELS,
    AutoTunerModel,
    AutoTunerRuntime,
    AutoTunerStatus,
    ThinkingCapabilities,
    detect_model_thinking_capabilities,
    discover_autotuner,
    fetch_models,
    fetch_runtimes,
    fetch_status,
    format_active_devices,
    format_sampling_summary,
    get_forced_context,
    get_forced_device,
    get_forced_thinking,
    set_forced_context,
    set_forced_device,
    set_forced_thinking,
    stop_model,
    switch_model,
    try_parse_context_tokens,
)
from commands_engine import (
    CommandRule,
    RulesStore,
    list_available_sounds,
)
from llm_profiles import (
    DEFAULT_CONTROL_PATH,
    LOCAL_PROVIDER_IDS,
    PROVIDERS,
    TRANSPORT_ANTHROPIC_NATIVE,
    TRANSPORT_AUTOTUNER,
    TRANSPORT_GOOGLE_NATIVE,
    LLMProfile,
    ProfileStore,
    SSHTunnelConfig,
    build_models_request,
    build_ssh_tunnel_command,
    normalize_model_id,
    parse_models_for_transport,
    write_control_file,
)
from overlay_server import OverlayServer
from persona import (
    PERSONA_PRESETS,
    PersonaConfig,
    PersonaStore,
    apply_preset,
    build_persona_system_prompt,
)
from security import sanitize_chat_output
from streamer_knowledge import StreamerKnowledgeStore
from user_portfolio import UserPortfolioStore
from web_research import ALLOWED_SOURCES, get_research_engine

sv_ttk: Any
try:
    import sv_ttk  # type: ignore[import-not-found, no-redef]
except ModuleNotFoundError:
    sv_ttk = None

REPO_ROOT = Path(__file__).resolve().parent


def _config_root() -> Path:
    override = os.getenv("PANDABOT_CONFIG_DIR", "").strip()
    return Path(override) if override else REPO_ROOT


def find_bot_python(custom: str | None = None) -> str:
    if custom:
        p = Path(custom)
        if p.is_file():
            return str(p.resolve())
    for rel in (".venv/Scripts/python.exe", ".venv/bin/python"):
        candidate = REPO_ROOT / rel
        if candidate.is_file():
            return str(candidate)
    return sys.executable


# --------------------------------------------------------------------------- #
#  Scrollbarer Container für hohe Formulare (kein Clipping!)
# --------------------------------------------------------------------------- #


class ScrollableFrame(ttk.Frame):
    """Vertikal scrollbarer Frame mit sauberem Dark/Light-Canvas-Hintergrund."""

    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent)
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0)
        self.scrollbar = ttk.Scrollbar(self, orient=tk.VERTICAL, command=self.canvas.yview)
        self.inner = ttk.Frame(self.canvas)
        self._window_id = self.canvas.create_window((0, 0), window=self.inner, anchor=tk.NW)
        self.canvas.configure(yscrollcommand=self.scrollbar.set)

        self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self.inner.bind("<Configure>", self._on_inner_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.canvas.bind("<Enter>", self._bind_wheel)
        self.canvas.bind("<Leave>", self._unbind_wheel)

    def _on_inner_configure(self, _event: object) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event: tk.Event[tk.Canvas]) -> None:
        self.canvas.itemconfigure(self._window_id, width=event.width)

    def _on_mousewheel(self, event: tk.Event[tk.Misc]) -> None:
        delta = -1 if event.delta > 0 else 1
        self.canvas.yview_scroll(delta, "units")

    def _bind_wheel(self, _event: object) -> None:
        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel)

    def _unbind_wheel(self, _event: object) -> None:
        self.canvas.unbind_all("<MouseWheel>")

    def set_bg(self, bg: str) -> None:
        self.canvas.configure(bg=bg)


# --------------------------------------------------------------------------- #
#  Offline Preview-Overlay-Thread (ermöglicht OBS-/Browser-Tests ohne Twitch!)
# --------------------------------------------------------------------------- #


class _OverlayPreviewHost:
    """Startet bei Bedarf einen lokalen OverlayServer in einem Hintergrund-Loop."""

    def __init__(self, sounds_dir: Path) -> None:
        self.sounds_dir = sounds_dir
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._server: OverlayServer | None = None
        self.port: int = 8780
        self.running = False

    def start(self, port: int) -> tuple[bool, str]:
        if self.running:
            return True, f"http://127.0.0.1:{self.port}/overlay"
        self.port = port
        ready = threading.Event()
        err_holder: list[str] = []

        def _worker() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            srv = OverlayServer(host="127.0.0.1", port=port, sounds_dir=self.sounds_dir)
            self._server = srv
            try:
                loop.run_until_complete(srv.start())
                self.running = True
                ready.set()
                loop.run_forever()
            except Exception as exc:  # noqa: BLE001
                err_holder.append(str(exc))
                ready.set()
            finally:
                try:
                    loop.run_until_complete(srv.stop())
                except Exception:  # noqa: BLE001
                    pass
                self.running = False
                loop.close()

        self._thread = threading.Thread(target=_worker, name="overlay-preview", daemon=True)
        self._thread.start()
        ready.wait(timeout=4.0)
        if err_holder:
            return False, err_holder[0]
        return self.running, f"http://127.0.0.1:{port}/overlay"

    def stop(self) -> None:
        if self._loop and self.running:
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self.running = False


# --------------------------------------------------------------------------- #
#  Haupt-GUI
# --------------------------------------------------------------------------- #


class PandaBotGUI:
    """DaWastehBot Control Center (6 Tabs, Dark/Light, Live-Hot-Reload)."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("DaWastehBot Control Center")
        self.root.geometry("1180x820")
        self.root.minsize(980, 700)
        self._dark_mode = True
        self._configure_theme()

        cfg_root = _config_root()
        self.profiles_path = cfg_root / "llm_profiles.json"
        self.control_path = (
            cfg_root / ".pandabot_llm_control.json"
            if cfg_root != REPO_ROOT
            else REPO_ROOT / str(DEFAULT_CONTROL_PATH.name)
        )
        self.persona_store = PersonaStore(cfg_root / "persona.json")
        self.rules_store = RulesStore(cfg_root / "bot_rules.json")
        self.portfolio_store = UserPortfolioStore(cfg_root / "uservault")
        self.streamer_knowledge = StreamerKnowledgeStore(
            cfg_root / "uservault",
            archive_dir=os.getenv("OBS_ARCHIVE_DIR", ""),
        )
        self.sounds_dir = cfg_root / "sounds"
        self.store = ProfileStore.load(self.profiles_path)

        self._bot_proc: sp.Popen[str] | None = None
        self._bot_running = False
        self._ssh_proc: sp.Popen[str] | None = None
        self._custom_python: str | None = None
        self._preview_overlay = _OverlayPreviewHost(self.sounds_dir)

        self._scrollables: list[ScrollableFrame] = []
        self._native_texts: list[tk.Text] = []
        self._native_listboxes: list[tk.Listbox] = []
        self._selected_rule_idx: int | None = None
        self._selected_portfolio_uid: str | None = None
        self._at_models_cache: list[AutoTunerModel] = []
        self._at_runtimes_cache: list[AutoTunerRuntime] = []
        self._at_last_status: AutoTunerStatus = AutoTunerStatus()
        self._ui_queue: queue.Queue[tuple[Callable[..., Any], tuple[Any, ...]]] = queue.Queue()
        self._closing = False

        self._build_ui()
        self._refresh_profile_list()
        self._load_persona_to_ui()
        self._load_rules_to_ui()
        self._refresh_portfolios_list()
        self._load_streamer_knowledge_to_ui()
        self._refresh_autotuner_threaded()
        self.root.after(40, self._poll_ui_queue)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _ui_call(self, fn: Callable[..., Any], *args: Any) -> None:
        """Thread-sichere Übergabe von UI-Updates an den Tk-Hauptthread."""
        if not self._closing:
            self._ui_queue.put((fn, args))

    def _poll_ui_queue(self) -> None:
        """Verarbeitet aus Worker-Threads eingereihte UI-Callbacks im Hauptthread."""
        if self._closing:
            return
        while True:
            try:
                fn, args = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn(*args)
            except tk.TclError:
                return
        if not self._closing:
            self.root.after(40, self._poll_ui_queue)

    # ----- Theme & Styling ------------------------------------------------- #

    def _configure_theme(self) -> None:
        if sv_ttk is not None:
            sv_ttk.set_theme("dark")
        else:
            style = ttk.Style(self.root)
            style.theme_use("clam")
            style.configure("TButton", padding=(10, 6))
            style.configure("TNotebook.Tab", padding=(12, 7))
        style = ttk.Style(self.root)
        style.configure("Header.TLabel", font=("Segoe UI", 16, "bold"))
        style.configure("Subheader.TLabel", font=("Segoe UI", 9))
        style.configure("Section.TLabelframe", padding=10)
        style.configure("Section.TLabelframe.Label", font=("Segoe UI", 10, "bold"))
        style.configure("Badge.TLabel", font=("Segoe UI", 9, "bold"))

    def _toggle_theme(self) -> None:
        self._dark_mode = not self._dark_mode
        if sv_ttk is not None:
            sv_ttk.set_theme("dark" if self._dark_mode else "light")
        self._apply_native_widget_colors()

    def _apply_native_widget_colors(self) -> None:
        if self._dark_mode:
            bg, field, fg, select, border = "#1c1c1c", "#26282e", "#f2f3f5", "#0067c0", "#3a3d46"
        else:
            bg, field, fg, select, border = "#fafafa", "#ffffff", "#1a1c1e", "#005fb8", "#cfd4dc"
        self.root.configure(bg=bg)
        self.root.option_add("*TCombobox*Listbox.background", field)
        self.root.option_add("*TCombobox*Listbox.foreground", fg)
        self.root.option_add("*TCombobox*Listbox.selectBackground", select)
        self.root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        for sf in self._scrollables:
            sf.set_bg(bg)
        for lb in self._native_listboxes:
            lb.configure(
                bg=field,
                fg=fg,
                selectbackground=select,
                selectforeground="#ffffff",
                relief=tk.FLAT,
                highlightthickness=1,
                highlightbackground=border,
                highlightcolor=select,
            )
        for txt in self._native_texts:
            txt.configure(
                bg=field,
                fg=fg,
                insertbackground=fg,
                selectbackground=select,
                selectforeground="#ffffff",
                relief=tk.FLAT,
                highlightthickness=1,
                highlightbackground=border,
                highlightcolor=select,
            )
        if hasattr(self, "_at_think_pills_frame"):
            self._render_at_think_pills()

    # ----- UI Aufbau ------------------------------------------------------- #

    def _build_ui(self) -> None:
        header = ttk.Frame(self.root, padding=(16, 10, 16, 4))
        header.pack(fill=tk.X)

        left_hdr = ttk.Frame(header)
        left_hdr.pack(side=tk.LEFT)
        ttk.Label(left_hdr, text="DaWastehBot Control Center", style="Header.TLabel").pack(
            anchor=tk.W
        )
        ttk.Label(
            left_hdr,
            text="Lokale KI & APIs · Persönlichkeit · Zuschauer-Portfolios · Auto-Commands · Heat & OBS-Overlay",
            style="Subheader.TLabel",
        ).pack(anchor=tk.W)

        right_hdr = ttk.Frame(header)
        right_hdr.pack(side=tk.RIGHT)
        self._theme_btn = ttk.Button(right_hdr, text="Hell / Dunkel", command=self._toggle_theme)
        self._theme_btn.pack(side=tk.RIGHT, padx=(8, 0))

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=14, pady=(6, 6))

        self._build_bot_tab()
        self._build_persona_tab()
        self._build_commands_tab()
        self._build_portfolios_tab()
        self._build_overlay_tab()
        self._build_api_tab()

        self.status_var = tk.StringVar(value="Bereit – alle Änderungen wirken live ohne Neustart.")
        ttk.Label(self.root, textvariable=self.status_var, anchor=tk.W, padding=(14, 6)).pack(
            fill=tk.X, side=tk.BOTTOM
        )
        self._apply_native_widget_colors()

    # ----- Tab 1: Bot & Live-Log ------------------------------------------- #

    def _build_bot_tab(self) -> None:
        frame = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(frame, text="Bot & Live-Log")

        controls = ttk.LabelFrame(
            frame, text="Bot-Steuerung & Live-Status", style="Section.TLabelframe"
        )
        controls.pack(fill=tk.X, pady=(0, 8))

        row1 = ttk.Frame(controls)
        row1.pack(fill=tk.X)
        self._bot_start_btn = ttk.Button(
            row1, text="Bot starten", command=self._start_bot, style="Accent.TButton"
        )
        self._bot_start_btn.pack(side=tk.LEFT, padx=(0, 6))
        self._bot_stop_btn = ttk.Button(
            row1, text="Bot stoppen", command=self._stop_bot, state=tk.DISABLED
        )
        self._bot_stop_btn.pack(side=tk.LEFT, padx=(0, 12))
        self._bot_status_var = tk.StringVar(value="Bot: gestoppt")
        ttk.Label(row1, textvariable=self._bot_status_var, style="Badge.TLabel").pack(side=tk.LEFT)

        self._active_llm_var = tk.StringVar(value="Aktives LLM: —")
        ttk.Label(row1, textvariable=self._active_llm_var).pack(side=tk.RIGHT)

        row2 = ttk.Frame(controls)
        row2.pack(fill=tk.X, pady=(8, 0))
        self._overlay_url_var = tk.StringVar(
            value=f"http://127.0.0.1:{self.rules_store.config.overlay.overlay_port}/overlay"
        )
        ttk.Label(row2, text="OBS Browser-Source URL:").pack(side=tk.LEFT)
        ttk.Entry(row2, textvariable=self._overlay_url_var, state="readonly", width=36).pack(
            side=tk.LEFT, padx=8
        )
        ttk.Button(row2, text="URL kopieren", command=self._copy_overlay_url).pack(
            side=tk.LEFT, padx=3
        )
        ttk.Button(row2, text="Im Browser öffnen", command=self._open_overlay_browser).pack(
            side=tk.LEFT, padx=3
        )
        ttk.Button(row2, text="Overlay leeren", command=self._clear_overlay_action).pack(
            side=tk.LEFT, padx=3
        )

        log_hdr = ttk.Frame(frame)
        log_hdr.pack(fill=tk.X, pady=(4, 2))
        ttk.Label(log_hdr, text="Live-Logs (stdout / stderr):").pack(side=tk.LEFT)
        ttk.Button(log_hdr, text="Log leeren", command=self._clear_log).pack(side=tk.RIGHT)

        log_wrap = ttk.Frame(frame)
        log_wrap.pack(fill=tk.BOTH, expand=True)
        self._log_text = tk.Text(log_wrap, state=tk.DISABLED, wrap=tk.WORD, font=("Consolas", 9))
        log_scroll = ttk.Scrollbar(log_wrap, orient=tk.VERTICAL, command=self._log_text.yview)
        self._log_text.configure(yscrollcommand=log_scroll.set)
        self._log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        log_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._native_texts.append(self._log_text)

    # ----- Tab 2: Persönlichkeit & Verhalten (+ Trocken-Test) -------------- #

    def _build_persona_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(tab, text="Persönlichkeit")

        paned = ttk.PanedWindow(tab, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True)

        left_col = ttk.Frame(paned)
        paned.add(left_col, weight=3)
        left_sf = ScrollableFrame(left_col)
        left_sf.pack(fill=tk.BOTH, expand=True)
        self._scrollables.append(left_sf)
        form = left_sf.inner

        # Preset-Zeile
        preset_box = ttk.LabelFrame(
            form, text="Persönlichkeits-Vorlage", style="Section.TLabelframe"
        )
        preset_box.pack(fill=tk.X, padx=4, pady=(0, 8))
        prow = ttk.Frame(preset_box)
        prow.pack(fill=tk.X)
        self._preset_var = tk.StringVar()
        preset_labels = [f"{pid}  ({label})" for pid, (label, _) in PERSONA_PRESETS.items()]
        self._preset_combo = ttk.Combobox(
            prow, textvariable=self._preset_var, values=preset_labels, state="readonly", width=22
        )
        self._preset_combo.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        ttk.Button(prow, text="Anwenden", command=self._apply_selected_preset).pack(side=tk.LEFT)

        # Grunddaten & Regler
        core_box = ttk.LabelFrame(
            form, text="Stil, Gesprächsfluss & Verhalten", style="Section.TLabelframe"
        )
        core_box.pack(fill=tk.X, padx=4, pady=(0, 8))

        self._humor_var = tk.IntVar(value=70)
        self._persona_vars: dict[str, tk.Variable] = {
            "bot_name": tk.StringVar(),
            "extra_nicknames": tk.StringVar(),
            "dialect_style": tk.StringVar(),
            "humor_level": self._humor_var,
            "verbosity": tk.StringVar(value="normal"),
            "question_tendency": tk.StringVar(value="selten"),
            "engagement_mode": tk.StringVar(value="follow_up"),
            "follow_up_window_s": tk.StringVar(value="75"),
            "idle_threshold_s": tk.StringVar(value="900"),
        }

        def add_row(parent: tk.Misc, label: str, widget_fn: Any) -> None:
            r = ttk.Frame(parent)
            r.pack(fill=tk.X, pady=3)
            ttk.Label(r, text=label, width=22).pack(side=tk.LEFT)
            widget_fn(r)

        add_row(
            core_box,
            "Bot-Name:",
            lambda r: ttk.Entry(r, textvariable=self._persona_vars["bot_name"]).pack(
                side=tk.LEFT, fill=tk.X, expand=True
            ),
        )
        add_row(
            core_box,
            "Spitznamen (Komma):",
            lambda r: ttk.Entry(r, textvariable=self._persona_vars["extra_nicknames"]).pack(
                side=tk.LEFT, fill=tk.X, expand=True
            ),
        )
        add_row(
            core_box,
            "Dialekt / Sprachstil:",
            lambda r: ttk.Combobox(
                r,
                textvariable=self._persona_vars["dialect_style"],
                values=[
                    "Leicht Bayrisch & Locker",
                    "Hochdeutsch Locker",
                    "Hochdeutsch / Tech-Denglisch",
                    "Locker & Frech (Gaming-Slang)",
                    "Hochdeutsch Warm & Entspannt",
                ],
            ).pack(side=tk.LEFT, fill=tk.X, expand=True),
        )

        humor_row = ttk.Frame(core_box)
        humor_row.pack(fill=tk.X, pady=3)
        ttk.Label(humor_row, text="Humor & Frechheit:", width=22).pack(side=tk.LEFT)
        self._humor_val_lbl = ttk.Label(humor_row, text="70%", width=5)
        scale = ttk.Scale(
            humor_row,
            from_=0,
            to=100,
            variable=self._humor_var,
            command=lambda v: self._humor_val_lbl.config(text=f"{int(float(v))}%"),
        )
        scale.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self._humor_val_lbl.pack(side=tk.LEFT)

        add_row(
            core_box,
            "Antwortlänge:",
            lambda r: ttk.Combobox(
                r,
                textvariable=self._persona_vars["verbosity"],
                values=["kurz", "normal", "ausfuehrlich"],
                state="readonly",
            ).pack(side=tk.LEFT, fill=tk.X, expand=True),
        )
        add_row(
            core_box,
            "Gegenfragen-Bremse:",
            lambda r: ttk.Combobox(
                r,
                textvariable=self._persona_vars["question_tendency"],
                values=["nie", "selten", "normal"],
                state="readonly",
            ).pack(side=tk.LEFT, fill=tk.X, expand=True),
        )
        add_row(
            core_box,
            "Gesprächs-Modus:",
            lambda r: ttk.Combobox(
                r,
                textvariable=self._persona_vars["engagement_mode"],
                values=["mentions_only", "follow_up", "proactive"],
                state="readonly",
            ).pack(side=tk.LEFT, fill=tk.X, expand=True),
        )
        timers_row = ttk.Frame(core_box)
        timers_row.pack(fill=tk.X, pady=3)
        ttk.Label(timers_row, text="Gesprächsfenster (s):", width=22).pack(side=tk.LEFT)
        ttk.Entry(timers_row, textvariable=self._persona_vars["follow_up_window_s"], width=8).pack(
            side=tk.LEFT, padx=(0, 14)
        )
        ttk.Label(timers_row, text="Idle-Schwelle (s):").pack(side=tk.LEFT, padx=(0, 6))
        ttk.Entry(timers_row, textvariable=self._persona_vars["idle_threshold_s"], width=8).pack(
            side=tk.LEFT
        )

        # Freitextfelder
        text_box = ttk.LabelFrame(
            form, text="Rolle, Stream-Fakten & Regeln", style="Section.TLabelframe"
        )
        text_box.pack(fill=tk.X, padx=4, pady=(0, 8))

        ttk.Label(text_box, text="Rolle / Charakter:").pack(anchor=tk.W)
        self._role_text = tk.Text(text_box, height=2, wrap=tk.WORD, font=("Segoe UI", 9))
        self._role_text.pack(fill=tk.X, pady=(2, 5))
        self._native_texts.append(self._role_text)

        ttk.Label(text_box, text="Wissen über deinen Stream / Projekte:").pack(anchor=tk.W)
        self._facts_text = tk.Text(text_box, height=2, wrap=tk.WORD, font=("Segoe UI", 9))
        self._facts_text.pack(fill=tk.X, pady=(2, 5))
        self._native_texts.append(self._facts_text)

        ttk.Label(text_box, text="Zusätzliche Do's & Don'ts / Tabu-Themen:").pack(anchor=tk.W)
        self._rules_text = tk.Text(text_box, height=2, wrap=tk.WORD, font=("Segoe UI", 9))
        self._rules_text.pack(fill=tk.X, pady=(2, 4))
        self._native_texts.append(self._rules_text)

        save_bar = ttk.Frame(left_col, padding=(4, 6, 4, 2))
        save_bar.pack(fill=tk.X, side=tk.BOTTOM)
        ttk.Button(
            save_bar,
            text="Persönlichkeit speichern & live aktivieren",
            command=self._save_persona_from_ui,
            style="Accent.TButton",
        ).pack(side=tk.LEFT)

        # Rechte Seite: Trocken-Test-Chat
        right = ttk.LabelFrame(
            paned, text="Trocken-Test-Chat (ohne Twitch)", style="Section.TLabelframe"
        )
        paned.add(right, weight=2)

        ttk.Label(
            right,
            text="Teste hier deine eingestellte Persönlichkeit direkt gegen das aktive LLM-Profil:",
            wraplength=360,
        ).pack(anchor=tk.W, pady=(0, 6))

        self._sandbox_chat = tk.Text(right, state=tk.DISABLED, wrap=tk.WORD, font=("Segoe UI", 9))
        self._sandbox_chat.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        self._native_texts.append(self._sandbox_chat)

        srow = ttk.Frame(right)
        srow.pack(fill=tk.X)
        self._sandbox_input = tk.StringVar(value="Servus, was geht heute ab?")
        entry = ttk.Entry(srow, textvariable=self._sandbox_input)
        entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        entry.bind("<Return>", lambda _e: self._run_sandbox_chat())
        ttk.Button(
            srow, text="Testen", command=self._run_sandbox_chat, style="Accent.TButton"
        ).pack(side=tk.LEFT)

    # ----- Tab 3: Commands, Raids & Sounds --------------------------------- #

    def _build_commands_tab(self) -> None:
        sf = ScrollableFrame(self.notebook)
        self._scrollables.append(sf)
        self.notebook.add(sf, text="Commands, Raids & Sounds")
        body = sf.inner
        body.configure(padding=10)

        # Raid Box
        raid_box = ttk.LabelFrame(
            body,
            text="Raid-Automatik (nur !-Commands – /shoutout bleibt manuell)",
            style="Section.TLabelframe",
        )
        raid_box.pack(fill=tk.X, pady=(0, 8))

        self._raid_vars: dict[str, tk.Variable] = {
            "enabled": tk.BooleanVar(value=True),
            "min_viewers": tk.StringVar(value="1"),
            "commands": tk.StringVar(value="!so @{user}"),
            "ai_greeting": tk.BooleanVar(value=True),
            "overlay_banner": tk.BooleanVar(value=True),
            "overlay_sound": tk.StringVar(value="synth:raid_fanfare"),
        }

        r1 = ttk.Frame(raid_box)
        r1.pack(fill=tk.X, pady=2)
        ttk.Checkbutton(r1, text="Raid-Automatik aktiv", variable=self._raid_vars["enabled"]).pack(
            side=tk.LEFT, padx=(0, 14)
        )
        ttk.Label(r1, text="Min. Viewer:").pack(side=tk.LEFT)
        ttk.Entry(r1, textvariable=self._raid_vars["min_viewers"], width=6).pack(
            side=tk.LEFT, padx=(4, 14)
        )
        ttk.Checkbutton(
            r1, text="KI-Begrüßung im Chat", variable=self._raid_vars["ai_greeting"]
        ).pack(side=tk.LEFT, padx=(0, 14))
        ttk.Checkbutton(
            r1, text="OBS-Overlay Raid-Banner", variable=self._raid_vars["overlay_banner"]
        ).pack(side=tk.LEFT)

        r2 = ttk.Frame(raid_box)
        r2.pack(fill=tk.X, pady=4)
        ttk.Label(r2, text="!-Commands (Komma):", width=20).pack(side=tk.LEFT)
        ttk.Entry(r2, textvariable=self._raid_vars["commands"], width=32).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10)
        )
        ttk.Label(r2, text="Raid-Sound:").pack(side=tk.LEFT)
        self._raid_sound_combo = ttk.Combobox(
            r2,
            textvariable=self._raid_vars["overlay_sound"],
            values=list_available_sounds(self.sounds_dir),
            width=22,
        )
        self._raid_sound_combo.pack(side=tk.LEFT, padx=(4, 8))
        ttk.Button(r2, text="Raid im Overlay testen", command=self._test_raid_overlay).pack(
            side=tk.LEFT
        )

        # Auto-Commands Box
        cmd_box = ttk.LabelFrame(
            body,
            text="Einstellbare Auto-Commands (z. B. Git-Frage → !git)",
            style="Section.TLabelframe",
        )
        cmd_box.pack(fill=tk.X, pady=(0, 8))

        cmd_split = ttk.Frame(cmd_box)
        cmd_split.pack(fill=tk.X)

        cleft = ttk.Frame(cmd_split, width=280)
        cleft.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))
        cleft.pack_propagate(False)
        self._rules_listbox = tk.Listbox(cleft, height=11)
        self._rules_listbox.pack(fill=tk.BOTH, expand=True)
        self._rules_listbox.bind("<<ListboxSelect>>", self._on_rule_select)
        self._native_listboxes.append(self._rules_listbox)

        cbtns = ttk.Frame(cleft)
        cbtns.pack(fill=tk.X, pady=(4, 0))
        ttk.Button(cbtns, text="Neue Regel", command=self._new_rule).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 3)
        )
        ttk.Button(cbtns, text="Löschen", command=self._delete_rule).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(3, 0)
        )

        cright = ttk.Frame(cmd_split)
        cright.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self._rule_vars: dict[str, tk.Variable] = {
            "id": tk.StringVar(),
            "name": tk.StringVar(),
            "command": tk.StringVar(),
            "enabled": tk.BooleanVar(value=True),
            "keywords": tk.StringVar(),
            "context_clues": tk.StringVar(),
            "require_context_clue": tk.BooleanVar(value=True),
            "ai_callable": tk.BooleanVar(value=True),
            "ai_description": tk.StringVar(),
            "also_ai_reply": tk.BooleanVar(value=False),
            "cooldown_global_s": tk.StringVar(value="45"),
            "cooldown_user_s": tk.StringVar(value="120"),
            "overlay_sound": tk.StringVar(value=""),
        }

        def rule_row(label: str, key: str, width: int = 40) -> None:
            rw = ttk.Frame(cright)
            rw.pack(fill=tk.X, pady=2)
            ttk.Label(rw, text=label, width=20).pack(side=tk.LEFT)
            ttk.Entry(rw, textvariable=self._rule_vars[key], width=width).pack(
                side=tk.LEFT, fill=tk.X, expand=True
            )

        rule_row("Name:", "name")
        id_cmd = ttk.Frame(cright)
        id_cmd.pack(fill=tk.X, pady=2)
        ttk.Label(id_cmd, text="ID & Chat-Command:", width=20).pack(side=tk.LEFT)
        ttk.Entry(id_cmd, textvariable=self._rule_vars["id"], width=12).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Entry(id_cmd, textvariable=self._rule_vars["command"], width=18).pack(
            side=tk.LEFT, padx=(0, 10)
        )
        ttk.Checkbutton(id_cmd, text="Regel aktiv", variable=self._rule_vars["enabled"]).pack(
            side=tk.LEFT
        )

        rule_row("Keywords (Komma):", "keywords")
        rule_row("Kontext-Wörter:", "context_clues")
        rule_row("KI-Intent-Hinweis:", "ai_description")

        rflags = ttk.Frame(cright)
        rflags.pack(fill=tk.X, pady=3)
        ttk.Checkbutton(
            rflags, text="Kontext-Wort nötig", variable=self._rule_vars["require_context_clue"]
        ).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Checkbutton(
            rflags, text="Auch per KI-Intent", variable=self._rule_vars["ai_callable"]
        ).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Checkbutton(
            rflags, text="Zusätzlich KI-Antwort", variable=self._rule_vars["also_ai_reply"]
        ).pack(side=tk.LEFT)

        rcd = ttk.Frame(cright)
        rcd.pack(fill=tk.X, pady=3)
        ttk.Label(rcd, text="Cooldown Global/User (s):", width=20).pack(side=tk.LEFT)
        ttk.Entry(rcd, textvariable=self._rule_vars["cooldown_global_s"], width=6).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Entry(rcd, textvariable=self._rule_vars["cooldown_user_s"], width=6).pack(
            side=tk.LEFT, padx=(0, 12)
        )
        ttk.Label(rcd, text="Sound:").pack(side=tk.LEFT)
        self._rule_sound_combo = ttk.Combobox(
            rcd,
            textvariable=self._rule_vars["overlay_sound"],
            values=list_available_sounds(self.sounds_dir),
            width=18,
        )
        self._rule_sound_combo.pack(side=tk.LEFT, padx=(4, 8))
        ttk.Button(rcd, text="Regel übernehmen", command=self._apply_rule_edits).pack(side=tk.RIGHT)

        # Sound Alerts & Fremd-Bots Box
        addon_box = ttk.LabelFrame(
            body, text="Sound Alerts, Fremd-Bots & Lokales Soundboard", style="Section.TLabelframe"
        )
        addon_box.pack(fill=tk.X, pady=(0, 8))

        self._addon_vars: dict[str, tk.Variable] = {
            "sound_alerts_enabled": tk.BooleanVar(value=True),
            "sound_alerts_react_chance": tk.StringVar(value="65"),
            "sound_alerts_cooldown_s": tk.StringVar(value="60"),
            "ignored_bots": tk.StringVar(
                value="nightbot, streamelements, moobot, fossabot, streamlabs"
            ),
            "test_sound": tk.StringVar(value="synth:chime"),
        }

        a1 = ttk.Frame(addon_box)
        a1.pack(fill=tk.X, pady=2)
        ttk.Checkbutton(
            a1,
            text="Auf Sound-Alerts-Chatmeldungen reagieren",
            variable=self._addon_vars["sound_alerts_enabled"],
        ).pack(side=tk.LEFT, padx=(0, 14))
        ttk.Label(a1, text="Chance (%):").pack(side=tk.LEFT)
        ttk.Entry(a1, textvariable=self._addon_vars["sound_alerts_react_chance"], width=5).pack(
            side=tk.LEFT, padx=(4, 12)
        )
        ttk.Label(a1, text="Cooldown (s):").pack(side=tk.LEFT)
        ttk.Entry(a1, textvariable=self._addon_vars["sound_alerts_cooldown_s"], width=6).pack(
            side=tk.LEFT, padx=4
        )

        a2 = ttk.Frame(addon_box)
        a2.pack(fill=tk.X, pady=4)
        ttk.Label(a2, text="Ignorierte Fremd-Bots:", width=20).pack(side=tk.LEFT)
        ttk.Entry(a2, textvariable=self._addon_vars["ignored_bots"]).pack(
            side=tk.LEFT, fill=tk.X, expand=True
        )

        a3 = ttk.Frame(addon_box)
        a3.pack(fill=tk.X, pady=4)
        ttk.Label(a3, text="Lokaler/Synth-Sound:", width=20).pack(side=tk.LEFT)
        self._test_sound_combo = ttk.Combobox(
            a3,
            textvariable=self._addon_vars["test_sound"],
            values=list_available_sounds(self.sounds_dir),
            width=26,
        )
        self._test_sound_combo.pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(a3, text="Sound im Overlay testen", command=self._test_sound_overlay).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(a3, text="sounds/-Ordner öffnen", command=self._open_sounds_folder).pack(
            side=tk.LEFT
        )

        ttk.Button(
            body,
            text="Alle Command-, Raid- & Sound-Regeln speichern & live aktivieren",
            command=self._save_rules_from_ui,
            style="Accent.TButton",
        ).pack(anchor=tk.W, pady=(4, 8))

    # ----- Tab 4: Portfolios & privates Streamer-RAG ----------------------- #

    def _build_portfolios_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(tab, text="Portfolios & Streamer-RAG")

        sub_nb = ttk.Notebook(tab)
        sub_nb.pack(fill=tk.BOTH, expand=True)
        self._portfolio_sub_nb = sub_nb

        # --- Sub-Tab 1: Privates Streamer-Wissen & OBS-Archiv (RAG) ---
        sk_tab = ttk.Frame(sub_nb, padding=8)
        sub_nb.add(sk_tab, text="Streamer-Wissen & OBS-Archiv (privat)")

        top_box = ttk.LabelFrame(
            sk_tab,
            text="Lokales OBS-Streamarchiv & Live-Tracking (nur lokal in uservault/, gitignored)",
            style="Section.TLabelframe",
        )
        top_box.pack(fill=tk.X, pady=(0, 8))

        self._sk_summary_var = tk.StringVar(value="OBS-Archiv: noch nicht synchronisiert.")
        ttk.Label(top_box, textvariable=self._sk_summary_var, style="Badge.TLabel").pack(
            anchor=tk.W, pady=(0, 4)
        )

        arow = ttk.Frame(top_box)
        arow.pack(fill=tk.X)
        ttk.Label(arow, text="OBS-Archiv-Ordner:").pack(side=tk.LEFT, padx=(0, 6))
        self._sk_archive_dir_var = tk.StringVar(
            value=self.streamer_knowledge.archive.archive_dir
            or self.streamer_knowledge.default_archive_dir
        )
        ttk.Entry(arow, textvariable=self._sk_archive_dir_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6)
        )
        ttk.Button(arow, text="…", width=3, command=self._browse_obs_archive_dir).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(
            arow,
            text="OBS-Archiv jetzt synchronisieren",
            command=self._sync_obs_archive_threaded,
            style="Accent.TButton",
        ).pack(side=tk.LEFT)

        sk_paned = ttk.PanedWindow(sk_tab, orient=tk.HORIZONTAL)
        sk_paned.pack(fill=tk.BOTH, expand=True)

        sk_left = ttk.Frame(sk_paned)
        sk_paned.add(sk_left, weight=3)

        prof_box = ttk.LabelFrame(
            sk_left,
            text="Über mich & Stream-Stil (geschützt – 1 Fakt pro Zeile)",
            style="Section.TLabelframe",
        )
        prof_box.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        self._sk_profile_text = tk.Text(prof_box, height=7, wrap=tk.WORD, font=("Segoe UI", 9))
        self._sk_profile_text.pack(fill=tk.BOTH, expand=True)
        self._native_texts.append(self._sk_profile_text)

        mile_box = ttk.LabelFrame(
            sk_left,
            text="Stream-Meilensteine & Besonderheiten (geschützt – 1 Fakt pro Zeile)",
            style="Section.TLabelframe",
        )
        mile_box.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        self._sk_milestones_text = tk.Text(mile_box, height=6, wrap=tk.WORD, font=("Segoe UI", 9))
        self._sk_milestones_text.pack(fill=tk.BOTH, expand=True)
        self._native_texts.append(self._sk_milestones_text)

        sk_btns = ttk.Frame(sk_left)
        sk_btns.pack(fill=tk.X)
        ttk.Button(
            sk_btns,
            text="Streamer-Wissen speichern (sofort live aktiv)",
            command=self._save_streamer_knowledge_from_ui,
            style="Accent.TButton",
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(sk_btns, text="Neu laden", command=self._load_streamer_knowledge_to_ui).pack(
            side=tk.LEFT
        )

        sk_right = ttk.Frame(sk_paned)
        sk_paned.add(sk_right, weight=2)

        hist_box = ttk.LabelFrame(
            sk_right,
            text="Ausgewertete Stream-Historie (Archiv + Live-Tracking)",
            style="Section.TLabelframe",
        )
        hist_box.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        self._sk_archive_text = tk.Text(
            hist_box, height=10, state=tk.DISABLED, wrap=tk.WORD, font=("Consolas", 9)
        )
        self._sk_archive_text.pack(fill=tk.BOTH, expand=True)
        self._native_texts.append(self._sk_archive_text)

        auto_sk_box = ttk.LabelFrame(
            sk_right,
            text="Vom Bot automatisch weitergeschriebene Fakten (nur vom Streamer gelernt)",
            style="Section.TLabelframe",
        )
        auto_sk_box.pack(fill=tk.BOTH, expand=True)
        self._sk_auto_text = tk.Text(auto_sk_box, height=6, wrap=tk.WORD, font=("Segoe UI", 9))
        self._sk_auto_text.pack(fill=tk.BOTH, expand=True)
        self._native_texts.append(self._sk_auto_text)

        # --- Sub-Tab 2: Zuschauer-Portfolios (uservault) ---
        view_tab = ttk.Frame(sub_nb, padding=8)
        sub_nb.add(view_tab, text="Zuschauer-Portfolios (uservault)")

        left = ttk.Frame(view_tab, width=300)
        left.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))
        left.pack_propagate(False)

        srow = ttk.Frame(left)
        srow.pack(fill=tk.X, pady=(0, 6))
        self._portfolio_search_var = tk.StringVar()
        self._portfolio_search_var.trace_add("write", lambda *_a: self._refresh_portfolios_list())
        ttk.Entry(srow, textvariable=self._portfolio_search_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6)
        )
        ttk.Button(srow, text="Neu laden", command=self._refresh_portfolios_list).pack(side=tk.LEFT)

        self._portfolio_listbox = tk.Listbox(left)
        self._portfolio_listbox.pack(fill=tk.BOTH, expand=True)
        self._portfolio_listbox.bind("<<ListboxSelect>>", self._on_portfolio_select)
        self._native_listboxes.append(self._portfolio_listbox)

        right = ttk.Frame(view_tab)
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self._portfolio_meta_var = tk.StringVar(
            value="Wähle links einen Zuschauer aus uservault/ aus, um sein Portfolio anzusehen oder Streamer-Notizen zu ergänzen."
        )
        meta_box = ttk.LabelFrame(right, text="Zuschauer-Steckbrief", style="Section.TLabelframe")
        meta_box.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(
            meta_box, textvariable=self._portfolio_meta_var, justify=tk.LEFT, wraplength=720
        ).pack(anchor=tk.W)

        man_box = ttk.LabelFrame(
            right,
            text="Manuelle Streamer-Notizen (geschützt – Auto-Summary überschreibt diese nie)",
            style="Section.TLabelframe",
        )
        man_box.pack(fill=tk.BOTH, expand=True, pady=(0, 8))
        self._manual_notes_text = tk.Text(man_box, height=5, wrap=tk.WORD, font=("Segoe UI", 9))
        self._manual_notes_text.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        self._native_texts.append(self._manual_notes_text)
        mbtns = ttk.Frame(man_box)
        mbtns.pack(fill=tk.X)
        ttk.Button(
            mbtns,
            text="Streamer-Notizen speichern",
            command=self._save_portfolio_manual_notes,
            style="Accent.TButton",
        ).pack(side=tk.LEFT)
        ttk.Button(
            mbtns, text="Portfolio löschen/zurücksetzen", command=self._reset_selected_portfolio
        ).pack(side=tk.RIGHT)

        auto_box = ttk.LabelFrame(
            right, text="Automatisch gelernte Notizen (uservault)", style="Section.TLabelframe"
        )
        auto_box.pack(fill=tk.BOTH, expand=True)
        self._auto_notes_text = tk.Text(
            auto_box, height=7, state=tk.DISABLED, wrap=tk.WORD, font=("Segoe UI", 9)
        )
        self._auto_notes_text.pack(fill=tk.BOTH, expand=True)
        self._native_texts.append(self._auto_notes_text)

    # ----- Tab 5: Heat & OBS-Overlay --------------------------------------- #

    def _build_overlay_tab(self) -> None:
        sf = ScrollableFrame(self.notebook)
        self._scrollables.append(sf)
        self.notebook.add(sf, text="Heat & OBS-Overlay")
        body = sf.inner
        body.configure(padding=10)

        self._ov_vars: dict[str, tk.Variable] = {
            "overlay_enabled": tk.BooleanVar(value=True),
            "overlay_port": tk.StringVar(value="8780"),
            "drawing_enabled": tk.BooleanVar(value=True),
            "drawing_duration_s": tk.StringVar(value="25"),
            "drawing_cooldown_s": tk.StringVar(value="20"),
            "drawing_permission": tk.StringVar(value="everyone"),
            "drawing_sound": tk.StringVar(value="synth:magic"),
            "heat_enabled": tk.BooleanVar(value=True),
            "heat_click_effect": tk.StringVar(value="paw"),
            "heat_show_names": tk.BooleanVar(value=True),
            "heat_target_drawing": tk.BooleanVar(value=True),
            "test_draw_prompt": tk.StringVar(value="Panda mit Sonnenbrille"),
        }

        obs_box = ttk.LabelFrame(
            body, text="Lokaler OBS-Browser-Source-Server", style="Section.TLabelframe"
        )
        obs_box.pack(fill=tk.X, pady=(0, 8))
        o1 = ttk.Frame(obs_box)
        o1.pack(fill=tk.X, pady=2)
        ttk.Checkbutton(
            o1, text="OBS-Overlay im Bot aktivieren", variable=self._ov_vars["overlay_enabled"]
        ).pack(side=tk.LEFT, padx=(0, 14))
        ttk.Label(o1, text="Lokaler Port (127.0.0.1):").pack(side=tk.LEFT)
        ttk.Entry(o1, textvariable=self._ov_vars["overlay_port"], width=7).pack(
            side=tk.LEFT, padx=(4, 14)
        )
        self._preview_btn = ttk.Button(
            o1, text="Offline-Vorschau-Server starten", command=self._toggle_preview_overlay
        )
        self._preview_btn.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(o1, text="Im Browser öffnen", command=self._open_overlay_browser).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(o1, text="Screen leeren", command=self._clear_overlay_action).pack(side=tk.LEFT)

        ttk.Label(
            obs_box,
            text=(
                "OBS-Einrichtung: Quelle hinzufügen → Browser → URL 'http://127.0.0.1:8780/overlay' → "
                "1920×1080 → 'Audio über OBS steuern' anhaken (für Sounds). Transparenter Hintergrund ist automatisch aktiv."
            ),
            wraplength=920,
        ).pack(anchor=tk.W, pady=(6, 0))

        draw_box = ttk.LabelFrame(
            body,
            text="KI-Zeichnen auf dem Stream-Screen (!mal / '@Bot mal ...')",
            style="Section.TLabelframe",
        )
        draw_box.pack(fill=tk.X, pady=(0, 8))
        d1 = ttk.Frame(draw_box)
        d1.pack(fill=tk.X, pady=2)
        ttk.Checkbutton(d1, text="KI-Malen aktiv", variable=self._ov_vars["drawing_enabled"]).pack(
            side=tk.LEFT, padx=(0, 14)
        )
        ttk.Label(d1, text="Anzeigedauer (s):").pack(side=tk.LEFT)
        ttk.Entry(d1, textvariable=self._ov_vars["drawing_duration_s"], width=5).pack(
            side=tk.LEFT, padx=(4, 12)
        )
        ttk.Label(d1, text="Cooldown (s):").pack(side=tk.LEFT)
        ttk.Entry(d1, textvariable=self._ov_vars["drawing_cooldown_s"], width=5).pack(
            side=tk.LEFT, padx=(4, 12)
        )
        ttk.Label(d1, text="Wer darf:").pack(side=tk.LEFT)
        ttk.Combobox(
            d1,
            textvariable=self._ov_vars["drawing_permission"],
            values=["everyone", "vip_sub_mod", "mod_streamer"],
            state="readonly",
            width=15,
        ).pack(side=tk.LEFT, padx=(4, 12))
        ttk.Label(d1, text="Sound:").pack(side=tk.LEFT)
        self._draw_sound_combo = ttk.Combobox(
            d1,
            textvariable=self._ov_vars["drawing_sound"],
            values=list_available_sounds(self.sounds_dir),
            width=16,
        )
        self._draw_sound_combo.pack(side=tk.LEFT, padx=4)

        d2 = ttk.Frame(draw_box)
        d2.pack(fill=tk.X, pady=(8, 2))
        ttk.Label(d2, text="Live-Test-Motiv:").pack(side=tk.LEFT)
        ttk.Entry(d2, textvariable=self._ov_vars["test_draw_prompt"], width=36).pack(
            side=tk.LEFT, padx=8
        )
        ttk.Button(
            d2,
            text="Test-Zeichnung ans Overlay senden",
            command=self._test_draw_overlay,
            style="Accent.TButton",
        ).pack(side=tk.LEFT)

        heat_box = ttk.LabelFrame(
            body,
            text="Heat-Integration (https://heat.j38.net – Zuschauer-Klicks ohne Adminrechte)",
            style="Section.TLabelframe",
        )
        heat_box.pack(fill=tk.X, pady=(0, 8))
        h1 = ttk.Frame(heat_box)
        h1.pack(fill=tk.X, pady=2)
        ttk.Checkbutton(
            h1, text="Heat-WebSocket aktiv", variable=self._ov_vars["heat_enabled"]
        ).pack(side=tk.LEFT, padx=(0, 14))
        ttk.Label(h1, text="Klick-Effekt:").pack(side=tk.LEFT)
        ttk.Combobox(
            h1,
            textvariable=self._ov_vars["heat_click_effect"],
            values=["paw", "ripple", "sparkle", "splat", "off"],
            state="readonly",
            width=12,
        ).pack(side=tk.LEFT, padx=(4, 14))
        ttk.Checkbutton(
            h1, text="Zuschauer-Namen einblenden", variable=self._ov_vars["heat_show_names"]
        ).pack(side=tk.LEFT, padx=(0, 14))
        ttk.Checkbutton(
            h1,
            text="Klick-Ziel-Malen ('mal genau da hin')",
            variable=self._ov_vars["heat_target_drawing"],
        ).pack(side=tk.LEFT)

        h2 = ttk.Frame(heat_box)
        h2.pack(fill=tk.X, pady=(8, 2))
        ttk.Button(h2, text="Heat-Klick im Overlay testen", command=self._test_heat_overlay).pack(
            side=tk.LEFT
        )

        ttk.Button(
            body,
            text="Overlay- & Heat-Einstellungen speichern",
            command=self._save_rules_from_ui,
            style="Accent.TButton",
        ).pack(anchor=tk.W, pady=(4, 8))

    # ----- Tab 6: API, Lokale KI, Web-Recherche & SSH-Tunnel --------------- #

    def _build_api_tab(self) -> None:
        sf = ScrollableFrame(self.notebook)
        self._scrollables.append(sf)
        self.notebook.add(sf, text="API, Lokale KI & Recherche")
        body = sf.inner
        body.configure(padding=10)

        # AutoTuner Live-Steuerung (Zero-Config Auto-Discovery & Sampling-Sync)
        at_box = ttk.LabelFrame(
            body,
            text="AutoTuner Live-Steuerung (Lokale LLMs, Modellwechsel & Temp/Sampling-Sync)",
            style="Section.TLabelframe",
        )
        at_box.pack(fill=tk.X, pady=(0, 8))

        self._at_status_var = tk.StringVar(value="AutoTuner: Suche lokale Control API …")
        self._at_sampling_var = tk.StringVar(value="Sampling: —")
        ttk.Label(at_box, textvariable=self._at_status_var, style="Badge.TLabel").pack(anchor=tk.W)
        ttk.Label(at_box, textvariable=self._at_sampling_var, wraplength=960).pack(
            anchor=tk.W, pady=(2, 6)
        )

        at_row1 = ttk.Frame(at_box)
        at_row1.pack(fill=tk.X, pady=2)
        ttk.Label(at_row1, text="Modell:", width=8).pack(side=tk.LEFT)
        self._at_model_var = tk.StringVar(
            value=f"{AUTOTUNER_ACTIVE_MODEL_SENTINEL}  (Aktuell laufendes AutoTuner-Modell)"
        )
        self._at_model_combo = ttk.Combobox(
            at_row1, textvariable=self._at_model_var, state="readonly", width=44
        )
        self._at_model_combo["values"] = [
            f"{AUTOTUNER_ACTIVE_MODEL_SENTINEL}  (Aktuell laufendes AutoTuner-Modell)"
        ]
        self._at_model_combo.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))
        self._at_model_combo.bind("<<ComboboxSelected>>", self._on_at_model_combo_select)

        ttk.Label(at_row1, text="Runtime:").pack(side=tk.LEFT)
        self._at_runtime_var = tk.StringVar(value="(AutoTuner Default)")
        self._at_runtime_combo = ttk.Combobox(
            at_row1, textvariable=self._at_runtime_var, state="readonly", width=26
        )
        self._at_runtime_combo["values"] = ["(AutoTuner Default)"]
        self._at_runtime_combo.pack(side=tk.LEFT, padx=(4, 0))

        at_row_hw = ttk.Frame(at_box)
        at_row_hw.pack(fill=tk.X, pady=(4, 2))
        ttk.Label(at_row_hw, text="Gerät:", width=8).pack(side=tk.LEFT)
        self._at_device_var = tk.StringVar(value=DEVICE_TARGETS[0][1])
        self._at_device_combo = ttk.Combobox(
            at_row_hw, textvariable=self._at_device_var, state="readonly", width=28
        )
        self._at_device_combo["values"] = [label for _key, label in DEVICE_TARGETS]
        self._at_device_combo.pack(side=tk.LEFT, padx=(0, 14))
        self._at_device_combo.bind("<<ComboboxSelected>>", self._on_at_device_change)
        self._sync_at_device_combo_from_settings()

        ttk.Label(at_row_hw, text="Kontext:").pack(side=tk.LEFT)
        self._at_saved_custom_ctx: int = DEFAULT_CUSTOM_CTX
        self._at_ctx_var = tk.StringVar(value=CONTEXT_TARGETS[0][1])
        self._at_ctx_combo = ttk.Combobox(
            at_row_hw, textvariable=self._at_ctx_var, state="readonly", width=18
        )
        self._at_ctx_combo["values"] = [label for _key, label in CONTEXT_TARGETS]
        self._at_ctx_combo.pack(side=tk.LEFT, padx=(4, 10))
        self._at_ctx_combo.bind("<<ComboboxSelected>>", self._on_at_ctx_change)

        ttk.Label(at_row_hw, text="Tokens:").pack(side=tk.LEFT)
        self._at_ctx_custom_var = tk.StringVar(value="Auto")
        self._at_ctx_custom_entry = ttk.Entry(
            at_row_hw, textvariable=self._at_ctx_custom_var, width=10
        )
        self._at_ctx_custom_entry.pack(side=tk.LEFT, padx=(4, 8))
        self._at_ctx_custom_entry.bind("<Return>", self._on_at_ctx_custom_commit)
        self._at_ctx_custom_entry.bind("<FocusOut>", self._on_at_ctx_custom_commit)
        ttk.Label(at_row_hw, text="(16k spart massiv VRAM)", style="Subheader.TLabel").pack(
            side=tk.LEFT
        )
        self._sync_at_ctx_combo_from_settings()

        at_row_think = ttk.Frame(at_box)
        at_row_think.pack(fill=tk.X, pady=(4, 2))
        ttk.Label(at_row_think, text="Thinking:", width=8).pack(side=tk.LEFT)
        self._at_think_caps: ThinkingCapabilities = detect_model_thinking_capabilities(None)
        self._at_think_updating = False
        self._at_think_idx_var = tk.DoubleVar(value=0.0)
        self._at_think_scale = ttk.Scale(
            at_row_think,
            from_=0,
            to=max(1, len(self._at_think_caps.levels) - 1),
            orient=tk.HORIZONTAL,
            variable=self._at_think_idx_var,
            command=self._on_at_think_scale_drag,
            length=175,
        )
        self._at_think_scale.pack(side=tk.LEFT, padx=(0, 8))
        self._at_think_val_var = tk.StringVar(value="Default")
        ttk.Label(
            at_row_think,
            textvariable=self._at_think_val_var,
            style="Badge.TLabel",
            width=10,
        ).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Label(at_row_think, text="Stufen:").pack(side=tk.LEFT, padx=(0, 6))
        self._at_think_pills_frame = ttk.Frame(at_row_think)
        self._at_think_pills_frame.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._sync_at_thinking_from_settings()

        at_row2 = ttk.Frame(at_box)
        at_row2.pack(fill=tk.X, pady=(6, 0))
        ttk.Button(
            at_row2,
            text="AutoTuner für Bot aktivieren (Sampling-Sync)",
            command=self._activate_autotuner_quick,
            style="Accent.TButton",
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            at_row2, text="Status & Modelle aktualisieren", command=self._refresh_autotuner_threaded
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            at_row2,
            text="Modell / GPU im AutoTuner laden",
            command=self._switch_autotuner_model_threaded,
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            at_row2, text="Modell stoppen", command=self._stop_autotuner_model_threaded
        ).pack(side=tk.LEFT)

        # LLM Profile Section
        llm_box = ttk.LabelFrame(
            body,
            text="LLM-Profile (Lokale Server & offizielle Cloud-APIs – keine Abo-CLIs)",
            style="Section.TLabelframe",
        )
        llm_box.pack(fill=tk.X, pady=(0, 8))

        split = ttk.Frame(llm_box)
        split.pack(fill=tk.X)

        left = ttk.Frame(split, width=230)
        left.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))
        left.pack_propagate(False)
        self.profile_listbox = tk.Listbox(left, height=13)
        self.profile_listbox.pack(fill=tk.BOTH, expand=True)
        self.profile_listbox.bind("<<ListboxSelect>>", self._on_profile_select)
        self._native_listboxes.append(self.profile_listbox)

        pbtns = ttk.Frame(left)
        pbtns.pack(fill=tk.X, pady=(4, 0))
        ttk.Button(pbtns, text="Neu", command=self._new_profile).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 3)
        )
        ttk.Button(pbtns, text="Löschen", command=self._delete_profile).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(3, 0)
        )

        right = ttk.Frame(split)
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self._profile_vars: dict[str, tk.Variable] = {}
        fields = [
            ("name", "Profil-Name:", "entry"),
            ("provider", "Anbieter:", "provider"),
            ("api_key", "API-Key:", "password"),
            ("endpoint", "Endpoint URL:", "entry"),
            ("model", "Modell:", "model_combo"),
        ]
        for key, label, wtype in fields:
            row = ttk.Frame(right)
            row.pack(fill=tk.X, pady=2)
            ttk.Label(row, text=label, width=15).pack(side=tk.LEFT)
            var = tk.StringVar()
            self._profile_vars[key] = var
            if wtype == "provider":
                combo = ttk.Combobox(row, textvariable=var, state="readonly")
                combo["values"] = [f"{p.id}  ({p.label})" for p in PROVIDERS.values()]
                combo.pack(side=tk.LEFT, fill=tk.X, expand=True)
                combo.bind("<<ComboboxSelected>>", self._on_provider_change)
            elif wtype == "password":
                self._api_key_entry = ttk.Entry(row, textvariable=var, show="*")
                self._api_key_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
                self._show_key_var = tk.BooleanVar(value=False)
                ttk.Checkbutton(
                    row,
                    text="Zeigen",
                    variable=self._show_key_var,
                    command=self._toggle_key_visibility,
                ).pack(side=tk.LEFT, padx=(6, 0))
            elif wtype == "model_combo":
                self._model_combo = ttk.Combobox(row, textvariable=var)
                self._model_combo.pack(side=tk.LEFT, fill=tk.X, expand=True)
            else:
                ttk.Entry(row, textvariable=var).pack(side=tk.LEFT, fill=tk.X, expand=True)

        nums = ttk.Frame(right)
        nums.pack(fill=tk.X, pady=4)
        self._sampling_entries: dict[str, ttk.Entry] = {}
        for key, lbl, default in (
            ("temperature", "Temp:", "0.75"),
            ("top_p", "Top-P:", "0.92"),
            ("max_tokens", "Max Tokens:", "300"),
            ("timeout", "Timeout (s):", "30"),
        ):
            svar = tk.StringVar(value=default)
            self._profile_vars[key] = svar
            ttk.Label(nums, text=lbl).pack(side=tk.LEFT)
            ent = ttk.Entry(nums, textvariable=svar, width=7)
            ent.pack(side=tk.LEFT, padx=(3, 10))
            if key in ("temperature", "top_p"):
                self._sampling_entries[key] = ent
        self._use_sys_role_var = tk.BooleanVar(value=True)
        self._profile_vars["use_system_role"] = self._use_sys_role_var
        ttk.Checkbutton(nums, text="System-Rolle", variable=self._use_sys_role_var).pack(
            side=tk.LEFT
        )

        sync_row = ttk.Frame(right)
        sync_row.pack(fill=tk.X, pady=(0, 4))
        self._delegate_sampling_var = tk.BooleanVar(value=False)
        self._profile_vars["delegate_sampling"] = self._delegate_sampling_var
        ttk.Checkbutton(
            sync_row,
            text="Sampling (Temp / Top-P / Repeat / Thinking) vom AutoTuner / Server steuern lassen",
            variable=self._delegate_sampling_var,
            command=self._update_sampling_entry_states,
        ).pack(side=tk.LEFT)

        act = ttk.Frame(right)
        act.pack(fill=tk.X, pady=(6, 0))
        ttk.Button(act, text="Speichern", command=self._save_profile).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(act, text="Modelle laden", command=self._load_models_threaded).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(
            act,
            text="Profil live aktivieren",
            command=self._activate_profile,
            style="Accent.TButton",
        ).pack(side=tk.LEFT)

        # Integrierte Web-Recherche (aus llama-mcp, in-process!)
        res_box = ttk.LabelFrame(
            body,
            text="Integrierte sichere Web-Recherche (in-process, Zero-TOCTOU SSRF-Schutz, kein separater MCP-Server nötig)",
            style="Section.TLabelframe",
        )
        res_box.pack(fill=tk.X, pady=(0, 8))

        self._res_enabled_var = tk.BooleanVar(value=True)
        self._res_stream_safe_var = tk.BooleanVar(value=True)
        self._res_weather_loc_var = tk.StringVar(value="München")
        self._res_source_vars: dict[str, tk.BooleanVar] = {
            src: tk.BooleanVar(
                value=src in ("duckduckgo", "wikipedia", "news", "github", "weather")
            )
            for src in sorted(ALLOWED_SOURCES)
        }

        rr1 = ttk.Frame(res_box)
        rr1.pack(fill=tk.X, pady=2)
        ttk.Checkbutton(rr1, text="Live-Web-Recherche aktiv", variable=self._res_enabled_var).pack(
            side=tk.LEFT, padx=(0, 14)
        )
        ttk.Checkbutton(
            rr1,
            text="Stream-Safe IP-Schutz (öffnet keine fremden Chat-URLs -> Heim-IP bleibt geschützt)",
            variable=self._res_stream_safe_var,
        ).pack(side=tk.LEFT)

        rr2 = ttk.Frame(res_box)
        rr2.pack(fill=tk.X, pady=4)
        ttk.Label(rr2, text="Quellen:").pack(side=tk.LEFT, padx=(0, 8))
        for src, src_var in self._res_source_vars.items():
            ttk.Checkbutton(rr2, text=src, variable=src_var).pack(side=tk.LEFT, padx=(0, 10))

        rr2b = ttk.Frame(res_box)
        rr2b.pack(fill=tk.X, pady=2)
        ttk.Label(rr2b, text="Standard-Wetter-Ort (falls im Chat kein Ort genannt wird):").pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Entry(rr2b, textvariable=self._res_weather_loc_var, width=24).pack(
            side=tk.LEFT, padx=(0, 10)
        )
        ttk.Label(
            rr2b,
            text="(leer lassen = Bot fragt nach der Stadt; niemals IP-Ortung!)",
            style="Subheader.TLabel",
        ).pack(side=tk.LEFT)

        rr3 = ttk.Frame(res_box)
        rr3.pack(fill=tk.X, pady=4)
        self._res_test_query = tk.StringVar(value="Twitch")
        ttk.Label(rr3, text="Test-Suche:").pack(side=tk.LEFT)
        ttk.Entry(rr3, textvariable=self._res_test_query, width=34).pack(side=tk.LEFT, padx=8)
        ttk.Button(rr3, text="Recherche testen", command=self._test_web_research).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Button(
            rr3, text="Recherche-Einstellungen speichern", command=self._save_rules_from_ui
        ).pack(side=tk.LEFT)

        self._res_result_var = tk.StringVar(value="Bereit für Test-Suche.")
        ttk.Label(res_box, textvariable=self._res_result_var, wraplength=920).pack(
            anchor=tk.W, pady=(4, 0)
        )

        # Kompakter SSH-Tunnel (optional für eigenen Remote-llama-server)
        ssh_box = ttk.LabelFrame(
            body,
            text="Optional: SSH-Tunnel (für eigenen Remote-llama-server)",
            style="Section.TLabelframe",
        )
        ssh_box.pack(fill=tk.X)
        self._ssh_vars: dict[str, tk.StringVar] = {
            "host": tk.StringVar(),
            "user": tk.StringVar(),
            "ssh_port": tk.StringVar(value="22"),
            "identity_file": tk.StringVar(),
            "local_port": tk.StringVar(value="1235"),
            "remote_host": tk.StringVar(value="127.0.0.1"),
            "remote_port": tk.StringVar(value="1235"),
        }
        s1 = ttk.Frame(ssh_box)
        s1.pack(fill=tk.X, pady=2)
        for k, lbl, w in (
            ("user", "User:", 12),
            ("host", "Host:", 18),
            ("ssh_port", "SSH-Port:", 6),
            ("local_port", "Lokal:", 6),
            ("remote_port", "Remote:", 6),
        ):
            ttk.Label(s1, text=lbl).pack(side=tk.LEFT)
            ttk.Entry(s1, textvariable=self._ssh_vars[k], width=w).pack(side=tk.LEFT, padx=(3, 8))
        s2 = ttk.Frame(ssh_box)
        s2.pack(fill=tk.X, pady=3)
        ttk.Label(s2, text="Key-Datei:").pack(side=tk.LEFT)
        ttk.Entry(s2, textvariable=self._ssh_vars["identity_file"], width=36).pack(
            side=tk.LEFT, padx=(4, 4)
        )
        ttk.Button(s2, text="…", width=3, command=self._browse_identity).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Button(s2, text="Tunnel starten", command=self._ssh_start).pack(side=tk.LEFT, padx=3)
        ttk.Button(s2, text="Stoppen", command=self._ssh_stop).pack(side=tk.LEFT, padx=3)
        self._ssh_status_var = tk.StringVar(value="Tunnel: inaktiv")
        ttk.Label(s2, textvariable=self._ssh_status_var).pack(side=tk.LEFT, padx=10)

    # ----- Persona-Aktionen & Trocken-Test-Chat ---------------------------- #

    def _load_persona_to_ui(self) -> None:
        cfg = self.persona_store.load()
        self.persona_store.config = cfg
        preset_entry = PERSONA_PRESETS.get(cfg.preset_id)
        if preset_entry:
            self._preset_var.set(f"{cfg.preset_id}  ({preset_entry[0]})")
        self._persona_vars["bot_name"].set(cfg.bot_name)
        self._persona_vars["extra_nicknames"].set(", ".join(cfg.extra_nicknames))
        self._persona_vars["dialect_style"].set(cfg.dialect_style)
        self._persona_vars["humor_level"].set(cfg.humor_level)
        self._humor_val_lbl.config(text=f"{cfg.humor_level}%")
        self._persona_vars["verbosity"].set(cfg.verbosity)
        self._persona_vars["question_tendency"].set(cfg.question_tendency)
        self._persona_vars["engagement_mode"].set(cfg.engagement_mode)
        self._persona_vars["follow_up_window_s"].set(str(cfg.follow_up_window_s))
        self._persona_vars["idle_threshold_s"].set(str(cfg.idle_threshold_s))
        self._set_text_widget(self._role_text, cfg.role_description)
        self._set_text_widget(self._facts_text, cfg.streamer_facts)
        combined_rules = cfg.custom_rules
        if cfg.taboo_topics:
            combined_rules = f"{combined_rules}\nTabu: {cfg.taboo_topics}".strip()
        self._set_text_widget(self._rules_text, combined_rules)

    def _collect_persona_from_ui(self) -> PersonaConfig:
        raw_preset = str(self._preset_var.get())
        pid = raw_preset.split("  (")[0].strip() if "  (" in raw_preset else "custom"
        nicks = [
            n.strip()
            for n in str(self._persona_vars["extra_nicknames"].get()).split(",")
            if n.strip()
        ]
        try:
            fw = int(str(self._persona_vars["follow_up_window_s"].get()).strip() or 75)
            idle = int(str(self._persona_vars["idle_threshold_s"].get()).strip() or 900)
        except ValueError:
            fw, idle = 75, 900
        return PersonaConfig.from_dict(
            {
                "preset_id": pid,
                "bot_name": str(self._persona_vars["bot_name"].get()).strip() or "PandaBot",
                "extra_nicknames": nicks,
                "dialect_style": str(self._persona_vars["dialect_style"].get()).strip(),
                "humor_level": int(float(self._persona_vars["humor_level"].get())),
                "verbosity": str(self._persona_vars["verbosity"].get()),
                "question_tendency": str(self._persona_vars["question_tendency"].get()),
                "engagement_mode": str(self._persona_vars["engagement_mode"].get()),
                "follow_up_window_s": fw,
                "idle_threshold_s": idle,
                "role_description": self._role_text.get("1.0", tk.END).strip(),
                "streamer_facts": self._facts_text.get("1.0", tk.END).strip(),
                "custom_rules": self._rules_text.get("1.0", tk.END).strip(),
            }
        )

    def _apply_selected_preset(self) -> None:
        raw = str(self._preset_var.get())
        pid = raw.split("  (")[0].strip() if "  (" in raw else raw.strip()
        updated = apply_preset(self._collect_persona_from_ui(), pid)
        self.persona_store.config = updated
        self._persona_vars["dialect_style"].set(updated.dialect_style)
        self._persona_vars["humor_level"].set(updated.humor_level)
        self._humor_val_lbl.config(text=f"{updated.humor_level}%")
        self._persona_vars["verbosity"].set(updated.verbosity)
        self._persona_vars["question_tendency"].set(updated.question_tendency)
        self._persona_vars["engagement_mode"].set(updated.engagement_mode)
        self._set_text_widget(self._role_text, updated.role_description)
        self.status_var.set(f"Vorlage '{pid}' übernommen – zum Aktivieren speichern klicken.")

    def _save_persona_from_ui(self) -> None:
        cfg = self._collect_persona_from_ui()
        self.persona_store.save(cfg)
        self.status_var.set("Persönlichkeit gespeichert – laufender Bot übernimmt sie sofort live.")

    def _append_sandbox(self, speaker: str, text: str) -> None:
        self._sandbox_chat.configure(state=tk.NORMAL)
        self._sandbox_chat.insert(tk.END, f"{speaker}: {text}\n\n")
        self._sandbox_chat.see(tk.END)
        self._sandbox_chat.configure(state=tk.DISABLED)

    def _run_sandbox_chat(self) -> None:
        msg = self._sandbox_input.get().strip()
        if not msg:
            return
        prof = self.store.get_active()
        if prof is None:
            messagebox.showinfo(
                "Kein aktives LLM-Profil",
                "Bitte im Tab 'API, Lokale KI & Recherche' zuerst ein Profil speichern und aktivieren.",
            )
            return
        persona = self._collect_persona_from_ui()
        self._append_sandbox("Du (Test)", msg)
        self._sandbox_input.set("")
        self.status_var.set("Trocken-Test läuft …")
        threading.Thread(
            target=self._sandbox_worker, args=(prof, persona, msg), daemon=True
        ).start()

    def _sandbox_worker(self, prof: LLMProfile, persona: PersonaConfig, user_msg: str) -> None:
        sys_prompt = build_persona_system_prompt(
            persona,
            channel_name="DaWasteh",
            game="Software and Game Development",
            clean_title="Test-Stream",
            force_no_question=persona.question_tendency == "nie",
        )
        try:
            reply = self._sync_llm_call(prof, sys_prompt, user_msg)
            cleaned = sanitize_chat_output(reply) or "(Keine Antwort vom Modell erhalten)"
        except Exception as exc:  # noqa: BLE001
            cleaned = f"[Fehler: {exc}]"
        self._ui_call(self._append_sandbox, persona.bot_name, cleaned)
        self._ui_call(self.status_var.set, "Trocken-Test abgeschlossen.")

    def _sync_llm_call(self, prof: LLMProfile, sys_prompt: str, user_msg: str) -> str:
        api_key = prof.resolve_api_key()
        endpoint = prof.effective_endpoint()
        transport = prof.transport()
        if transport == TRANSPORT_GOOGLE_NATIVE:
            model = normalize_model_id(prof.model, provider=prof.provider)
            url = f"{endpoint.rstrip('/')}/models/{model}:generateContent"
            payload: dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": sys_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": f"Tester: {user_msg}"}]}],
                "generationConfig": {
                    "maxOutputTokens": prof.max_tokens,
                    "temperature": prof.temperature,
                },
            }
            headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
        elif transport == TRANSPORT_ANTHROPIC_NATIVE:
            url = endpoint or "https://api.anthropic.com/v1/messages"
            payload = {
                "model": prof.model,
                "system": sys_prompt,
                "messages": [{"role": "user", "content": f"Tester: {user_msg}"}],
                "max_tokens": prof.max_tokens,
                "temperature": prof.temperature,
            }
            headers = {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            }
        elif transport == TRANSPORT_AUTOTUNER:
            disc = discover_autotuner()
            url = disc.chat_completions_url if disc.enabled else endpoint
            token = (disc.token if disc.enabled else "") or api_key
            payload = {
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": f"Tester: {user_msg}"},
                ],
                "max_tokens": max(1024, prof.max_tokens),
                "stream": False,
            }
            if prof.model and prof.model not in (AUTOTUNER_ACTIVE_MODEL_SENTINEL, "local-model"):
                payload["model"] = prof.model
            if not prof.delegate_sampling:
                payload["temperature"] = prof.temperature
                payload["top_p"] = prof.top_p
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
        else:
            url = endpoint
            payload = {
                "model": prof.model or "local-model",
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": f"Tester: {user_msg}"},
                ],
                "max_tokens": prof.max_tokens,
                "stream": False,
            }
            if not prof.delegate_sampling:
                payload["temperature"] = prof.temperature
                payload["top_p"] = prof.top_p
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"

        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
        )
        with urllib.request.urlopen(req, timeout=prof.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))

        if transport == TRANSPORT_GOOGLE_NATIVE:
            parts = data["candidates"][0]["content"]["parts"]
            texts = [
                p["text"]
                for p in parts
                if isinstance(p, dict) and not p.get("thought") and p.get("text")
            ]
            return "\n".join(texts)
        if transport == TRANSPORT_ANTHROPIC_NATIVE:
            return "\n".join(
                b["text"]
                for b in data.get("content", [])
                if isinstance(b, dict) and b.get("type") == "text"
            )
        return str(data["choices"][0]["message"]["content"])

    # ----- Rules, Commands, Overlay & Research UI Sync --------------------- #

    def _load_rules_to_ui(self) -> None:
        cfg = self.rules_store.load()
        self.rules_store.config = cfg
        # Raid
        self._raid_vars["enabled"].set(cfg.raid.enabled)
        self._raid_vars["min_viewers"].set(str(cfg.raid.min_viewers))
        self._raid_vars["commands"].set(", ".join(cfg.raid.chat_commands))
        self._raid_vars["ai_greeting"].set(cfg.raid.ai_greeting)
        self._raid_vars["overlay_banner"].set(cfg.raid.overlay_banner)
        self._raid_vars["overlay_sound"].set(cfg.raid.overlay_sound)
        # Addons
        self._addon_vars["sound_alerts_enabled"].set(cfg.addons.sound_alerts_enabled)
        self._addon_vars["sound_alerts_react_chance"].set(
            str(int(round(cfg.addons.sound_alerts_react_chance * 100)))
        )
        self._addon_vars["sound_alerts_cooldown_s"].set(str(cfg.addons.sound_alerts_cooldown_s))
        self._addon_vars["ignored_bots"].set(", ".join(cfg.addons.ignored_bots))
        # Overlay & Heat & Research
        ov = cfg.overlay
        self._ov_vars["overlay_enabled"].set(ov.overlay_enabled)
        self._ov_vars["overlay_port"].set(str(ov.overlay_port))
        self._overlay_url_var.set(f"http://127.0.0.1:{ov.overlay_port}/overlay")
        self._ov_vars["drawing_enabled"].set(ov.drawing_enabled)
        self._ov_vars["drawing_duration_s"].set(str(ov.drawing_duration_s))
        self._ov_vars["drawing_cooldown_s"].set(str(ov.drawing_cooldown_s))
        self._ov_vars["drawing_permission"].set(ov.drawing_permission)
        self._ov_vars["drawing_sound"].set(ov.drawing_sound)
        self._ov_vars["heat_enabled"].set(ov.heat_enabled)
        self._ov_vars["heat_click_effect"].set(ov.heat_click_effect)
        self._ov_vars["heat_show_names"].set(ov.heat_show_names)
        self._ov_vars["heat_target_drawing"].set(ov.heat_target_drawing)
        self._res_enabled_var.set(ov.research_enabled)
        self._res_stream_safe_var.set(ov.research_stream_safe)
        self._res_weather_loc_var.set(ov.weather_default_location)
        for src, var in self._res_source_vars.items():
            var.set(src in ov.research_sources)
        self._refresh_rules_listbox()
        if cfg.command_rules:
            self._rules_listbox.selection_set(0)
            self._on_rule_select(None)

    def _refresh_rules_listbox(self) -> None:
        self._rules_listbox.delete(0, tk.END)
        for r in self.rules_store.config.command_rules:
            tag = "AN" if r.enabled else "AUS"
            self._rules_listbox.insert(tk.END, f"[{tag}] {r.name} → {r.command}")

    def _on_rule_select(self, _event: object) -> None:
        sel = self._rules_listbox.curselection()
        if not sel:
            return
        idx = sel[0]
        if idx >= len(self.rules_store.config.command_rules):
            return
        self._selected_rule_idx = idx
        r = self.rules_store.config.command_rules[idx]
        self._rule_vars["id"].set(r.id)
        self._rule_vars["name"].set(r.name)
        self._rule_vars["command"].set(r.command)
        self._rule_vars["enabled"].set(r.enabled)
        self._rule_vars["keywords"].set(", ".join(r.keywords))
        self._rule_vars["context_clues"].set(", ".join(r.context_clues))
        self._rule_vars["require_context_clue"].set(r.require_context_clue)
        self._rule_vars["ai_callable"].set(r.ai_callable)
        self._rule_vars["ai_description"].set(r.ai_description)
        self._rule_vars["also_ai_reply"].set(r.also_ai_reply)
        self._rule_vars["cooldown_global_s"].set(str(r.cooldown_global_s))
        self._rule_vars["cooldown_user_s"].set(str(r.cooldown_user_s))
        self._rule_vars["overlay_sound"].set(r.overlay_sound)

    def _new_rule(self) -> None:
        rule = CommandRule(
            id=f"cmd{len(self.rules_store.config.command_rules) + 1}",
            name="Neuer Command",
            command="!beispiel",
            enabled=True,
            keywords=["beispiel"],
            context_clues=["dein", "wo", "?"],
        )
        self.rules_store.config.command_rules.append(rule)
        self._refresh_rules_listbox()
        idx = len(self.rules_store.config.command_rules) - 1
        self._rules_listbox.selection_clear(0, tk.END)
        self._rules_listbox.selection_set(idx)
        self._on_rule_select(None)

    def _delete_rule(self) -> None:
        if self._selected_rule_idx is None:
            return
        rules = self.rules_store.config.command_rules
        if 0 <= self._selected_rule_idx < len(rules):
            rules.pop(self._selected_rule_idx)
            self._selected_rule_idx = None
            self._refresh_rules_listbox()

    def _apply_rule_edits(self) -> None:
        cmd_text = str(self._rule_vars["command"].get()).strip()
        if not cmd_text.startswith("!"):
            messagebox.showerror(
                "Ungültiger Command",
                "Auto-Commands müssen aus Sicherheitsgründen immer mit '!' beginnen (keine '/' Mod-Befehle).",
            )
            return
        try:
            cd_g = int(str(self._rule_vars["cooldown_global_s"].get()).strip() or 45)
            cd_u = int(str(self._rule_vars["cooldown_user_s"].get()).strip() or 120)
        except ValueError:
            cd_g, cd_u = 45, 120
        rule = CommandRule.from_dict(
            {
                "id": str(self._rule_vars["id"].get()).strip() or "cmd",
                "name": str(self._rule_vars["name"].get()).strip() or cmd_text,
                "command": cmd_text,
                "enabled": bool(self._rule_vars["enabled"].get()),
                "keywords": [
                    k.strip()
                    for k in str(self._rule_vars["keywords"].get()).split(",")
                    if k.strip()
                ],
                "context_clues": [
                    c.strip()
                    for c in str(self._rule_vars["context_clues"].get()).split(",")
                    if c.strip()
                ],
                "require_context_clue": bool(self._rule_vars["require_context_clue"].get()),
                "ai_callable": bool(self._rule_vars["ai_callable"].get()),
                "ai_description": str(self._rule_vars["ai_description"].get()).strip(),
                "also_ai_reply": bool(self._rule_vars["also_ai_reply"].get()),
                "cooldown_global_s": cd_g,
                "cooldown_user_s": cd_u,
                "overlay_sound": str(self._rule_vars["overlay_sound"].get()).strip(),
            }
        )
        rules = self.rules_store.config.command_rules
        if self._selected_rule_idx is not None and 0 <= self._selected_rule_idx < len(rules):
            rules[self._selected_rule_idx] = rule
        else:
            rules.append(rule)
            self._selected_rule_idx = len(rules) - 1
        self._refresh_rules_listbox()
        self.status_var.set(
            f"Regel '{rule.name}' aktualisiert – unten 'Speichern' nicht vergessen."
        )

    def _save_rules_from_ui(self) -> None:
        if self._selected_rule_idx is not None:
            self._apply_rule_edits()
        cfg = self.rules_store.config
        try:
            cfg.raid.enabled = bool(self._raid_vars["enabled"].get())
            cfg.raid.min_viewers = max(
                1, int(str(self._raid_vars["min_viewers"].get()).strip() or 1)
            )
            raw_cmds = [
                c.strip() for c in str(self._raid_vars["commands"].get()).split(",") if c.strip()
            ]
            for c in raw_cmds:
                if not c.startswith("!"):
                    messagebox.showerror(
                        "Raid-Command ungültig",
                        f"'{c}' startet nicht mit '!'. Nur !-Commands sind erlaubt (/shoutout bleibt manuell).",
                    )
                    return
            cfg.raid.chat_commands = raw_cmds
            cfg.raid.ai_greeting = bool(self._raid_vars["ai_greeting"].get())
            cfg.raid.overlay_banner = bool(self._raid_vars["overlay_banner"].get())
            cfg.raid.overlay_sound = str(self._raid_vars["overlay_sound"].get()).strip()

            cfg.addons.sound_alerts_enabled = bool(self._addon_vars["sound_alerts_enabled"].get())
            cfg.addons.sound_alerts_react_chance = max(
                0.0,
                min(
                    1.0,
                    float(str(self._addon_vars["sound_alerts_react_chance"].get()) or 65) / 100.0,
                ),
            )
            cfg.addons.sound_alerts_cooldown_s = max(
                5, int(str(self._addon_vars["sound_alerts_cooldown_s"].get()) or 60)
            )
            cfg.addons.ignored_bots = [
                b.strip().lower()
                for b in str(self._addon_vars["ignored_bots"].get()).split(",")
                if b.strip()
            ]

            ov = cfg.overlay
            ov.overlay_enabled = bool(self._ov_vars["overlay_enabled"].get())
            ov.overlay_port = max(
                1024, min(65535, int(str(self._ov_vars["overlay_port"].get()) or 8780))
            )
            ov.drawing_enabled = bool(self._ov_vars["drawing_enabled"].get())
            ov.drawing_duration_s = max(
                5, int(str(self._ov_vars["drawing_duration_s"].get()) or 25)
            )
            ov.drawing_cooldown_s = max(
                3, int(str(self._ov_vars["drawing_cooldown_s"].get()) or 20)
            )
            ov.drawing_permission = str(self._ov_vars["drawing_permission"].get())
            ov.drawing_sound = str(self._ov_vars["drawing_sound"].get()).strip()
            ov.heat_enabled = bool(self._ov_vars["heat_enabled"].get())
            ov.heat_click_effect = str(self._ov_vars["heat_click_effect"].get())
            ov.heat_show_names = bool(self._ov_vars["heat_show_names"].get())
            ov.heat_target_drawing = bool(self._ov_vars["heat_target_drawing"].get())
            ov.research_enabled = bool(self._res_enabled_var.get())
            ov.research_stream_safe = bool(self._res_stream_safe_var.get())
            ov.weather_default_location = self._res_weather_loc_var.get().strip()[:60]
            ov.research_sources = [s for s, v in self._res_source_vars.items() if v.get()] or [
                "duckduckgo",
                "wikipedia",
                "weather",
            ]
        except ValueError:
            messagebox.showerror("Fehler", "Bitte gültige Zahlen in allen Zahlenfeldern eintragen.")
            return

        self.rules_store.save(cfg)
        self._overlay_url_var.set(f"http://127.0.0.1:{cfg.overlay.overlay_port}/overlay")
        self.status_var.set("Regeln, Overlay & Recherche gespeichert – sofort live aktiv.")

    # ----- Zuschauer-Portfolio Aktionen ------------------------------------ #

    def _refresh_portfolios_list(self) -> None:
        query = self._portfolio_search_var.get().strip().lower()
        self._portfolios_cache = [
            p
            for p in self.portfolio_store.list_portfolios()
            if not query
            or query in p.display_name.lower()
            or query in p.user_id.lower()
            or query in p.login.lower()
        ]
        self._portfolio_listbox.delete(0, tk.END)
        for p in self._portfolios_cache:
            role_hint = f" [{p.roles[0]}]" if p.roles else ""
            self._portfolio_listbox.insert(
                tk.END, f"{p.display_name}{role_hint}  ({p.interactions} Msg)"
            )

    def _on_portfolio_select(self, _event: object) -> None:
        sel = self._portfolio_listbox.curselection()
        if not sel:
            return
        idx = sel[0]
        if idx >= len(self._portfolios_cache):
            return
        p = self._portfolios_cache[idx]
        self._selected_portfolio_uid = p.user_id
        self._portfolio_meta_var.set(
            f"Name: {p.display_name}  |  ID: {p.user_id}  |  Rollen: {', '.join(p.roles) or '—'}\n"
            f"Nachrichten: {p.interactions}  |  Bot-Gespräche: {p.bot_interactions}  |  "
            f"Raids: {p.raids_count}  |  Heat-Klicks: {p.heat_clicks}  |  Sprache: {p.dominant_language or 'Deutsch'}\n"
            f"Erstmals: {p.first_seen or '—'}  |  Zuletzt: {p.last_seen or '—'}"
        )
        self._set_text_widget(self._manual_notes_text, "\n".join(p.manual_notes))
        self._auto_notes_text.configure(state=tk.NORMAL)
        self._auto_notes_text.delete("1.0", tk.END)
        self._auto_notes_text.insert(
            "1.0", "\n".join(f"• {n}" for n in p.auto_notes) or "(noch keine automatischen Notizen)"
        )
        self._auto_notes_text.configure(state=tk.DISABLED)

    def _save_portfolio_manual_notes(self) -> None:
        if not self._selected_portfolio_uid:
            return
        p = self.portfolio_store.get_portfolio(self._selected_portfolio_uid)
        if not p:
            return
        notes = self._manual_notes_text.get("1.0", tk.END).strip()
        self.portfolio_store.save_manual_notes(p.user_id, p.display_name, notes)
        self.status_var.set(f"Manuelle Streamer-Notizen für '{p.display_name}' gespeichert.")

    def _reset_selected_portfolio(self) -> None:
        if not self._selected_portfolio_uid:
            return
        if messagebox.askyesno("Zurücksetzen", "Dieses Zuschauer-Portfolio wirklich löschen?"):
            self.portfolio_store.reset_portfolio(self._selected_portfolio_uid)
            self._selected_portfolio_uid = None
            self._refresh_portfolios_list()
            self.status_var.set("Portfolio gelöscht.")

    # ----- Privates Streamer-Wissen & OBS-Archiv Aktionen ------------------ #

    def _load_streamer_knowledge_to_ui(self) -> None:
        self.streamer_knowledge.reload()
        snap = self.streamer_knowledge.archive
        if snap.categories:
            self._sk_summary_var.set(
                f"OBS-Archiv aktiv: {snap.total_live_sessions} Live-Streams · "
                f"~{snap.total_estimated_hours:.0f} Std. · {len(snap.categories)} Kategorien "
                f"({snap.first_stream_date or '?'} bis {snap.last_stream_date or '?'}) · "
                f"Stand: {snap.last_archive_scan or 'Live'}"
            )
        else:
            self._sk_summary_var.set(
                "OBS-Archiv noch nicht eingelesen – Pfad prüfen und 'OBS-Archiv jetzt synchronisieren' klicken."
            )
        if snap.archive_dir:
            self._sk_archive_dir_var.set(snap.archive_dir)
        self._set_text_widget(
            self._sk_profile_text, "\n".join(self.streamer_knowledge.profile_bullets)
        )
        self._set_text_widget(
            self._sk_milestones_text, "\n".join(self.streamer_knowledge.milestone_bullets)
        )
        self._set_text_widget(self._sk_auto_text, "\n".join(self.streamer_knowledge.auto_bullets))
        self._sk_archive_text.configure(state=tk.NORMAL)
        self._sk_archive_text.delete("1.0", tk.END)
        self._sk_archive_text.insert("1.0", self.streamer_knowledge.format_archive_overview())
        self._sk_archive_text.configure(state=tk.DISABLED)

    def _save_streamer_knowledge_from_ui(self) -> None:
        prof_lines = self._sk_profile_text.get("1.0", tk.END).splitlines()
        mile_lines = self._sk_milestones_text.get("1.0", tk.END).splitlines()
        auto_lines = self._sk_auto_text.get("1.0", tk.END).splitlines()
        self.streamer_knowledge.save_manual_sections(prof_lines, mile_lines, auto_lines=auto_lines)
        self._load_streamer_knowledge_to_ui()
        self.status_var.set(
            "Privates Streamer-Portfolio gespeichert – sofort live im Bot-RAG aktiv!"
        )

    def _browse_obs_archive_dir(self) -> None:
        initial = self._sk_archive_dir_var.get().strip() or str(Path.home())
        chosen = filedialog.askdirectory(
            title="OBS-Streamarchiv-Ordner auswählen", initialdir=initial
        )
        if chosen:
            self._sk_archive_dir_var.set(chosen)

    def _sync_obs_archive_threaded(self) -> None:
        target = self._sk_archive_dir_var.get().strip()
        if not target or not Path(target).is_dir():
            messagebox.showwarning(
                "Ordner nicht gefunden",
                f"Der angegebene OBS-Archiv-Ordner wurde nicht gefunden:\n{target}",
            )
            return
        self.status_var.set("Scanne OBS-Streamarchiv …")

        def _worker() -> None:
            try:
                snap = self.streamer_knowledge.sync_obs_archive(target)
                self._ui_call(self._load_streamer_knowledge_to_ui)
                self._ui_call(
                    self.status_var.set,
                    f"OBS-Archiv synchronisiert: {snap.total_live_sessions} Live-Streams "
                    f"(~{snap.total_estimated_hours:.0f} Std.) in {len(snap.categories)} Kategorien!",
                )
            except Exception as exc:  # noqa: BLE001
                self._ui_call(messagebox.showerror, "OBS-Archiv Sync", str(exc)[:300])

        threading.Thread(target=_worker, daemon=True).start()

    # ----- OBS Overlay Preview & Test-Aktionen ----------------------------- #

    def _active_overlay_port(self) -> int:
        try:
            return max(1024, min(65535, int(str(self._ov_vars["overlay_port"].get()) or 8780)))
        except ValueError:
            return 8780

    def _toggle_preview_overlay(self) -> None:
        if self._preview_overlay.running:
            self._preview_overlay.stop()
            self._preview_btn.config(text="Offline-Vorschau-Server starten")
            self.status_var.set("Offline-Vorschau-Overlay gestoppt.")
            return
        ok, info = self._preview_overlay.start(self._active_overlay_port())
        if ok:
            self._preview_btn.config(text="Offline-Vorschau-Server stoppen")
            self._overlay_url_var.set(info)
            self.status_var.set(f"Vorschau-Overlay läuft unter {info}")
        else:
            messagebox.showwarning(
                "Overlay-Port",
                f"Server konnte nicht gestartet werden (evtl. läuft der Bot bereits):\n{info}",
            )

    def _post_overlay_test(self, payload: dict[str, Any]) -> None:
        port = self._active_overlay_port()
        url = f"http://127.0.0.1:{port}/api/test"

        def _send() -> None:
            try:
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-PandaBot-Local": "1"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=4) as resp:
                    res = json.loads(resp.read().decode("utf-8", errors="replace"))
                self._ui_call(
                    self.status_var.set,
                    f"Overlay-Test '{payload.get('action')}' gesendet (Clients: {res.get('sent', 0)}).",
                )
            except Exception as exc:  # noqa: BLE001
                self._ui_call(
                    self.status_var.set,
                    f"Overlay nicht erreichbar – Bot oder Offline-Vorschau starten! ({exc})",
                )

        threading.Thread(target=_send, daemon=True).start()

    def _copy_overlay_url(self) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(self._overlay_url_var.get())
        self.status_var.set("OBS-Overlay-URL in die Zwischenablage kopiert.")

    def _open_overlay_browser(self) -> None:
        webbrowser.open(self._overlay_url_var.get())

    def _clear_overlay_action(self) -> None:
        self._post_overlay_test({"action": "clear"})

    def _test_draw_overlay(self) -> None:
        self._post_overlay_test(
            {
                "action": "draw",
                "prompt": str(self._ov_vars["test_draw_prompt"].get()).strip()
                or "Panda mit Sonnenbrille",
                "duration_s": int(str(self._ov_vars["drawing_duration_s"].get()) or 20),
                "sound": str(self._ov_vars["drawing_sound"].get()).strip(),
            }
        )

    def _test_heat_overlay(self) -> None:
        self._post_overlay_test(
            {
                "action": "heat_click",
                "x": 0.42,
                "y": 0.48,
                "style": str(self._ov_vars["heat_click_effect"].get()),
                "user": "DaWasteh",
            }
        )

    def _test_raid_overlay(self) -> None:
        self._post_overlay_test(
            {
                "action": "raid",
                "raider": "TestRaider",
                "viewers": 42,
                "game": "Software and Game Development",
                "sound": str(self._raid_vars["overlay_sound"].get()).strip(),
            }
        )

    def _test_sound_overlay(self) -> None:
        self._post_overlay_test(
            {"action": "sound", "sound": str(self._addon_vars["test_sound"].get()).strip()}
        )

    def _open_sounds_folder(self) -> None:
        self.sounds_dir.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(str(self.sounds_dir))  # type: ignore[attr-defined]
        else:
            webbrowser.open(self.sounds_dir.as_uri())

    # ----- Integrierte Web-Recherche testen -------------------------------- #

    def _test_web_research(self) -> None:
        query = self._res_test_query.get().strip()
        if not query:
            return
        sources = [s for s, v in self._res_source_vars.items() if v.get()] or [
            "duckduckgo",
            "wikipedia",
        ]
        safe_mode = bool(self._res_stream_safe_var.get())
        default_loc = self._res_weather_loc_var.get().strip()
        self._res_result_var.set("Suche läuft …")

        def _run() -> None:
            res = get_research_engine().search(
                query,
                sources=sources,
                max_results=2,
                stream_safe_ip_mode=safe_mode,
                default_weather_location=default_loc,
            )
            items = res.get("results") if isinstance(res, dict) else []
            if isinstance(items, list) and items:
                first = items[0]
                summary = f"✓ {len(items)} Treffer | Beispiel: [{first.get('source')}] {first.get('title')} – {str(first.get('snippet', ''))[:140]}"
            else:
                summary = f"Keine Treffer / Fehler: {res.get('error', 'leer') if isinstance(res, dict) else res}"
            self._ui_call(self._res_result_var.set, summary)

        threading.Thread(target=_run, daemon=True).start()

    # ----- AutoTuner Live-Steuerung Actions -------------------------------- #

    def _refresh_autotuner_threaded(self) -> None:
        self._at_status_var.set("AutoTuner: Verbinde …")
        threading.Thread(target=self._refresh_autotuner_worker, daemon=True).start()

    def _refresh_autotuner_worker(self) -> None:
        disc = discover_autotuner()
        st = fetch_status(discovery=disc)
        models: list[AutoTunerModel] = []
        runtimes: list[AutoTunerRuntime] = []
        if st.reachable:
            try:
                models = fetch_models(discovery=disc)
            except Exception:  # noqa: BLE001
                models = []
            try:
                runtimes = fetch_runtimes(discovery=disc)
            except Exception:  # noqa: BLE001
                runtimes = []
        self._ui_call(self._apply_autotuner_snapshot, st, models, runtimes)

    def _apply_autotuner_snapshot(
        self,
        st: AutoTunerStatus,
        models: list[AutoTunerModel],
        runtimes: list[AutoTunerRuntime],
    ) -> None:
        self._at_last_status = st
        self._at_models_cache = models
        self._at_runtimes_cache = runtimes

        if not st.reachable:
            self._at_status_var.set(
                "AutoTuner: Nicht verbunden (Control API im AutoTuner aktivieren)"
            )
            self._at_sampling_var.set(
                st.error or "Keine control_api.json unter ~/.autotuner gefunden."
            )
            return

        active_name = st.alias or st.active_model or "kein Modell geladen"
        mgr = f", {st.managed_by}" if st.managed_by else ""
        dev_str = format_active_devices(st)
        dev_part = f"  |  Gerät: {dev_str}" if dev_str else ""
        self._at_status_var.set(
            f"AutoTuner: Verbunden ({st.endpoint})  |  Aktiv: {active_name} [{st.status}{mgr}]{dev_part}"
        )
        self._at_sampling_var.set(f"AutoTuner-Sampling: {format_sampling_summary(st)}")
        self._sync_at_device_combo_from_settings()
        self._sync_at_ctx_combo_from_settings()

        model_entries = [
            f"{AUTOTUNER_ACTIVE_MODEL_SENTINEL}  (Aktuell laufendes AutoTuner-Modell)"
        ] + [f"{m.id}  ({m.display_label()})" for m in models]
        self._at_model_combo["values"] = model_entries
        if self._at_model_var.get() not in model_entries:
            self._at_model_var.set(model_entries[0])

        rt_entries = ["(AutoTuner Default)"] + [
            f"{r.id}  ({r.display_label()})" for r in runtimes if r.available
        ]
        self._at_runtime_combo["values"] = rt_entries
        if self._at_runtime_var.get() not in rt_entries:
            self._at_runtime_var.set(rt_entries[0])
        self._refresh_at_thinking_capabilities()

    def _selected_at_model_id(self) -> str:
        raw = self._at_model_var.get().strip()
        return raw.split("  (")[0].strip() if "  (" in raw else raw

    def _selected_at_runtime_id(self) -> str:
        raw = self._at_runtime_var.get().strip()
        if not raw or raw.startswith("("):
            return ""
        return raw.split("  (")[0].strip() if "  (" in raw else raw

    def _selected_at_device_target(self) -> str:
        selected = self._at_device_var.get().strip()
        for key, label in DEVICE_TARGETS:
            if selected == label or selected == key:
                return key
        return "auto"

    def _sync_at_device_combo_from_settings(self) -> None:
        try:
            current = get_forced_device()
        except OSError:
            current = "auto"
        for key, label in DEVICE_TARGETS:
            if key == current:
                self._at_device_var.set(label)
                return
        self._at_device_var.set(DEVICE_TARGETS[0][1])

    def _on_at_device_change(self, _event: object = None) -> None:
        target = set_forced_device(self._selected_at_device_target())
        self.status_var.set(
            f"AutoTuner-Zielgerät auf '{target}' gesetzt – klicke 'Modell / GPU im AutoTuner laden' zum Umschalten."
        )

    def _selected_at_ctx_mode(self) -> str:
        selected = self._at_ctx_var.get().strip()
        for key, label in CONTEXT_TARGETS:
            if selected == label or selected == key:
                return key
        return "auto"

    def _update_at_ctx_entry_ui(self, mode: str) -> None:
        if mode == "custom":
            self._at_ctx_custom_entry.configure(state=tk.NORMAL)
            cur = self._at_ctx_custom_var.get().strip()
            if not cur or cur == "Auto" or cur in {str(v) for v in CONTEXT_PRESET_TOKENS.values()}:
                self._at_ctx_custom_var.set(str(self._at_saved_custom_ctx))
        else:
            display = "Auto" if mode == "auto" else str(CONTEXT_PRESET_TOKENS.get(mode, ""))
            self._at_ctx_custom_entry.configure(state=tk.NORMAL)
            self._at_ctx_custom_var.set(display)
            self._at_ctx_custom_entry.configure(state=tk.DISABLED)

    def _sync_at_ctx_combo_from_settings(self) -> None:
        try:
            mode, custom_val = get_forced_context()
        except OSError:
            mode, custom_val = "auto", DEFAULT_CUSTOM_CTX
        self._at_saved_custom_ctx = custom_val
        for key, label in CONTEXT_TARGETS:
            if key == mode:
                self._at_ctx_var.set(label)
                break
        else:
            self._at_ctx_var.set(CONTEXT_TARGETS[0][1])
            mode = "auto"
        self._update_at_ctx_entry_ui(mode)

    def _on_at_ctx_change(self, _event: object = None) -> None:
        mode = self._selected_at_ctx_mode()
        self._update_at_ctx_entry_ui(mode)
        _saved_mode, resolved = set_forced_context(mode, custom_tokens=self._at_saved_custom_ctx)
        hint = "Auto" if resolved is None else f"{resolved} Tokens"
        self.status_var.set(
            f"AutoTuner-Kontext auf '{hint}' gesetzt – klicke 'Modell / GPU im AutoTuner laden' zum Anwenden."
        )
        if mode == "custom":
            self._at_ctx_custom_entry.focus_set()

    def _on_at_ctx_custom_commit(self, _event: object = None) -> int | None:
        if self._selected_at_ctx_mode() != "custom":
            return None
        parsed = try_parse_context_tokens(self._at_ctx_custom_var.get())
        if parsed is None:
            self._at_ctx_custom_var.set(str(self._at_saved_custom_ctx))
            return None
        self._at_saved_custom_ctx = parsed
        self._at_ctx_custom_var.set(str(parsed))
        set_forced_context("custom", custom_tokens=parsed)
        self.status_var.set(
            f"Benutzerdefinierter Kontext auf {parsed} Tokens gesetzt – klicke 'Modell / GPU im AutoTuner laden'."
        )
        return parsed

    def _resolve_at_target_model(self) -> AutoTunerModel | None:
        mid = self._selected_at_model_id()
        if not mid or mid == AUTOTUNER_ACTIVE_MODEL_SENTINEL:
            mid = self._at_last_status.active_model
        if not mid:
            return None
        for m in self._at_models_cache:
            if m.id == mid:
                return m
        return None

    def _selected_at_thinking_level(self) -> str:
        caps = self._at_think_caps
        if not caps.supports_thinking:
            return "default"
        idx = int(round(self._at_think_idx_var.get()))
        idx = max(0, min(len(caps.levels) - 1, idx))
        return caps.levels[idx]

    def _sync_at_thinking_from_settings(self) -> None:
        try:
            saved = get_forced_thinking()
        except OSError:
            saved = "default"
        self._apply_at_thinking_caps(self._at_think_caps, preferred_level=saved)

    def _on_at_model_combo_select(self, _event: object = None) -> None:
        self._refresh_at_thinking_capabilities()

    def _refresh_at_thinking_capabilities(self) -> None:
        target = self._resolve_at_target_model()
        caps = detect_model_thinking_capabilities(target)
        try:
            preferred = get_forced_thinking()
        except OSError:
            preferred = self._selected_at_thinking_level()
        self._apply_at_thinking_caps(caps, preferred_level=preferred)

    def _apply_at_thinking_caps(
        self, caps: ThinkingCapabilities, *, preferred_level: str = "default"
    ) -> None:
        self._at_think_caps = caps
        self._at_think_updating = True
        try:
            if not caps.supports_thinking or len(caps.levels) <= 1:
                self._at_think_scale.configure(from_=0, to=1)
                self._at_think_idx_var.set(0.0)
                self._at_think_scale.state(["disabled"])
                self._at_think_val_var.set("Aus" if not caps.supports_thinking else "Default")
            else:
                self._at_think_scale.state(["!disabled"])
                self._at_think_scale.configure(from_=0, to=len(caps.levels) - 1)
                target_lvl = preferred_level
                if target_lvl not in caps.levels:
                    resolved = caps.resolve_slot(target_lvl)
                    target_lvl = resolved if resolved is not None else caps.levels[0]
                idx = caps.levels.index(target_lvl)
                self._at_think_idx_var.set(float(idx))
                self._at_think_val_var.set(THINKING_LEVEL_LABELS.get(target_lvl, target_lvl))
        finally:
            self._at_think_updating = False
        self._render_at_think_pills()

    def _on_at_think_scale_drag(self, raw_val: str) -> None:
        if self._at_think_updating or not self._at_think_caps.supports_thinking:
            return
        caps = self._at_think_caps
        idx = max(0, min(len(caps.levels) - 1, int(round(float(raw_val)))))
        lvl = caps.levels[idx]
        self._at_think_updating = True
        try:
            self._at_think_idx_var.set(float(idx))
        finally:
            self._at_think_updating = False
        label = THINKING_LEVEL_LABELS.get(lvl, lvl)
        if self._at_think_val_var.get() != label:
            self._at_think_val_var.set(label)
            set_forced_thinking(lvl)
            self._render_at_think_pills()
            self.status_var.set(
                f"AutoTuner-Thinking auf '{label}' gesetzt – klicke 'Modell / GPU im AutoTuner laden' zum Anwenden."
            )

    def _jump_at_thinking_level(self, level: str) -> None:
        caps = self._at_think_caps
        if not caps.supports_thinking or level not in caps.levels:
            return
        idx = caps.levels.index(level)
        self._at_think_updating = True
        try:
            self._at_think_idx_var.set(float(idx))
        finally:
            self._at_think_updating = False
        label = THINKING_LEVEL_LABELS.get(level, level)
        self._at_think_val_var.set(label)
        set_forced_thinking(level)
        self._render_at_think_pills()
        self.status_var.set(
            f"AutoTuner-Thinking auf '{label}' gesetzt – klicke 'Modell / GPU im AutoTuner laden' zum Anwenden."
        )

    def _render_at_think_pills(self) -> None:
        frame = self._at_think_pills_frame
        for child in frame.winfo_children():
            child.destroy()

        caps = self._at_think_caps
        if self._dark_mode:
            frame_bg = "#1c1c1c"
            pill_bg, pill_fg = "#2a2d35", "#e2e8f0"
            act_bg, act_fg = "#0284c7", "#ffffff"
            dis_fg = "#64748b"
            hint_fg = "#94a3b8"
        else:
            frame_bg = "#fafafa"
            pill_bg, pill_fg = "#e2e8f0", "#1e293b"
            act_bg, act_fg = "#005fb8", "#ffffff"
            dis_fg = "#94a3b8"
            hint_fg = "#64748b"

        if not caps.supports_thinking:
            tk.Label(
                frame,
                text="Kein Thinking unterstützt",
                bg=frame_bg,
                fg=hint_fg,
                font=("Segoe UI", 8, "italic"),
            ).pack(side=tk.LEFT)
            return

        current = self._selected_at_thinking_level()
        for slot in caps.display_slots:
            resolved = caps.resolve_slot(slot)
            text = THINKING_LEVEL_LABELS.get(slot, slot)
            if resolved is not None:
                is_active = resolved == current
                lbl = tk.Label(
                    frame,
                    text=text,
                    bg=act_bg if is_active else pill_bg,
                    fg=act_fg if is_active else pill_fg,
                    font=("Segoe UI", 8, "bold" if is_active else "normal"),
                    padx=7,
                    pady=1,
                    cursor="hand2",
                )
                lbl.pack(side=tk.LEFT, padx=(0, 4))

                def _on_pill_click(_e: object, target_lvl: str = resolved) -> None:
                    self._jump_at_thinking_level(target_lvl)

                lbl.bind("<Button-1>", _on_pill_click)
            else:
                lbl = tk.Label(
                    frame,
                    text=text,
                    bg=frame_bg,
                    fg=dis_fg,
                    font=("Segoe UI", 8, "overstrike"),
                    padx=4,
                    pady=1,
                )
                lbl.pack(side=tk.LEFT, padx=(0, 3))

        if caps.is_binary:
            suffix = "(binär)" if caps.can_disable else "(immer aktiv)"
            tk.Label(
                frame,
                text=suffix,
                bg=frame_bg,
                fg=hint_fg,
                font=("Segoe UI", 8),
                padx=4,
            ).pack(side=tk.LEFT)

    def _activate_autotuner_quick(self) -> None:
        model_id = self._selected_at_model_id() or AUTOTUNER_ACTIVE_MODEL_SENTINEL
        prof = LLMProfile.from_preset("AutoTuner (Live)", "autotuner")
        prof.model = model_id
        prof.delegate_sampling = True
        self.store.upsert(prof)
        self.store.active = prof.name
        self.store.save()
        write_control_file(prof, self.control_path)
        self._refresh_profile_list()
        active_hint = (
            self._at_last_status.alias or self._at_last_status.active_model or model_id
            if model_id == AUTOTUNER_ACTIVE_MODEL_SENTINEL
            else model_id
        )
        self.status_var.set(
            f"AutoTuner aktiv ({active_hint}) – Temp/Sampling kommen direkt vom AutoTuner!"
        )

    def _switch_autotuner_model_threaded(self) -> None:
        model_id = self._selected_at_model_id()
        if (not model_id or model_id == AUTOTUNER_ACTIVE_MODEL_SENTINEL) and (
            self._at_last_status.active_model
        ):
            model_id = self._at_last_status.active_model
        if not model_id or model_id == AUTOTUNER_ACTIVE_MODEL_SENTINEL:
            messagebox.showinfo(
                "Modell wählen",
                "Bitte im AutoTuner-Dropdown ein konkretes GGUF-Modell auswählen, das geladen werden soll.",
            )
            return
        runtime_id = self._selected_at_runtime_id()
        device_target = self._selected_at_device_target()
        ctx_mode = self._selected_at_ctx_mode()
        custom_tok: int | None = None
        if ctx_mode == "custom":
            parsed = try_parse_context_tokens(self._at_ctx_custom_var.get())
            if parsed is None:
                messagebox.showerror(
                    "Kontext-Limit",
                    f"Bitte eine gültige Token-Zahl zwischen {MIN_CUSTOM_CTX} und {MAX_CUSTOM_CTX} "
                    "(z. B. 24576 oder 24k) eingeben.",
                )
                return
            self._at_saved_custom_ctx = parsed
            self._at_ctx_custom_var.set(str(parsed))
            custom_tok = parsed
        ctx_label = (
            f"{custom_tok}"
            if ctx_mode == "custom" and custom_tok is not None
            else self._at_ctx_var.get().strip()
        )
        think_level = self._selected_at_thinking_level()
        think_label = THINKING_LEVEL_LABELS.get(think_level, think_level)
        self._at_status_var.set(
            f"AutoTuner: Lade '{model_id}' auf {device_target} (Ctx: {ctx_label}, Thinking: {think_label}) …"
        )
        self.status_var.set(
            f"Wechsle AutoTuner-Modell auf {model_id} (Gerät: {device_target}, Kontext: {ctx_label}, Thinking: {think_label}) …"
        )

        def _worker() -> None:
            try:
                switch_model(
                    model_id,
                    runtime_id=runtime_id,
                    device_target=device_target,
                    ctx_mode=ctx_mode,
                    ctx_tokens=custom_tok,
                    thinking_level=think_level,
                )
                self._ui_call(self._refresh_autotuner_threaded)
                self._ui_call(
                    self.status_var.set,
                    f"AutoTuner-Modell '{model_id}' auf {device_target} (Ctx: {ctx_label}, Thinking: {think_label}) ist bereit!",
                )
            except Exception as exc:  # noqa: BLE001
                err = str(exc)[:300]
                self._ui_call(messagebox.showerror, "AutoTuner Modellwechsel", err)
                self._ui_call(self._refresh_autotuner_threaded)

        threading.Thread(target=_worker, daemon=True).start()

    def _stop_autotuner_model_threaded(self) -> None:
        force = False
        if self._at_last_status.managed_by == "manual":
            if not messagebox.askyesno(
                "Manuell gestartetes Modell stoppen?",
                f"Das Modell '{self._at_last_status.alias or self._at_last_status.active_model}' "
                "wurde manuell im AutoTuner gestartet.\n\nWirklich über die Control API stoppen?",
            ):
                return
            force = True
        self.status_var.set("Stoppe aktives AutoTuner-Modell …")

        def _worker() -> None:
            try:
                stop_model(force=force)
                self._ui_call(self._refresh_autotuner_threaded)
                self._ui_call(self.status_var.set, "AutoTuner-Modell gestoppt.")
            except Exception as exc:  # noqa: BLE001
                err = str(exc)[:300]
                self._ui_call(messagebox.showerror, "AutoTuner Stop", err)
                self._ui_call(self._refresh_autotuner_threaded)

        threading.Thread(target=_worker, daemon=True).start()

    def _update_sampling_entry_states(self) -> None:
        state = tk.DISABLED if self._delegate_sampling_var.get() else tk.NORMAL
        for ent in self._sampling_entries.values():
            ent.configure(state=state)

    # ----- API Profile Actions --------------------------------------------- #

    def _refresh_profile_list(self) -> None:
        self.profile_listbox.delete(0, tk.END)
        for name in self.store.names():
            marker = " ★" if name == self.store.active else ""
            self.profile_listbox.insert(tk.END, f"{name}{marker}")
        active = self.store.get_active()
        if active:
            self._active_llm_var.set(
                f"Aktives LLM: {active.name} ({active.model or active.provider})"
            )
        else:
            self._active_llm_var.set("Aktives LLM: .env Standard")

    def _on_profile_select(self, _event: object) -> None:
        sel = self.profile_listbox.curselection()
        if not sel:
            return
        name = self.profile_listbox.get(sel[0]).removesuffix(" ★")
        prof = self.store.profiles.get(name)
        if not prof:
            return
        self._profile_vars["name"].set(prof.name)
        preset = PROVIDERS.get(prof.provider)
        self._profile_vars["provider"].set(
            f"{preset.id}  ({preset.label})" if preset else prof.provider
        )
        self._profile_vars["api_key"].set(prof.api_key)
        self._profile_vars["endpoint"].set(prof.endpoint)
        self._profile_vars["model"].set(prof.model)
        self._profile_vars["temperature"].set(str(prof.temperature))
        self._profile_vars["top_p"].set(str(prof.top_p))
        self._profile_vars["max_tokens"].set(str(prof.max_tokens))
        self._profile_vars["timeout"].set(str(prof.timeout))
        self._profile_vars["use_system_role"].set(prof.use_system_role)
        self._delegate_sampling_var.set(prof.delegate_sampling)
        self._update_sampling_entry_states()
        if preset:
            self._model_combo["values"] = list(preset.model_suggestions)

    def _get_provider_id(self) -> str:
        raw = str(self._profile_vars["provider"].get())
        return raw.split("  (")[0] if "  (" in raw else raw

    def _on_provider_change(self, _event: object) -> None:
        preset = PROVIDERS.get(self._get_provider_id())
        if not preset:
            return
        if preset.base_url:
            self._profile_vars["endpoint"].set(preset.base_url)
        self._profile_vars["max_tokens"].set(str(preset.max_tokens_default))
        self._profile_vars["timeout"].set(str(preset.timeout_default))
        self._profile_vars["use_system_role"].set(preset.supports_system_role)
        self._delegate_sampling_var.set(preset.id == "autotuner")
        self._update_sampling_entry_states()
        self._model_combo["values"] = list(preset.model_suggestions)
        self._profile_vars["model"].set(
            preset.model_suggestions[0] if preset.model_suggestions else ""
        )

    def _toggle_key_visibility(self) -> None:
        self._api_key_entry.configure(show="" if self._show_key_var.get() else "*")

    def _new_profile(self) -> None:
        preset = PROVIDERS["local"]
        self._profile_vars["name"].set("Neues Profil")
        self._profile_vars["provider"].set(f"{preset.id}  ({preset.label})")
        self._profile_vars["api_key"].set("")
        self._profile_vars["endpoint"].set(preset.base_url)
        self._profile_vars["model"].set("local-model")
        self._profile_vars["temperature"].set("0.75")
        self._profile_vars["top_p"].set("0.92")
        self._profile_vars["max_tokens"].set(str(preset.max_tokens_default))
        self._profile_vars["timeout"].set(str(preset.timeout_default))
        self._profile_vars["use_system_role"].set(True)
        self.profile_listbox.selection_clear(0, tk.END)

    def _collect_profile(self) -> LLMProfile | None:
        name = str(self._profile_vars["name"].get()).strip()
        if not name:
            messagebox.showerror("Fehler", "Profil-Name darf nicht leer sein.")
            return None
        provider_id = self._get_provider_id()
        try:
            temp = float(str(self._profile_vars["temperature"].get()))
            top_p = float(str(self._profile_vars["top_p"].get()))
            max_tok = int(str(self._profile_vars["max_tokens"].get()))
            timeout = float(str(self._profile_vars["timeout"].get()))
        except ValueError:
            messagebox.showerror("Fehler", "Numerische Felder müssen gültige Zahlen sein.")
            return None
        preset = PROVIDERS.get(provider_id, PROVIDERS["custom"])
        if preset.transport == TRANSPORT_GOOGLE_NATIVE:
            max_tok = max(512, max_tok)
        model = str(self._profile_vars["model"].get()).strip()
        model = normalize_model_id(model, provider=provider_id) if model else model
        return LLMProfile(
            name=name,
            provider=preset.id,
            api_key=str(self._profile_vars["api_key"].get()).strip(),
            endpoint=str(self._profile_vars["endpoint"].get()).strip(),
            model=model,
            max_tokens=max_tok,
            temperature=temp,
            top_p=top_p,
            timeout=timeout,
            use_system_role=bool(self._profile_vars["use_system_role"].get()),
            send_repeat_penalty=preset.send_repeat_penalty,
            send_llama_extras=preset.send_llama_extras,
            repeat_penalty=1.15,
            delegate_sampling=bool(self._delegate_sampling_var.get()),
        )

    def _save_profile(self) -> None:
        prof = self._collect_profile()
        if prof is None:
            return
        self.store.upsert(prof)
        self.store.save()
        self._refresh_profile_list()
        self.status_var.set(f"Profil '{prof.name}' gespeichert.")

    def _delete_profile(self) -> None:
        sel = self.profile_listbox.curselection()
        if not sel:
            return
        name = self.profile_listbox.get(sel[0]).removesuffix(" ★")
        if messagebox.askyesno("Löschen", f"Profil '{name}' wirklich löschen?"):
            self.store.delete(name)
            self.store.save()
            self._refresh_profile_list()
            self.status_var.set(f"Profil '{name}' gelöscht.")

    def _activate_profile(self) -> None:
        prof = self._collect_profile()
        if prof is None:
            return
        self.store.upsert(prof)
        self.store.active = prof.name
        self.store.save()
        write_control_file(prof, self.control_path)
        self._refresh_profile_list()
        self.status_var.set(
            f"Profil '{prof.name}' aktiviert – Bot übernimmt es beim nächsten Request."
        )

    def _load_models_threaded(self) -> None:
        prof = self._collect_profile()
        if prof is None:
            return
        api_key = prof.resolve_api_key()
        if not api_key and prof.provider not in LOCAL_PROVIDER_IDS:
            messagebox.showwarning(
                "API-Key fehlt", "Kein API-Key eingetragen oder in .env gefunden."
            )
            return
        endpoint = prof.effective_endpoint()
        if not endpoint:
            messagebox.showwarning("Endpoint fehlt", "Kein Endpoint gesetzt.")
            return
        self.status_var.set("Lade Modelle …")
        threading.Thread(
            target=self._fetch_models, args=(endpoint, api_key, prof.transport()), daemon=True
        ).start()

    def _fetch_models(self, endpoint: str, api_key: str, transport: str) -> None:
        try:
            url, headers = build_models_request(endpoint, api_key, transport)
            models: list[str] = []
            page_token = ""
            while True:
                page_url = url
                if transport == TRANSPORT_GOOGLE_NATIVE:
                    query = {"pageSize": "1000"}
                    if page_token:
                        query["pageToken"] = page_token
                    page_url += "?" + urllib.parse.urlencode(query)
                req = urllib.request.Request(page_url, headers=headers)
                with urllib.request.urlopen(req, timeout=20) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                models.extend(parse_models_for_transport(raw, transport))
                if transport != TRANSPORT_GOOGLE_NATIVE:
                    break
                page_token = json.loads(raw).get("nextPageToken", "")
                if not page_token:
                    break
            models = sorted(set(models))
        except Exception as exc:  # noqa: BLE001
            err_text = str(exc)[:300]
            self._ui_call(self._models_load_failed, err_text)
            return
        self._ui_call(self._models_loaded, models)

    def _models_load_failed(self, msg: str) -> None:
        messagebox.showerror("Modelle laden", msg)
        self.status_var.set("Modelle laden fehlgeschlagen.")

    def _models_loaded(self, models: list[str]) -> None:
        self._model_combo["values"] = models
        if models:
            self._model_combo.set(models[0])
        self.status_var.set(f"{len(models)} Modelle geladen.")

    # ----- SSH Tunnel ------------------------------------------------------ #

    def _browse_identity(self) -> None:
        path = filedialog.askopenfilename(title="SSH Identity File wählen")
        if path:
            self._ssh_vars["identity_file"].set(path)

    def _ssh_start(self) -> None:
        if self._ssh_proc is not None:
            return
        try:
            cfg = SSHTunnelConfig(
                host=self._ssh_vars["host"].get().strip(),
                user=self._ssh_vars["user"].get().strip(),
                ssh_port=int(self._ssh_vars["ssh_port"].get() or 22),
                identity_file=self._ssh_vars["identity_file"].get().strip(),
                local_port=int(self._ssh_vars["local_port"].get() or 1235),
                remote_host=self._ssh_vars["remote_host"].get().strip() or "127.0.0.1",
                remote_port=int(self._ssh_vars["remote_port"].get() or 1235),
            )
            args = build_ssh_tunnel_command(cfg)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("SSH-Tunnel", str(exc))
            return
        try:
            kwargs: dict[str, Any] = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.PIPE,
                "text": True,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                kwargs["start_new_session"] = True
            self._ssh_proc = subprocess.Popen(args, **kwargs)
            self._ssh_status_var.set(f"Aktiv: 127.0.0.1:{cfg.local_port} → {cfg.host}")
        except OSError as exc:
            messagebox.showerror("SSH-Tunnel", str(exc))

    def _ssh_stop(self) -> None:
        if self._ssh_proc is None:
            return
        try:
            if sys.platform == "win32":
                self._ssh_proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                os.killpg(os.getpgid(self._ssh_proc.pid), signal.SIGTERM)
            self._ssh_proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            try:
                self._ssh_proc.kill()
            except OSError:
                pass
        self._ssh_proc = None
        self._ssh_status_var.set("Tunnel: inaktiv")

    # ----- Bot Prozess ----------------------------------------------------- #

    def _start_bot(self) -> None:
        if self._bot_running:
            return
        if self._preview_overlay.running:
            self._preview_overlay.stop()
            self._preview_btn.config(text="Offline-Vorschau-Server starten")
        python = find_bot_python(self._custom_python)
        active = self.store.get_active()
        if active is not None:
            write_control_file(active, self.control_path)
        env = os.environ.copy()
        env["PANDABOT_GUI_CONTROL"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["LLM_BACKEND"] = "local"

        kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": env,
            "cwd": str(REPO_ROOT),
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            )
        else:
            kwargs["start_new_session"] = True
        try:
            self._bot_proc = subprocess.Popen([python, str(REPO_ROOT / "pandabot.py")], **kwargs)
        except OSError as exc:
            messagebox.showerror("Bot starten", str(exc))
            return

        self._bot_running = True
        self._bot_start_btn.config(state=tk.DISABLED)
        self._bot_stop_btn.config(state=tk.NORMAL)
        self._bot_status_var.set(f"Bot läuft (PID {self._bot_proc.pid})")
        threading.Thread(target=self._read_bot_output, daemon=True).start()

    def _read_bot_output(self) -> None:
        if self._bot_proc is None or self._bot_proc.stdout is None:
            return
        for line in self._bot_proc.stdout:
            self._ui_call(self._append_log, line.rstrip("\n\r"))
        self._ui_call(self._bot_ended)

    def _append_log(self, line: str) -> None:
        self._log_text.configure(state=tk.NORMAL)
        self._log_text.insert(tk.END, line + "\n")
        self._log_text.see(tk.END)
        self._log_text.configure(state=tk.DISABLED)

    def _clear_log(self) -> None:
        self._log_text.configure(state=tk.NORMAL)
        self._log_text.delete("1.0", tk.END)
        self._log_text.configure(state=tk.DISABLED)

    def _bot_ended(self) -> None:
        self._bot_running = False
        self._bot_start_btn.config(state=tk.NORMAL)
        self._bot_stop_btn.config(state=tk.DISABLED)
        self._bot_status_var.set("Bot: gestoppt")
        self._bot_proc = None

    def _stop_bot(self) -> None:
        if self._bot_proc is None:
            return
        try:
            if self._bot_proc.stdin is not None:
                self._bot_proc.stdin.close()
        except OSError:
            pass
        if sys.platform != "win32":
            try:
                os.killpg(os.getpgid(self._bot_proc.pid), signal.SIGTERM)
            except (OSError, ProcessLookupError):
                pass
        try:
            self._bot_proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                self._bot_proc.kill()
            except OSError:
                pass
        self._bot_ended()

    @staticmethod
    def _set_text_widget(widget: tk.Text, value: str) -> None:
        widget.delete("1.0", tk.END)
        widget.insert("1.0", value)

    def _on_close(self) -> None:
        self._closing = True
        if self._bot_running:
            self._stop_bot()
        self._preview_overlay.stop()
        self._ssh_stop()
        self.root.destroy()


def main() -> None:
    custom_python = None
    for i, arg in enumerate(sys.argv):
        if arg == "--python" and i + 1 < len(sys.argv):
            custom_python = sys.argv[i + 1]
    try:
        root = tk.Tk()
        app = PandaBotGUI(root)
        app._custom_python = custom_python
        root.mainloop()
    except Exception as exc:  # noqa: BLE001
        try:
            err_root = tk.Tk()
            err_root.withdraw()
            messagebox.showerror(
                "DaWastehBot GUI Startfehler",
                f"Die GUI konnte nicht gestartet werden:\n\n{exc}",
            )
            err_root.destroy()
        except Exception:  # noqa: BLE001
            raise exc from None


if __name__ == "__main__":
    main()
