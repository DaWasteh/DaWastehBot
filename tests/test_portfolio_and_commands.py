"""Tests für user_portfolio.py (uservault v2) und commands_engine.py (Auto-Commands, Raids, Sound Alerts)."""

from __future__ import annotations

import random
from pathlib import Path

from commands_engine import (
    CommandEngine,
    RulesStore,
    parse_sound_alert_message,
)
from user_portfolio import UserPortfolioStore


class TestUserPortfolioV2:
    def test_backward_compatible_read_and_manual_notes_preserved(self, tmp_path: Path) -> None:
        # Simuliere bestehende v1-Datei wie in uservault/
        legacy = tmp_path / "11512258.md"
        legacy.write_text(
            "# User-Gedächtnis: Freak288\n\n"
            "- Twitch-User-ID: 11512258\n"
            "- Anzeigename zuletzt gesehen: Freak288\n"
            "- Interaktionen: 61\n"
            "## Notizen\n"
            "- Locker, Du-Form.\n",
            encoding="utf-8",
        )
        store = UserPortfolioStore(tmp_path)
        p = store.get_portfolio("11512258")
        assert p is not None
        assert p.display_name == "Freak288"
        assert p.interactions == 61

        # Manuelle Streamer-Notiz hinzufügen
        store.save_manual_notes("11512258", "Freak288", "Stammgast seit Tag 1, liebt Linux")
        # Auto-Konsolidierung überschreibt NUR ## Notizen, NICHT Streamer-Notizen!
        store.rewrite_notes("11512258", "Freak288", "- Mag Python und Retro-Spiele")
        p2 = store.get_portfolio("11512258")
        assert p2 is not None
        assert "Stammgast seit Tag 1, liebt Linux" in p2.manual_notes
        assert any("Python" in n for n in p2.auto_notes)
        ctx = store.prompt_context("11512258", "Freak288")
        assert "[Streamer-Hinweis] Stammgast seit Tag 1, liebt Linux" in ctx

    def test_reliable_consolidation_trigger_and_raid_heat_tracking(self, tmp_path: Path) -> None:
        store = UserPortfolioStore(tmp_path)
        for i in range(5):
            store.observe_chat(
                "555",
                "Klara",
                login="klara",
                text=f"Ich arbeite gerade an meinem Python Projekt Nummer {i}",
                roles=["VIP"],
            )
        assert store.needs_consolidation("555", "Klara") is True

        store.record_raid("555", "Klara", viewers=18, game="Just Chatting", login="klara")
        store.record_heat_click("555", "Klara")
        p = store.get_portfolio("555")
        assert p is not None
        assert "VIP" in p.roles and "Raider" in p.roles
        assert p.raids_count == 1
        assert p.last_raid_game == "Just Chatting"
        assert p.heat_clicks == 1


class TestCommandsAndAddons:
    def test_git_rule_matches_question_and_respects_cooldown(self, tmp_path: Path) -> None:
        store = RulesStore(tmp_path / "bot_rules.json")
        engine = CommandEngine(store)

        # Normale Frage nach dem Repo/Git -> triggert !git!
        rule = engine.match_chat_rule("Hey, wo finde ich dein Git Repo zum Bot?", "u1", now=100.0)
        assert rule is not None
        assert rule.command == "!git"

        # Sofort danach greift der globale Cooldown
        assert engine.match_chat_rule("Hast du nen Github Link?", "u2", now=110.0) is None

        # Nach Ablauf des Cooldowns wieder erlaubt
        rule2 = engine.match_chat_rule("Hast du nen Github Link?", "u2", now=160.0)
        assert rule2 is not None and rule2.command == "!git"

    def test_ai_command_tag_respects_allowlist(self, tmp_path: Path) -> None:
        store = RulesStore(tmp_path / "bot_rules.json")
        engine = CommandEngine(store)

        cleaned, rule = engine.resolve_ai_command_tag(
            'Klar, hier ist der Link! <trigger_command id="git"/>', "u9", now=200.0
        )
        assert cleaned == "Klar, hier ist der Link!"
        assert rule is not None and rule.command == "!git"

        # Nicht erlaubte/unbekannte ID wird ignoriert
        _, bad = engine.resolve_ai_command_tag('<trigger_command id="ban"/>', "u9", now=300.0)
        assert bad is None

    def test_raid_commands_allow_only_bang_never_slash(self, tmp_path: Path) -> None:
        store = RulesStore(tmp_path / "bot_rules.json")
        store.config.raid.chat_commands = ["!so @{user}", "/shoutout @{user}", "/ban @{user}"]
        engine = CommandEngine(store)

        cmds = engine.format_raid_commands(
            raider_name="CoolStreamer", raider_login="coolstreamer", viewers=15, game="Minecraft"
        )
        assert cmds == ["!so @coolstreamer"]

    def test_sound_alerts_parser_en_and_de(self, tmp_path: Path) -> None:
        ev_en = parse_sound_alert_message(
            "soundalerts",
            "SoundAlerts",
            "Freak288 played Bruh Sound for 100 Bits!",
            ["soundalerts"],
        )
        assert ev_en is not None
        assert ev_en.viewer == "Freak288"
        assert ev_en.sound_name == "Bruh Sound"

        ev_de = parse_sound_alert_message(
            "soundalerts",
            "SoundAlerts",
            "DaWasteh hat Airhorn für 50 Kanalpunkte abgespielt!",
            ["soundalerts"],
        )
        assert ev_de is not None
        assert ev_de.viewer == "DaWasteh"
        assert ev_de.sound_name == "Airhorn"

        assert (
            parse_sound_alert_message("normaluser", "NormalUser", "Alice played X", ["soundalerts"])
            is None
        )

        engine = CommandEngine(RulesStore(tmp_path / "r.json"))
        rng = random.Random(1)
        assert engine.should_react_to_sound_alert(now=100.0, rng=rng) in (True, False)
