"""Unit and offline fixture regression tests for the minigame event."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np

from src.event import ACTIVE_EVENT_ID, load_event_module
from src.event.ports import EventRecognitionError
from src.event.events.minigame import (
    MinigameAction,
    MinigameEventBot,
    MinigameEventConfig,
    MinigameObservation,
    MinigameObserver,
    MinigamePolicy,
    MinigameScreenState,
    load_event_config,
    load_screen_layout,
)

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PATH = ROOT / "tests/fixtures/event/minigame_ko_en_20261211.npz"


class FakeClock:
    """Deterministic monotonic clock for policy and bot tests."""

    def __init__(self, initial: float = 0.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestMinigameEventRegistryAndConfig(unittest.TestCase):
    def test_load_event_module_resolves_minigame(self):
        module = load_event_module(ACTIVE_EVENT_ID)
        self.assertIs(module.MinigameEventBot, MinigameEventBot)
        self.assertIs(module.MinigamePolicy, MinigamePolicy)

    def test_load_event_module_rejects_invalid_ids(self):
        for bad_id in ("", "../secret", "a/b", "a\\b", "a.b", "123invalid"):
            with self.subTest(bad_id=bad_id), self.assertRaises(ValueError):
                load_event_module(bad_id)

    def test_load_default_config_and_layout(self):
        config = load_event_config()
        self.assertEqual(config.event_id, "minigame")
        self.assertTrue(config.enabled)
        self.assertTrue(config.auto_fever)
        self.assertEqual(config.bag_check_interval_sec, 300.0)
        self.assertEqual(config.poll_interval_sec, 2.0)
        self.assertEqual(config.fever_rest_backoff_sec, 20.0)
        self.assertEqual(config.bag_transition_timeout_sec, 5.0)
        self.assertEqual(config.upgrade_retry_sell_count, 3)
        self.assertEqual(config.challenge_retry_upgrade_count, 1)
        self.assertEqual(config.max_consecutive_unknown, 5)
        self.assertIsNone(config.end_time)

        layout = load_screen_layout()
        self.assertEqual(layout["reference_resolution"], [1280, 720])
        self.assertIn("markers", layout)
        self.assertIn("color_regions", layout)
        self.assertIn("points", layout)

    def test_config_validation_rejects_non_positive_intervals(self):
        with self.assertRaises(ValueError):
            MinigameEventConfig(bag_check_interval_sec=0)
        with self.assertRaises(ValueError):
            MinigameEventConfig(poll_interval_sec=-1)
        with self.assertRaises(ValueError):
            MinigameEventConfig(bag_transition_timeout_sec=0)
        with self.assertRaises(ValueError):
            MinigameEventConfig(mission_tap_count=-1)
        with self.assertRaises(ValueError):
            MinigameEventConfig(mission_tap_interval_sec=0)
        with self.assertRaises(ValueError):
            MinigameEventConfig(max_consecutive_unknown=0)
        with self.assertRaises(ValueError):
            MinigameEventConfig(upgrade_retry_sell_count=-1)
        with self.assertRaises(ValueError):
            MinigameEventConfig(challenge_retry_upgrade_count=-1)

    def test_load_custom_config_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "event_config.json"
            path.write_text(
                '{"event_id": "minigame", "auto_fever": false, "bag_check_interval_sec": 120, "upgrade_retry_sell_count": 5, "challenge_retry_upgrade_count": 2}',
                encoding="utf-8",
            )
            config = load_event_config(path)
            self.assertFalse(config.auto_fever)
            self.assertEqual(config.bag_check_interval_sec, 120.0)
            self.assertEqual(config.upgrade_retry_sell_count, 5)
            self.assertEqual(config.challenge_retry_upgrade_count, 2)


class TestMinigamePolicy(unittest.TestCase):
    def setUp(self):
        self.config = MinigameEventConfig(
            bag_check_interval_sec=300.0,
            fever_rest_backoff_sec=20.0,
        )
        self.policy = MinigamePolicy(self.config, start_time=0.0)

    def test_periodic_bag_check_fires_at_five_minutes_and_resets(self):
        obs = MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)

        self.assertEqual(self.policy.decide(obs, now=299.9).action, MinigameAction.WAIT)
        self.assertAlmostEqual(self.policy.seconds_until_next_bag_check(299.9), 0.1)

        due = self.policy.decide(obs, now=300.0)
        self.assertEqual(due.action, MinigameAction.CHECK_BAG)
        self.assertEqual(due.reason, "periodic_bag_check")

        self.policy.mark_bag_checked(300.0)
        self.assertEqual(self.policy.decide(obs, now=599.0).action, MinigameAction.WAIT)
        self.assertEqual(self.policy.decide(obs, now=600.0).action, MinigameAction.CHECK_BAG)

    def test_bag_full_triggers_immediate_check_before_five_minutes(self):
        obs = MinigameObservation(
            screen_state=MinigameScreenState.BAG_FULL,
            bag_full_indicator=True,
        )
        decision = self.policy.decide(obs, now=30.0)
        self.assertEqual(decision.action, MinigameAction.CHECK_BAG)
        self.assertEqual(decision.reason, "bag_full_detected")

    def test_fever_activates_when_ready_and_character_is_active(self):
        obs = MinigameObservation(
            screen_state=MinigameScreenState.MAIN_ACTIVE,
            fever_ready=True,
            is_resting=False,
        )
        decision = self.policy.decide(obs, now=10.0)
        self.assertEqual(decision.action, MinigameAction.ACTIVATE_FEVER)

    def test_auto_fever_disabled_never_triggers_fever_or_rest_skip(self):
        policy = MinigamePolicy(MinigameEventConfig(auto_fever=False), start_time=0.0)
        for state in (MinigameScreenState.MAIN_ACTIVE, MinigameScreenState.MAIN_RESTING):
            obs = MinigameObservation(screen_state=state, fever_ready=True, is_resting=(state == MinigameScreenState.MAIN_RESTING))
            decision = policy.decide(obs, now=10.0)
            self.assertEqual(decision.action, MinigameAction.WAIT)
            self.assertEqual(decision.reason, "idle")

    def test_fever_is_skipped_when_character_is_resting(self):
        for obs in (
            MinigameObservation(
                screen_state=MinigameScreenState.MAIN_RESTING,
                fever_ready=True,
                is_resting=False,
            ),
            MinigameObservation(
                screen_state=MinigameScreenState.MAIN_ACTIVE,
                fever_ready=True,
                is_resting=True,
            ),
        ):
            decision = self.policy.decide(obs, now=10.0)
            self.assertEqual(decision.action, MinigameAction.WAIT)
            self.assertEqual(decision.reason, "resting_skip_fever")

    def test_fever_backoff_prevents_repeated_taps_until_expiry(self):
        obs = MinigameObservation(
            screen_state=MinigameScreenState.MAIN_ACTIVE,
            fever_ready=True,
        )
        self.policy.mark_fever_no_effect(now=100.0)

        blocked = self.policy.decide(obs, now=119.0)
        self.assertEqual(blocked.action, MinigameAction.WAIT)
        self.assertEqual(blocked.reason, "fever_backoff")

        retried = self.policy.decide(obs, now=120.0)
        self.assertEqual(retried.action, MinigameAction.ACTIVATE_FEVER)

    def test_upgrade_policy_and_sell_count_backoff(self):
        obs = MinigameObservation(
            screen_state=MinigameScreenState.MAIN_ACTIVE,
            upgrade_available=True,
            upgrade_button_pos=(66, 456),
        )
        self.assertEqual(self.policy.decide(obs, now=10.0).action, MinigameAction.OPEN_UPGRADE)

        self.policy.mark_upgrade_unavailable(now=10.0)
        # Elapsed time alone never unlocks retry before 3 bag sells (keep bag timer fresh to isolate upgrade wait).
        self.policy.mark_bag_checked(1000.0)
        self.assertEqual(self.policy.decide(obs, now=1010.0).action, MinigameAction.WAIT)
        self.assertFalse(self.policy.record_bag_sell())
        self.assertEqual(self.policy.decide(obs, now=1020.0).action, MinigameAction.WAIT)
        self.assertFalse(self.policy.record_bag_sell())
        self.assertEqual(self.policy.decide(obs, now=1030.0).action, MinigameAction.WAIT)
        self.assertTrue(self.policy.record_bag_sell())
        self.assertEqual(self.policy.decide(obs, now=1040.0).action, MinigameAction.OPEN_UPGRADE)

        self.policy.mark_upgrade_unavailable(now=1050.0)
        self.policy.clear_upgrade_backoff()
        self.assertEqual(self.policy.decide(obs, now=1051.0).action, MinigameAction.OPEN_UPGRADE)

        disabled_policy = MinigamePolicy(MinigameEventConfig(auto_upgrade=False), start_time=0.0)
        self.assertEqual(disabled_policy.decide(obs, now=10.0).action, MinigameAction.WAIT)

    def test_upgrade_retry_sell_count_zero_disables_retries(self):
        policy = MinigamePolicy(MinigameEventConfig(upgrade_retry_sell_count=0), start_time=0.0)
        obs = MinigameObservation(
            screen_state=MinigameScreenState.MAIN_ACTIVE,
            upgrade_available=True,
            upgrade_new_badge=True,
            upgrade_button_pos=(66, 456),
        )
        self.assertEqual(policy.decide(obs, now=1.0).action, MinigameAction.OPEN_UPGRADE)

        policy.mark_upgrade_unavailable(now=2.0)
        for step in range(5):
            self.assertFalse(policy.record_bag_sell())
            self.assertEqual(policy.decide(obs, now=10.0 + step).action, MinigameAction.WAIT)

    def test_upgrade_new_badge_priority_and_single_check_cycle(self):
        # Even when BAG_FULL, periodic bag check, and fever_ready are all true, N badge wins first.
        full_obs = MinigameObservation(
            screen_state=MinigameScreenState.BAG_FULL,
            bag_full_indicator=True,
            fever_ready=True,
            upgrade_new_badge=True,
            upgrade_button_pos=(66, 456),
        )
        decision = self.policy.decide(full_obs, now=400.0)
        self.assertEqual(decision.action, MinigameAction.OPEN_UPGRADE)
        self.assertEqual(decision.reason, "upgrade_new_badge")

        # After attempting once while N badge remains, normal bag/fever actions take over without looping.
        self.policy.mark_upgrade_new_checked()
        after_check = self.policy.decide(full_obs, now=401.0)
        self.assertEqual(after_check.action, MinigameAction.CHECK_BAG)

        self.policy.mark_bag_checked(402.0)
        active_badge_obs = MinigameObservation(
            screen_state=MinigameScreenState.MAIN_ACTIVE,
            fever_ready=True,
            upgrade_new_badge=True,
            upgrade_button_pos=(66, 456),
        )
        self.assertEqual(self.policy.decide(active_badge_obs, now=402.0).action, MinigameAction.ACTIVATE_FEVER)

        # Badge disappearing resets single-check guard for future N badges.
        no_badge_obs = MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, upgrade_new_badge=False)
        self.policy.decide(no_badge_obs, now=403.0)
        self.assertFalse(self.policy.upgrade_new_checked)

        disabled_policy = MinigamePolicy(MinigameEventConfig(auto_upgrade=False), start_time=0.0)
        self.assertEqual(disabled_policy.decide(full_obs, now=10.0).action, MinigameAction.CHECK_BAG)

    def test_challenge_policy_and_backoff(self):
        obs = MinigameObservation(
            screen_state=MinigameScreenState.MAIN_ACTIVE,
            challenge_ready=True,
            challenge_button_pos=(640, 130),
        )
        self.assertEqual(self.policy.decide(obs, now=10.0).action, MinigameAction.OPEN_CHALLENGE)

        open_obs = MinigameObservation(
            screen_state=MinigameScreenState.CHALLENGE_OPEN,
            challenge_ready=True,
            confirm_button_pos=(640, 632),
        )
        self.assertEqual(self.policy.decide(open_obs, now=11.0).action, MinigameAction.START_CHALLENGE)

        self.policy.mark_challenge_backoff(now=11.0)
        self.assertEqual(self.policy.decide(obs, now=20.0).action, MinigameAction.WAIT)
        self.assertEqual(self.policy.decide(obs, now=26.0).action, MinigameAction.OPEN_CHALLENGE)

        disabled_policy = MinigamePolicy(MinigameEventConfig(auto_challenge=False), start_time=0.0)
        self.assertEqual(disabled_policy.decide(obs, now=10.0).action, MinigameAction.WAIT)

        running_obs = MinigameObservation(screen_state=MinigameScreenState.CHALLENGE_RUNNING)
        running_decision = self.policy.decide(running_obs, now=12.0)
        self.assertEqual(running_decision.action, MinigameAction.WAIT)
        self.assertEqual(running_decision.reason, "challenge_running")

        result_obs = MinigameObservation(
            screen_state=MinigameScreenState.CHALLENGE_RESULT,
            confirm_button_pos=(640, 518),
        )
        result_decision = self.policy.decide(result_obs, now=13.0)
        self.assertEqual(result_decision.action, MinigameAction.CLOSE_POPUP)
        self.assertEqual(result_decision.reason, "challenge_result")

        fail_obs = MinigameObservation(
            screen_state=MinigameScreenState.CHALLENGE_FAILED,
            confirm_button_pos=(580, 516),
        )
        fail_decision = self.policy.decide(fail_obs, now=14.0)
        self.assertEqual(fail_decision.action, MinigameAction.CLOSE_POPUP)
        self.assertEqual(fail_decision.reason, "challenge_failed")


class TestMinigameObserverLanguageIndependent(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with np.load(FIXTURE_PATH) as data:
            cls.frames = {k: data[k] for k in data.files}
        cls.observer = MinigameObserver(device=None, resource_dir=ROOT)

    def test_classifies_korean_and_english_captures_accurately(self):
        expectations = {
            "main": (MinigameScreenState.MAIN_ACTIVE, False, False, False),
            "fever": (MinigameScreenState.MAIN_ACTIVE, True, False, False),
            "main_eng1": (MinigameScreenState.MAIN_ACTIVE, True, False, False),
            "main_eng2": (MinigameScreenState.MAIN_ACTIVE, True, False, False),
            "maxbag": (MinigameScreenState.BAG_FULL, False, False, True),
            "rest1": (MinigameScreenState.MAIN_RESTING, True, True, False),
            "rest2": (MinigameScreenState.MAIN_RESTING, True, True, False),
            "sellingitem": (MinigameScreenState.BAG_OPEN, False, False, False),
            "sellingitem_eng1": (MinigameScreenState.BAG_OPEN, False, False, False),
            "levelup_eng1": (MinigameScreenState.REWARD_POPUP, False, False, False),
            "fever_active_eng1": (MinigameScreenState.MAIN_FEVER_ACTIVE, False, False, False),
            "upgradeenable": (MinigameScreenState.MAIN_ACTIVE, False, False, False),
            "upgradelist": (MinigameScreenState.UPGRADE_OPEN, False, False, False),
            "challenge_main_en": (MinigameScreenState.MAIN_RESTING, False, True, False),
            "challenge_main_ko": (MinigameScreenState.MAIN_RESTING, False, True, False),
            "challenge_popup_en": (MinigameScreenState.CHALLENGE_OPEN, False, False, False),
            "challenge_popup_ko": (MinigameScreenState.CHALLENGE_OPEN, False, False, False),
            "challenge_running_1": (MinigameScreenState.CHALLENGE_RUNNING, False, False, False),
            "challenge_running_2": (MinigameScreenState.CHALLENGE_RUNNING, False, False, False),
            "challenge_running_lightning": (MinigameScreenState.CHALLENGE_RUNNING, False, False, False),
            "challenge_result_ko": (MinigameScreenState.CHALLENGE_RESULT, False, False, False),
            "challenge_fail_ko": (MinigameScreenState.CHALLENGE_FAILED, False, False, False),
            "levelup_ko": (MinigameScreenState.REWARD_POPUP, False, False, False),
        }
        for key, (state, fever_ready, is_resting, bag_full) in expectations.items():
            with self.subTest(key=key):
                obs = self.observer.classify_frame(self.frames[key])
                self.assertEqual(obs.screen_state, state)
                self.assertEqual(obs.fever_ready, fever_ready)
                self.assertEqual(obs.is_resting, is_resting)
                self.assertEqual(obs.bag_full_indicator, bag_full)
                if state == MinigameScreenState.BAG_OPEN:
                    self.assertTrue(obs.details.get("sell_button_active"))
                if state == MinigameScreenState.REWARD_POPUP:
                    self.assertEqual(obs.confirm_button_pos, (640, 692))
                if state == MinigameScreenState.CHALLENGE_RESULT:
                    self.assertEqual(obs.confirm_button_pos, (640, 518))
                if state == MinigameScreenState.CHALLENGE_FAILED:
                    self.assertEqual(obs.confirm_button_pos, (580, 516))
                if key == "upgradeenable":
                    self.assertTrue(obs.upgrade_available)
                    self.assertFalse(obs.upgrade_new_badge)
                    self.assertEqual(obs.upgrade_button_pos, (66, 456))
                if key in ("fever", "main_eng1", "main_eng2", "maxbag", "rest1", "rest2", "challenge_main_en", "challenge_main_ko"):
                    self.assertFalse(obs.upgrade_available)
                    self.assertTrue(obs.upgrade_new_badge)
                    self.assertEqual(obs.upgrade_button_pos, (66, 456))
                if key in ("main", "fever_active_eng1"):
                    self.assertFalse(obs.upgrade_new_badge)
                if key == "upgradelist":
                    self.assertEqual(obs.confirm_button_pos, (148, 628))
                if key in ("challenge_main_en", "challenge_main_ko", "main_eng1", "main_eng2"):
                    self.assertTrue(obs.challenge_ready)
                    self.assertEqual(obs.challenge_button_pos, (640, 130))
                if key in ("main", "fever", "maxbag", "rest1", "upgradeenable"):
                    self.assertFalse(obs.challenge_ready)
                    self.assertIsNone(obs.challenge_button_pos)
                if key in ("challenge_popup_en", "challenge_popup_ko"):
                    self.assertTrue(obs.challenge_ready)
                    self.assertTrue(obs.details.get("popup_challenge_ready"))
                    self.assertEqual(obs.confirm_button_pos, (640, 632))

    def test_challenge_result_ignores_popup_text_changes(self):
        frame = self.frames["challenge_result_ko"].copy()
        # Blank out title, labels, and button lettering in Korean to ensure zero text dependency.
        frame[150:200, 440:840] = 0
        frame[210:245, 560:720] = 255
        frame[500:536, 580:700] = 0
        obs = self.observer.classify_frame(frame)
        self.assertEqual(obs.screen_state, MinigameScreenState.CHALLENGE_RESULT)
        self.assertEqual(obs.confirm_button_pos, (640, 518))

    def test_challenge_fail_ignores_popup_text_changes(self):
        frame = self.frames["challenge_fail_ko"].copy()
        # Blank out title, body sentence, and button text captions in Korean.
        frame[150:200, 440:840] = 0
        frame[285:405, 340:940] = 255
        frame[550:575, 530:760] = 0
        obs = self.observer.classify_frame(frame)
        self.assertEqual(obs.screen_state, MinigameScreenState.CHALLENGE_FAILED)
        self.assertEqual(obs.confirm_button_pos, (580, 516))

    def test_challenge_popup_requires_all_four_green_dots(self):
        frame = self.frames["challenge_popup_ko"].copy()
        # Blank out the 4th green dot in the bottom Challenge button [666, 650, 19, 19]
        frame[650:669, 666:685] = (50, 50, 50)
        obs = self.observer.classify_frame(frame)
        self.assertEqual(obs.screen_state, MinigameScreenState.CHALLENGE_OPEN)
        self.assertFalse(obs.challenge_ready)
        self.assertFalse(obs.details.get("popup_challenge_ready"))
        self.assertEqual(obs.confirm_button_pos, (640, 692))

    def test_cost_color_alone_does_not_change_card(self):
        frame = self.frames["upgradelist"].copy()
        # Simulate red cost text inside leftmost upgrade pill (111, 616, 97, 26)
        frame[620:638, 130:195] = (30, 30, 220)
        obs = self.observer.classify_frame(frame)
        self.assertEqual(obs.screen_state, MinigameScreenState.UPGRADE_OPEN)
        self.assertNotIn("first_upgrade_red_cost", obs.details)

        before_card = self.observer.extract_first_upgrade_card(self.frames["upgradelist"])
        same_card = self.observer.extract_first_upgrade_card(self.frames["upgradelist"].copy())
        self.assertFalse(self.observer.card_changed(before_card, self.observer.extract_first_upgrade_card(frame)))
        self.assertFalse(self.observer.card_changed(before_card, same_card))
        # Also test full card replacement (e.g. shifting next card into leftmost slot)
        replaced = self.frames["upgradelist"].copy()
        replaced[360:660, 46:252] = replaced[360:660, 252:458]
        self.assertTrue(self.observer.card_changed(before_card, self.observer.extract_first_upgrade_card(replaced)))

    def test_sell_all_button_ignores_button_lettering_changes(self):
        # Blank out the center text region of "Sell All" / "일괄 판매" and verify classification holds.
        for key in ("sellingitem", "sellingitem_eng1"):
            with self.subTest(key=key):
                frame = self.frames[key].copy()
                frame[606:646, 550:730] = 0
                obs = self.observer.classify_frame(frame)
                self.assertEqual(obs.screen_state, MinigameScreenState.BAG_OPEN)
                self.assertTrue(obs.details.get("sell_button_active"))

    def test_unrelated_frame_returns_unknown(self):
        blank = np.zeros((720, 1280, 3), dtype=np.uint8)
        obs = self.observer.classify_frame(blank)
        self.assertEqual(obs.screen_state, MinigameScreenState.UNKNOWN)

    def test_recovers_without_repeating_fever_input(self):
        device = MagicMock()
        wait = MagicMock()
        device.capture_frame.side_effect = [None, np.empty(0), self.frames["fever_active_eng1"]]
        observer = MinigameObserver(device, retry_wait=wait)
        with self.assertLogs("src.event.events.minigame.observer", level="INFO") as logs:
            self.assertTrue(observer.verify_fever_activated())
        self.assertEqual(device.capture_frame.call_count, 3)
        self.assertEqual(wait.call_count, 2)
        self.assertIn("정상 복구", logs.output[-1])
        device.tap.assert_not_called()

    def test_classification_errors_do_not_trigger_recapture(self):
        device = MagicMock()
        device.capture_frame.return_value = self.frames["fever"]
        observer = MinigameObserver(device)
        observer.classify_frame = MagicMock(side_effect=EventRecognitionError("invalid layout"))
        with self.assertRaisesRegex(EventRecognitionError, "invalid layout"):
            observer.observe()
        device.capture_frame.assert_called_once()

    def test_verify_fever_activated_detects_active_flame_border(self):
        fake_device = MagicMock()
        fake_device.capture_frame.side_effect = [self.frames["fever"], self.frames["fever_active_eng1"]]
        live_obs = MinigameObserver(device=fake_device, resource_dir=ROOT)
        clock = FakeClock(0.0)
        self.assertTrue(
            live_obs.verify_fever_activated(
                timeout_sec=3.0,
                poll_interval=0.4,
                clock=clock,
                sleeper=clock.advance,
            )
        )


def scripted_upgrade_observer(sequence, bot):
    """Advance to the timeout when the script marks an unresponsive card."""
    def observe():
        try:
            obs = next(sequence)
        except StopIteration:
            bot.set_user_action("stop")
            return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)
        unchanged = obs.details.get("unchanged", False)
        if unchanged:
            bot.clock.advance(bot.config.upgrade_effect_timeout_sec)
        bot.observer.card_changed.return_value = not unchanged
        return obs
    return observe


class TestMinigameEventBot(unittest.TestCase):
    def test_capture_failure_has_a_limit_and_never_uses_previous_frame(self):
        device = MagicMock()
        device.capture_frame.side_effect = [OSError("offline"), subprocess.TimeoutExpired("adb", 2), None]
        clock = FakeClock()
        bot = MinigameEventBot(device, clock=clock, sleeper=clock.advance)
        bot.observer.last_screen = np.zeros((720, 1280, 3), dtype=np.uint8)
        with self.assertLogs(level="WARNING") as logs:
            result = bot.run()
        self.assertEqual(result["status"], "failed")
        self.assertIn("offline", logs.output[0])
        self.assertEqual(device.capture_frame.call_count, 3)
        self.assertEqual(clock.now, 1.0)
        device.tap.assert_not_called()

    def test_stop_during_capture_retry_is_a_user_stop(self):
        device = MagicMock()
        device.capture_frame.return_value = None
        bot = MinigameEventBot(device, sleeper=lambda _: bot.set_user_action("stop"))
        with self.assertLogs(level="WARNING"):
            result = bot.run()
        self.assertEqual((result["status"], result["reason"]), ("stopped", "user_stopped"))
        device.capture_frame.assert_called_once()
        device.tap.assert_not_called()

    def test_resting_skips_fever_without_tapping_and_records_stat(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(poll_interval_sec=2.0)
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        call_count = 0

        def observe_side_effect():
            nonlocal call_count
            call_count += 1
            if call_count >= 3:
                bot.set_user_action("stop")
            return MinigameObservation(
                screen_state=MinigameScreenState.MAIN_RESTING,
                fever_ready=True,
                is_resting=True,
                fever_button_pos=(1031, 650),
            )

        observer.observe.side_effect = observe_side_effect
        stats = bot.run()

        executor.tap_fever.assert_not_called()
        self.assertEqual(stats["status"], "stopped")
        self.assertEqual(stats["fever_rest_skips"], 2)

    def test_unverified_fever_tap_triggers_backoff_and_avoids_spam(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=5.0,
            fever_rest_backoff_sec=20.0,
            bag_check_interval_sec=300.0,
        )
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        step = 0

        def observe_side_effect():
            nonlocal step
            step += 1
            if step >= 4:
                bot.set_user_action("stop")
            return MinigameObservation(
                screen_state=MinigameScreenState.MAIN_ACTIVE,
                fever_ready=True,
                is_resting=False,
                fever_button_pos=(1031, 650),
            )

        observer.observe.side_effect = observe_side_effect
        observer.verify_fever_activated.return_value = False

        stats = bot.run()

        self.assertEqual(executor.tap_fever.call_count, 1)
        self.assertEqual(stats["fever_attempts"], 1)
        self.assertEqual(stats["fever_activations"], 0)
        self.assertEqual(stats["fever_no_effect_backoffs"], 1)
        self.assertEqual(stats["status"], "stopped")

    def test_full_bag_sells_returns_to_main_and_activates_charged_fever(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(poll_interval_sec=2.0, bag_transition_timeout_sec=2.0)
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(screen_state=MinigameScreenState.BAG_FULL, bag_full_indicator=True, bag_button_pos=(892, 650)),
            MinigameObservation(screen_state=MinigameScreenState.BAG_OPEN, details={"sell_button_active": True}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, fever_ready=True, fever_button_pos=(1031, 650)),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, fever_ready=False),
        ])

        def next_obs():
            try:
                obs = next(observations)
            except StopIteration:
                bot.set_user_action("stop")
                return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)
            if not obs.fever_ready and obs.screen_state == MinigameScreenState.MAIN_ACTIVE:
                bot.set_user_action("stop")
            return obs

        observer.observe.side_effect = next_obs
        observer.verify_fever_activated.return_value = True

        stats = bot.run()

        executor.open_bag.assert_called_once()
        executor.clear_bag.assert_called_once()
        executor.close_bag.assert_not_called()
        executor.tap_fever.assert_called_once()
        self.assertEqual(stats["bag_checks"], 1)
        self.assertEqual(stats["bag_clears"], 1)
        self.assertEqual(stats["fever_activations"], 1)
        self.assertEqual(stats["status"], "stopped")

    def test_empty_bag_closes_without_selling(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(poll_interval_sec=2.0, bag_transition_timeout_sec=2.0)
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(screen_state=MinigameScreenState.BAG_OPEN, details={"sell_button_active": False}),
            MinigameObservation(screen_state=MinigameScreenState.BAG_OPEN, details={"sell_button_active": False}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE),
        ])

        def next_obs():
            try:
                obs = next(observations)
            except StopIteration:
                bot.set_user_action("stop")
                return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)
            if obs.screen_state == MinigameScreenState.MAIN_ACTIVE:
                bot.set_user_action("stop")
            return obs

        observer.observe.side_effect = next_obs
        stats = bot.run()

        executor.clear_bag.assert_not_called()
        executor.close_bag.assert_called_once()
        self.assertEqual(stats["bag_clears"], 0)
        self.assertEqual(stats["status"], "stopped")

    def test_levelup_popup_is_dismissed_and_resumes(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(poll_interval_sec=2.0, bag_transition_timeout_sec=2.0)
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(screen_state=MinigameScreenState.REWARD_POPUP, confirm_button_pos=(640, 692)),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE),
        ])

        def next_obs():
            try:
                obs = next(observations)
            except StopIteration:
                bot.set_user_action("stop")
                return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)
            if obs.screen_state == MinigameScreenState.MAIN_ACTIVE:
                bot.set_user_action("stop")
            return obs

        observer.observe.side_effect = next_obs
        stats = bot.run()

        executor.close_popup.assert_called_once()
        self.assertEqual(stats["status"], "stopped")

    def test_mission_taps_five_times_at_half_second_interval_after_sell(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=2.0,
            bag_transition_timeout_sec=2.0,
            mission_tap_count=5,
            mission_tap_interval_sec=0.5,
        )
        tap_timestamps = []
        executor.tap_mission.side_effect = lambda: tap_timestamps.append(clock.now)
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(screen_state=MinigameScreenState.BAG_FULL, bag_full_indicator=True, bag_button_pos=(892, 650)),
            MinigameObservation(screen_state=MinigameScreenState.BAG_OPEN, details={"sell_button_active": True}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, fever_ready=False),
        ])

        def next_obs():
            try:
                return next(observations)
            except StopIteration:
                bot.set_user_action("stop")
                return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)

        observer.observe.side_effect = next_obs
        stats = bot.run()

        self.assertEqual(executor.tap_mission.call_count, 5)
        self.assertEqual(stats["mission_claims"], 1)
        self.assertEqual(len(tap_timestamps), 5)
        for earlier, later in zip(tap_timestamps, tap_timestamps[1:]):
            self.assertAlmostEqual(later - earlier, 0.5)

    def test_mission_taps_only_after_fever_finishes(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=2.0,
            mission_tap_count=5,
            mission_tap_interval_sec=0.5,
        )
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, fever_ready=True, fever_button_pos=(1031, 650)),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_FEVER_ACTIVE, fever_ready=False),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, fever_ready=False),
        ])

        def next_obs():
            try:
                return next(observations)
            except StopIteration:
                bot.set_user_action("stop")
                return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)

        observer.observe.side_effect = next_obs
        observer.verify_fever_activated.return_value = True
        stats = bot.run()

        self.assertEqual(executor.tap_fever.call_count, 1)
        self.assertEqual(executor.tap_mission.call_count, 5)
        self.assertEqual(stats["fever_activations"], 1)
        self.assertEqual(stats["mission_claims"], 1)

    def test_overlapping_sell_and_fever_coalesces_into_single_five_taps_after_fever(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=2.0,
            bag_transition_timeout_sec=2.0,
            mission_tap_count=5,
            mission_tap_interval_sec=0.5,
        )
        events = []
        executor.clear_bag.side_effect = lambda _obs=None: events.append("clear_bag")
        executor.tap_fever.side_effect = lambda _obs=None: events.append("tap_fever")
        executor.tap_mission.side_effect = lambda: events.append("tap_mission")

        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(screen_state=MinigameScreenState.BAG_FULL, bag_full_indicator=True, bag_button_pos=(892, 650)),
            MinigameObservation(screen_state=MinigameScreenState.BAG_OPEN, details={"sell_button_active": True}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_RESTING, fever_ready=True, is_resting=True, fever_button_pos=(1031, 650)),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, fever_ready=True, is_resting=False, fever_button_pos=(1031, 650)),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_FEVER_ACTIVE, fever_ready=False),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, fever_ready=False),
        ])

        def next_obs():
            try:
                return next(observations)
            except StopIteration:
                bot.set_user_action("stop")
                return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)

        observer.observe.side_effect = next_obs
        observer.verify_fever_activated.return_value = True
        stats = bot.run()

        self.assertEqual(
            events,
            ["clear_bag", "tap_fever", "tap_mission", "tap_mission", "tap_mission", "tap_mission", "tap_mission"],
        )
        self.assertEqual(stats["bag_clears"], 1)
        self.assertEqual(stats["fever_activations"], 1)
        self.assertEqual(stats["fever_rest_skips"], 1)
        self.assertEqual(stats["mission_claims"], 1)

    def test_auto_upgrade_confirms_change_then_stops_on_unchanged_card(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=2.0,
            bag_transition_timeout_sec=2.0,
            upgrade_effect_timeout_sec=2.0,
        )
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, upgrade_available=True, upgrade_button_pos=(66, 456)),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UNKNOWN),  # brief effect transition
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN, details={"unchanged": True}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, upgrade_available=False),
        ])

        observer.observe.side_effect = scripted_upgrade_observer(observations, bot)
        stats = bot.run()

        executor.open_upgrade.assert_called_once()
        self.assertEqual(executor.tap_first_upgrade.call_count, 2)
        executor.close_upgrade.assert_called_once()
        self.assertEqual(stats["upgrades_completed"], 1)
        self.assertEqual(stats["status"], "stopped")

    def test_temporary_effect_and_unknown_frame_do_not_confirm_upgrade(self):
        clock = FakeClock()
        observer = MagicMock()
        executor = MagicMock()
        bot = MinigameEventBot(MagicMock(), observer=observer, executor=executor,
                               clock=clock, sleeper=clock.advance)
        drawer = MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN,
                                     details={"first_upgrade_red_cost": True})
        effect = MinigameObservation(screen_state=MinigameScreenState.UNKNOWN)
        main = MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)
        observer.observe.side_effect = lambda: main if executor.close_upgrade.called else (
            effect if clock.now == 0 else drawer)
        observer.card_changed.side_effect = lambda before, after: clock.now < 1
        bot._handle_perform_upgrade(drawer)
        self.assertAlmostEqual(clock.now, 3.5)
        self.assertEqual(bot.stats.upgrades_completed, 0)
        executor.tap_first_upgrade.assert_called_once()
        executor.close_upgrade.assert_called_once()

    def test_real_card_replacement_must_survive_full_second(self):
        with np.load(FIXTURE_PATH) as frames:
            original = frames["upgradelist"].copy()
        original[620:638, 130:195] = (30, 30, 220)
        changed = original.copy()
        changed[360:660, 46:252] = original[360:660, 252:458]
        for persistent in (False, True):
            with self.subTest(persistent=persistent):
                device = MagicMock()
                clock = FakeClock()
                executor = MagicMock()
                bot = MinigameEventBot(device, executor=executor, clock=clock, sleeper=clock.advance)
                def capture():
                    if executor.close_upgrade.called:
                        with np.load(FIXTURE_PATH) as frames:
                            return frames["main"]
                    if executor.tap_first_upgrade.called and (persistent or clock.now < 1):
                        return changed
                    return original
                device.capture_frame.side_effect = capture
                bot._handle_perform_upgrade(bot._observe())
                self.assertEqual(bot.stats.upgrades_completed, int(persistent))
                self.assertEqual(executor.tap_first_upgrade.call_count, 2 if persistent else 1)
                self.assertAlmostEqual(clock.now, 4.5 if persistent else 3.5)
                executor.close_upgrade.assert_called_once()

    def test_upgrade_popup_during_confirmation_is_not_counted_or_closed(self):
        clock = FakeClock()
        observer = MagicMock()
        executor = MagicMock()
        bot = MinigameEventBot(MagicMock(), observer=observer, executor=executor,
                               clock=clock, sleeper=clock.advance)
        drawer = MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN)
        popup = MinigameObservation(screen_state=MinigameScreenState.REWARD_POPUP)
        observer.observe.side_effect = [drawer, popup]
        observer.card_changed.return_value = True
        bot._handle_perform_upgrade(drawer)
        self.assertEqual(clock.now, 1.0)
        self.assertIs(bot._pending_observation, popup)
        self.assertEqual(bot.stats.upgrades_completed, 0)
        executor.tap_first_upgrade.assert_called_once()
        executor.close_upgrade.assert_not_called()

    def test_auto_upgrade_closes_when_card_unchanged_after_tap(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=2.0,
            bag_transition_timeout_sec=2.0,
            upgrade_effect_timeout_sec=1.0,
        )
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observer.card_changed.return_value = False
        step = 0

        def next_obs():
            nonlocal step
            step += 1
            if step <= 5:
                return MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN)
            bot.set_user_action("stop")
            return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)

        observer.observe.side_effect = next_obs
        stats = bot.run()

        executor.tap_first_upgrade.assert_called_once()
        executor.close_upgrade.assert_called_once()
        self.assertEqual(stats["upgrades_completed"], 0)
        self.assertEqual(stats["status"], "stopped")

    def test_consecutive_unknown_screens_stop_bot_safely(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(poll_interval_sec=1.0, max_consecutive_unknown=2)
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )
        observer.observe.return_value = MinigameObservation(screen_state=MinigameScreenState.UNKNOWN)

        stats = bot.run()

        self.assertEqual(stats["status"], "failed")
        self.assertEqual(stats["reason"], "unknown_screen_limit")
        self.assertEqual(stats["unknown_count"], 3)
        executor.tap_fever.assert_not_called()
        executor.open_bag.assert_not_called()

    def test_new_badge_triggers_upgrade_check_before_bag_and_fever(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=1.0,
            bag_transition_timeout_sec=2.0,
            upgrade_effect_timeout_sec=2.0,
            mission_tap_count=0,
        )
        events = []
        executor.open_upgrade.side_effect = lambda _obs=None: events.append("open_upgrade")
        executor.close_upgrade.side_effect = lambda: events.append("close_upgrade")
        executor.open_bag.side_effect = lambda _obs=None: events.append("open_bag")
        executor.clear_bag.side_effect = lambda _obs=None: events.append("clear_bag")
        executor.tap_fever.side_effect = lambda _obs=None: events.append("tap_fever")

        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(
                screen_state=MinigameScreenState.BAG_FULL,
                bag_full_indicator=True,
                upgrade_new_badge=True,
                upgrade_button_pos=(66, 456),
                bag_button_pos=(892, 650),
            ),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN, details={"unchanged": True}),
            MinigameObservation(
                screen_state=MinigameScreenState.BAG_FULL,
                bag_full_indicator=True,
                upgrade_new_badge=True,
                bag_button_pos=(892, 650),
            ),
            MinigameObservation(screen_state=MinigameScreenState.BAG_OPEN, details={"sell_button_active": True}),
            MinigameObservation(
                screen_state=MinigameScreenState.MAIN_ACTIVE,
                fever_ready=True,
                upgrade_new_badge=False,
                fever_button_pos=(1031, 650),
            ),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_FEVER_ACTIVE, fever_ready=False),
        ])

        observer.observe.side_effect = scripted_upgrade_observer(observations, bot)
        observer.verify_fever_activated.return_value = True
        stats = bot.run()

        self.assertEqual(events, ["open_upgrade", "close_upgrade", "open_bag", "clear_bag", "tap_fever"])
        self.assertEqual(stats["bag_clears"], 1)
        self.assertEqual(stats["fever_activations"], 1)

    def test_upgrade_waits_for_configured_bag_sells_ignoring_empty_bag(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=1.0,
            bag_transition_timeout_sec=2.0,
            upgrade_effect_timeout_sec=2.0,
            upgrade_retry_sell_count=2,
            mission_tap_count=0,
        )
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            # 1) Open upgrade -> no change -> closes and enters 2-sell wait
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, upgrade_available=True, upgrade_button_pos=(66, 456)),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN, details={"unchanged": True}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, upgrade_available=True),
            # 2) Empty bag check (must NOT count toward retry sells)
            MinigameObservation(screen_state=MinigameScreenState.BAG_FULL, bag_full_indicator=True, upgrade_available=True, bag_button_pos=(892, 650)),
            MinigameObservation(screen_state=MinigameScreenState.BAG_OPEN, details={"sell_button_active": False}),
            MinigameObservation(screen_state=MinigameScreenState.BAG_OPEN, details={"sell_button_active": False}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, upgrade_available=True),
            # 3) First actual sell (1/2) -> upgrade still blocked
            MinigameObservation(screen_state=MinigameScreenState.BAG_FULL, bag_full_indicator=True, upgrade_available=True, bag_button_pos=(892, 650)),
            MinigameObservation(screen_state=MinigameScreenState.BAG_OPEN, details={"sell_button_active": True}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, upgrade_available=True),
            # 4) Second actual sell (2/2) -> upgrade unlocked and opens again
            MinigameObservation(screen_state=MinigameScreenState.BAG_FULL, bag_full_indicator=True, upgrade_available=True, bag_button_pos=(892, 650)),
            MinigameObservation(screen_state=MinigameScreenState.BAG_OPEN, details={"sell_button_active": True}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, upgrade_available=True, upgrade_button_pos=(66, 456)),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN, details={"unchanged": True}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, upgrade_available=False),
        ])

        observer.observe.side_effect = scripted_upgrade_observer(observations, bot)
        stats = bot.run()

        self.assertEqual(stats["bag_clears"], 2)
        self.assertEqual(executor.open_upgrade.call_count, 2)
        self.assertEqual(executor.close_upgrade.call_count, 2)

    def test_upgrade_retry_zero_never_reopens_after_sells(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=1.0,
            bag_transition_timeout_sec=2.0,
            upgrade_effect_timeout_sec=2.0,
            upgrade_retry_sell_count=0,
            mission_tap_count=0,
        )
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, upgrade_available=True, upgrade_button_pos=(66, 456)),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN, details={"unchanged": True}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, upgrade_available=True),
            MinigameObservation(screen_state=MinigameScreenState.BAG_FULL, bag_full_indicator=True, upgrade_available=True, upgrade_new_badge=True, bag_button_pos=(892, 650)),
            MinigameObservation(screen_state=MinigameScreenState.BAG_OPEN, details={"sell_button_active": True}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, upgrade_available=True, upgrade_new_badge=True),
        ])

        observer.observe.side_effect = scripted_upgrade_observer(observations, bot)
        stats = bot.run()

        self.assertEqual(stats["bag_clears"], 1)
        executor.open_upgrade.assert_called_once()
        executor.close_upgrade.assert_called_once()

    def test_auto_challenge_opens_popup_and_starts_challenge(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=1.0,
            bag_transition_timeout_sec=2.0,
            mission_tap_count=0,
        )
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, challenge_ready=True, challenge_button_pos=(640, 130)),
            MinigameObservation(screen_state=MinigameScreenState.CHALLENGE_OPEN, challenge_ready=True, confirm_button_pos=(640, 632), details={"popup_challenge_ready": True}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, challenge_ready=False),
        ])

        def next_obs():
            try:
                return next(observations)
            except StopIteration:
                bot.set_user_action("stop")
                return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)

        observer.observe.side_effect = next_obs
        stats = bot.run()

        executor.open_challenge.assert_called_once()
        executor.start_challenge.assert_called_once()
        self.assertEqual(stats["challenges_started"], 1)
        self.assertEqual(stats["status"], "stopped")

    def test_challenge_popup_without_four_green_dots_closes_without_starting(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=1.0,
            bag_transition_timeout_sec=2.0,
            mission_tap_count=0,
        )
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        observations = iter([
            MinigameObservation(screen_state=MinigameScreenState.CHALLENGE_OPEN, challenge_ready=False, confirm_button_pos=(640, 692), details={"popup_challenge_ready": False}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, challenge_ready=False),
        ])

        def next_obs():
            try:
                return next(observations)
            except StopIteration:
                bot.set_user_action("stop")
                return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)

        observer.observe.side_effect = next_obs
        stats = bot.run()

        executor.start_challenge.assert_not_called()
        executor.close_popup.assert_called_once()
        self.assertEqual(stats["challenges_started"], 0)
        self.assertEqual(stats["status"], "stopped")

    def test_full_challenge_flow_handles_countdown_running_result_with_and_without_levelup(self):
        for has_levelup in (True, False):
            with self.subTest(has_levelup=has_levelup):
                clock = FakeClock(0.0)
                device = MagicMock()
                observer = MagicMock()
                executor = MagicMock()
                config = MinigameEventConfig(
                    poll_interval_sec=1.0,
                    bag_transition_timeout_sec=2.0,
                    challenge_start_timeout_sec=10.0,
                    mission_tap_count=0,
                )
                bot = MinigameEventBot(
                    device=device,
                    config=config,
                    observer=observer,
                    executor=executor,
                    clock=clock,
                    sleeper=clock.advance,
                )

                seq = [
                    MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, challenge_ready=True, challenge_button_pos=(640, 130)),
                    MinigameObservation(screen_state=MinigameScreenState.CHALLENGE_OPEN, challenge_ready=True, confirm_button_pos=(640, 632), details={"popup_challenge_ready": True}),
                    # Simulate 5-second start countdown transitions (popup gone, unknown animation frames)
                    MinigameObservation(screen_state=MinigameScreenState.UNKNOWN),
                    MinigameObservation(screen_state=MinigameScreenState.UNKNOWN),
                    MinigameObservation(screen_state=MinigameScreenState.CHALLENGE_RUNNING),
                    MinigameObservation(screen_state=MinigameScreenState.CHALLENGE_RUNNING),
                    MinigameObservation(screen_state=MinigameScreenState.CHALLENGE_RESULT, confirm_button_pos=(640, 518)),
                ]
                if has_levelup:
                    seq.append(MinigameObservation(screen_state=MinigameScreenState.REWARD_POPUP, confirm_button_pos=(640, 692)))
                seq.append(MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, challenge_ready=False))

                it = iter(seq)

                def next_obs():
                    try:
                        return next(it)
                    except StopIteration:
                        bot.set_user_action("stop")
                        return MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE)

                observer.observe.side_effect = next_obs
                stats = bot.run()

                executor.open_challenge.assert_called_once()
                executor.start_challenge.assert_called_once()
                expected_closes = 2 if has_levelup else 1
                self.assertEqual(executor.close_popup.call_count, expected_closes)
                self.assertEqual(stats["challenges_started"], 1)
                self.assertEqual(stats["unknown_count"], 0)
                self.assertEqual(stats["status"], "stopped")

    def test_challenge_failed_taps_back_and_returns_to_main(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=1.0,
            bag_transition_timeout_sec=2.0,
            challenge_start_timeout_sec=10.0,
            mission_tap_count=0,
        )
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        fail_obs = MinigameObservation(
            screen_state=MinigameScreenState.CHALLENGE_FAILED,
            confirm_button_pos=(580, 516),
        )
        main_obs = MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, challenge_ready=False)
        seq = iter([
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, challenge_ready=True, challenge_button_pos=(640, 130)),
            MinigameObservation(screen_state=MinigameScreenState.CHALLENGE_OPEN, challenge_ready=True, confirm_button_pos=(640, 632), details={"popup_challenge_ready": True}),
            MinigameObservation(screen_state=MinigameScreenState.CHALLENGE_RUNNING),
            fail_obs,
            main_obs,
        ])

        def next_obs():
            try:
                return next(seq)
            except StopIteration:
                bot.set_user_action("stop")
                return main_obs

        observer.observe.side_effect = next_obs
        stats = bot.run()

        executor.open_challenge.assert_called_once()
        executor.start_challenge.assert_called_once()
        executor.close_popup.assert_called_once_with(fail_obs)
        self.assertEqual(stats["challenges_started"], 1)
        self.assertEqual(stats["challenges_failed"], 1)
        self.assertEqual(stats["unknown_count"], 0)
        self.assertEqual(stats["status"], "stopped")

    def test_post_failure_challenge_lock_waits_for_upgrades_and_zero_disables(self):
        # 1) Unit test policy directly for N=2 upgrade cycles and N=0 (never retry)
        policy = MinigamePolicy(MinigameEventConfig(challenge_retry_upgrade_count=2), start_time=0.0)
        obs = MinigameObservation(
            screen_state=MinigameScreenState.MAIN_ACTIVE,
            challenge_ready=True,
            challenge_button_pos=(640, 130),
        )
        policy.mark_challenge_failed(now=10.0)
        policy.mark_bag_checked(1000.0)
        self.assertEqual(policy.decide(obs, now=1010.0).action, MinigameAction.WAIT)
        self.assertFalse(policy.record_upgrade_cycle_completed())
        self.assertEqual(policy.decide(obs, now=1020.0).action, MinigameAction.WAIT)
        self.assertTrue(policy.record_upgrade_cycle_completed())
        self.assertEqual(policy.decide(obs, now=1030.0).action, MinigameAction.OPEN_CHALLENGE)

        zero_policy = MinigamePolicy(MinigameEventConfig(challenge_retry_upgrade_count=0), start_time=0.0)
        zero_policy.mark_challenge_failed(now=10.0)
        zero_policy.mark_bag_checked(100.0)
        for step in range(5):
            self.assertFalse(zero_policy.record_upgrade_cycle_completed())
            self.assertEqual(zero_policy.decide(obs, now=100.0 + step).action, MinigameAction.WAIT)

        # 2) Full bot test with N=2 cycles:
        #    - 2 individual upgrades inside 1 visit (= 1 cycle) MUST keep challenge locked
        #    - 0-upgrade unchanged visit MUST NOT increment cycle count
        #    - 2nd upgrade visit with >=1 upgrade (= 2nd cycle) unlocks challenge
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=1.0,
            bag_transition_timeout_sec=2.0,
            challenge_start_timeout_sec=10.0,
            upgrade_retry_sell_count=1,
            challenge_retry_upgrade_count=2,
            mission_tap_count=0,
        )
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        fail_obs = MinigameObservation(screen_state=MinigameScreenState.CHALLENGE_FAILED, confirm_button_pos=(580, 516))
        main_ready = MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, challenge_ready=True, challenge_button_pos=(640, 130))
        main_ready_with_upgrade = MinigameObservation(
            screen_state=MinigameScreenState.MAIN_ACTIVE,
            challenge_ready=True,
            upgrade_available=True,
            challenge_button_pos=(640, 130),
            upgrade_button_pos=(66, 456),
        )
        bag_full_obs = MinigameObservation(
            screen_state=MinigameScreenState.BAG_FULL,
            bag_full_indicator=True,
            bag_button_pos=(892, 650),
        )
        bag_open_obs = MinigameObservation(screen_state=MinigameScreenState.BAG_OPEN, details={"sell_button_active": True})
        seq = iter([
            fail_obs,
            # Returned to main with challenge still showing 4 green lights; should NOT open challenge
            main_ready,
            # Cycle 1: performs 2 individual upgrades inside a single visit -> closes when the card stops changing
            main_ready_with_upgrade,
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UNKNOWN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UNKNOWN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN, details={"unchanged": True}),
            # Back on main after Cycle 1 (2 upgrades, 1 cycle): challenge MUST still stay locked
            main_ready,
            # Sell bag to unlock next upgrade check
            bag_full_obs,
            bag_open_obs,
            main_ready,
            # Empty visit: opens drawer and immediately sees no change (0 upgrades) -> MUST NOT count as a cycle
            main_ready_with_upgrade,
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN, details={"unchanged": True}),
            main_ready,
            # Sell bag again to unlock upgrade check
            bag_full_obs,
            bag_open_obs,
            main_ready,
            # Cycle 2: performs 1 upgrade -> closes when the card stops changing -> completes 2nd cycle -> unlocks challenge
            main_ready_with_upgrade,
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UNKNOWN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN, details={"unchanged": True}),
            # Back on main after Cycle 2: challenge should now reopen!
            main_ready,
            MinigameObservation(screen_state=MinigameScreenState.CHALLENGE_OPEN, challenge_ready=True, confirm_button_pos=(640, 632), details={"popup_challenge_ready": True}),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, challenge_ready=False),
        ])

        observer.observe.side_effect = scripted_upgrade_observer(seq, bot)
        stats = bot.run()

        self.assertEqual(stats["challenges_failed"], 1)
        self.assertEqual(stats["upgrades_completed"], 3)
        self.assertEqual(stats["bag_clears"], 2)
        self.assertEqual(stats["challenges_started"], 1)
        self.assertEqual(executor.open_upgrade.call_count, 3)
        executor.open_challenge.assert_called_once()
        executor.start_challenge.assert_called_once()

    def test_post_failure_challenge_retry_zero_never_reopens_after_upgrade(self):
        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=1.0,
            bag_transition_timeout_sec=2.0,
            challenge_retry_upgrade_count=0,
            mission_tap_count=0,
        )
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )
        main_ready = MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, challenge_ready=True, challenge_button_pos=(640, 130))
        seq = iter([
            MinigameObservation(screen_state=MinigameScreenState.CHALLENGE_FAILED, confirm_button_pos=(580, 516)),
            MinigameObservation(screen_state=MinigameScreenState.MAIN_ACTIVE, challenge_ready=True, upgrade_available=True, upgrade_button_pos=(66, 456)),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UNKNOWN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN),
            MinigameObservation(screen_state=MinigameScreenState.UPGRADE_OPEN, details={"unchanged": True}),
            main_ready,
            main_ready,
        ])

        observer.observe.side_effect = scripted_upgrade_observer(seq, bot)
        stats = bot.run()

        self.assertEqual(stats["challenges_failed"], 1)
        self.assertEqual(stats["upgrades_completed"], 1)
        self.assertEqual(stats["challenges_started"], 0)
        executor.open_challenge.assert_not_called()

    def test_unknown_failure_retains_recent_frames_and_exports_history_report(self):
        import json as _json
        from src.failure_report import save_failure_report

        clock = FakeClock(0.0)
        device = MagicMock()
        observer = MagicMock()
        executor = MagicMock()
        config = MinigameEventConfig(
            poll_interval_sec=1.0,
            max_consecutive_unknown=2,
            mission_tap_count=0,
        )
        bot = MinigameEventBot(
            device=device,
            config=config,
            observer=observer,
            executor=executor,
            clock=clock,
            sleeper=clock.advance,
        )

        frames = [
            (MinigameScreenState.CHALLENGE_RUNNING, np.full((24, 32, 3), 10, dtype=np.uint8)),
            (MinigameScreenState.UNKNOWN, np.full((24, 32, 3), 20, dtype=np.uint8)),
            (MinigameScreenState.UNKNOWN, np.full((24, 32, 3), 30, dtype=np.uint8)),
            (MinigameScreenState.UNKNOWN, np.full((24, 32, 3), 40, dtype=np.uint8)),
        ]
        idx = 0

        def next_obs():
            nonlocal idx
            state, img = frames[min(idx, len(frames) - 1)]
            idx += 1
            observer.last_screen = img
            return MinigameObservation(screen_state=state, details={"step": idx})

        observer.observe.side_effect = next_obs
        stats = bot.run()
        self.assertEqual(stats["status"], "failed")
        self.assertEqual(stats["reason"], "unknown_screen_limit")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_file = root / "bot.log"
            log_file.write_text("미니게임 실패\n", encoding="utf-8")
            report = save_failure_report(root, log_file, stats, bot, "test", "event")
            manifest = _json.loads((report / "history" / "frames.json").read_text(encoding="utf-8"))
            self.assertEqual(len(manifest), 4)
            self.assertEqual([entry["state"] for entry in manifest], ["challenge_running", "unknown", "unknown", "unknown"])
            self.assertTrue((report / "screen.png").is_file())
            self.assertTrue((report / "history" / "04.png").is_file())


if __name__ == "__main__":
    unittest.main()
