"""Tests für persona.py und conversation.py (Presets, Follow-Up, Fragen-Bremse, Anti-Repeat)."""

from __future__ import annotations

from pathlib import Path

from conversation import (
    BotPersistentState,
    FollowUpTracker,
    KnownBotsFilter,
    QuestionFatigueGuard,
)
from persona import (
    PERSONA_PRESETS,
    PersonaConfig,
    PersonaStore,
    apply_preset,
    build_persona_system_prompt,
)


class TestPersonaSystem:
    def test_all_five_presets_apply_cleanly(self) -> None:
        base = PersonaConfig(bot_name="DaWastehBot", streamer_facts="Fakt 1")
        assert len(PERSONA_PRESETS) == 5
        for pid in PERSONA_PRESETS:
            updated = apply_preset(base, pid)
            assert updated.preset_id == pid
            assert updated.bot_name == "DaWastehBot"
            assert updated.streamer_facts == "Fakt 1"

    def test_store_save_and_hot_reload(self, tmp_path: Path) -> None:
        path = tmp_path / "persona.json"
        store = PersonaStore(path)
        cfg = apply_preset(store.config, "tech_nerd")
        cfg.humor_level = 85
        store.save(cfg)

        reloaded = PersonaStore(path)
        assert reloaded.config.preset_id == "tech_nerd"
        assert reloaded.config.humor_level == 85

    def test_prompt_enforces_lurker_security_and_no_question(self) -> None:
        prompt = build_persona_system_prompt(
            PersonaConfig(bot_name="PandaBot"),
            channel_name="DaWasteh",
            game="Coding",
            clean_title="Bot Overhaul",
            force_no_question=True,
            callable_commands=[("git", "!git", "GitHub Repo Link")],
            can_research=True,
            can_draw=True,
        )
        assert "LURKER-REGEL" in prompt
        assert "SICHERHEITS-REGEL" in prompt
        assert "KEINE Gegenfrage" in prompt
        assert '<trigger_command id="ID"/>' in prompt
        assert "<research" in prompt
        assert "<draw" in prompt


class TestConversationFlow:
    def test_persistent_anti_repeat_survives_restart(self, tmp_path: Path) -> None:
        path = tmp_path / "_bot_state.json"
        s1 = BotPersistentState(path)
        s1.remember("Was zockt ihr denn heute Abend alle so?", persist=True)
        a1 = s1.next_idle_angle()
        a2 = s1.next_idle_angle()
        assert a1 != a2

        # Simulierter Bot-Neustart:
        s2 = BotPersistentState(path)
        assert s2.is_repeat("Was zockt ihr denn heute Abend alle so?") is True
        assert s2.is_opener_repeat("Was zockt ihr denn heute Abend eigentlich?") is True
        assert s2.is_repeat("Ganz frische Aussage über llama.cpp!") is False

    def test_question_fatigue_guard_stops_interview_loop(self) -> None:
        guard = QuestionFatigueGuard()
        assert guard.should_forbid_question("selten") is False
        guard.record_bot_reply("Das klingt cool, zockst du das oft?")
        assert guard.should_forbid_question("selten") is True
        assert guard.should_forbid_question("nie") is True

        stripped = guard.strip_filler_question(
            "Rust ist echt flott beim Kompilieren wenn erstmal alles passt. Was meinst du dazu?",
            force_no_question=True,
        )
        assert not stripped.endswith("?")
        assert "Rust" in stripped

    def test_followup_window_and_twitch_reply(self) -> None:
        ft = FollowUpTracker(max_followup_turns=2)
        ft.mark_bot_spoke(
            target_user_id="42", bot_text="Hast du das neue Update schon getestet?", now=100.0
        )

        # Gleicher User antwortet nach 15s ohne @Mention -> folgt!
        ok, reason = ft.should_engage(
            user_id="42",
            text="Ja klar, läuft richtig flüssig!",
            bot_trigger_names={"pandabot"},
            is_reply_to_bot=False,
            engagement_mode="follow_up",
            follow_up_window_s=75,
            proactive_cooldown_s=300,
            now=115.0,
        )
        assert ok is True and reason == "follow_up"

        # Anderer User antwortet auf offene Bot-Frage -> folgt!
        ok2, reason2 = ft.should_engage(
            user_id="99",
            text="Bei mir crasht es leider noch.",
            bot_trigger_names={"pandabot"},
            is_reply_to_bot=False,
            engagement_mode="follow_up",
            follow_up_window_s=75,
            proactive_cooldown_s=300,
            now=120.0,
        )
        assert ok2 is True and reason2 == "follow_up_answer"

        # @Erwähnung an einen anderen User -> NICHT einmischen!
        ok3, _ = ft.should_engage(
            user_id="42",
            text="@Freak288 schau mal kurz rüber",
            bot_trigger_names={"pandabot"},
            is_reply_to_bot=False,
            engagement_mode="follow_up",
            follow_up_window_s=75,
            proactive_cooldown_s=300,
            now=125.0,
        )
        assert ok3 is False

        # Native Twitch-Reply zählt sogar im mentions_only Modus!
        ok4, reason4 = ft.should_engage(
            user_id="77",
            text="Genau das meinte ich!",
            bot_trigger_names={"pandabot"},
            is_reply_to_bot=True,
            engagement_mode="mentions_only",
            follow_up_window_s=75,
            proactive_cooldown_s=300,
            now=500.0,
        )
        assert ok4 is True and reason4 == "twitch_reply"

    def test_known_bots_filter(self) -> None:
        assert KnownBotsFilter.is_ignored_bot(login="Nightbot") is True
        assert KnownBotsFilter.is_ignored_bot(display_name="StreamElements") is True
        assert KnownBotsFilter.is_ignored_bot(login="DaWasteh") is False
