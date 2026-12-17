"""State-machine automation runner for the minigame event."""

from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from src.event.ports import (
    DeviceLike,
    EventEndedError,
    EventExecutor,
    EventInputError,
    EventObserver,
    EventRecognitionError,
)

from .config import MinigameEventConfig, load_event_config, load_screen_layout
from .diagnostics import MinigameEvidence
from .executor import MinigameExecutor
from .models import MinigameAction, MinigameObservation, MinigameScreenState, MinigameStats
from .observer import MinigameObserver
from .policy import MinigamePolicy

logger = logging.getLogger(__name__)


class _CaptureStopped(Exception):
    """A stop request interrupted a capture retry inside an action."""


MAIN_STATES = (
    MinigameScreenState.MAIN_ACTIVE,
    MinigameScreenState.MAIN_RESTING,
    MinigameScreenState.MAIN_FEVER_ACTIVE,
    MinigameScreenState.BAG_FULL,
)


class MinigameEventBot:
    """Runs periodic bag checks, rest-safe fever activation, and auto-upgrades."""

    PAUSE_SLEEP_SLICE_SEC = 0.25
    TRANSITION_POLL_SLICE_SEC = 0.4
    UPGRADE_SETTLE_DELAY_SEC = 1.0

    def __init__(
        self,
        device: DeviceLike,
        config: Optional[MinigameEventConfig] = None,
        layout: Optional[Dict[str, Any]] = None,
        resource_dir: Optional[Path] = None,
        runtime_dir: Optional[Path] = None,
        debug_mode: bool = False,
        observer: Optional[EventObserver] = None,
        executor: Optional[EventExecutor] = None,
        policy: Optional[MinigamePolicy] = None,
        clock: Optional[Callable[[], float]] = None,
        sleeper: Optional[Callable[[float], None]] = None,
    ) -> None:
        self.device = device
        self.config = config or load_event_config()
        self.layout = layout if layout is not None else load_screen_layout()
        self.resource_dir = Path(resource_dir) if resource_dir is not None else None
        self.runtime_dir = Path(runtime_dir) if runtime_dir is not None else None
        self.debug_mode = debug_mode
        self.observer = observer or MinigameObserver(
            device=device,
            layout=self.layout,
            resource_dir=self.resource_dir,
            retry_wait=self._wait_for_capture_retry,
        )
        self.executor = executor or MinigameExecutor(device=device, layout=self.layout)
        self.clock = clock or time.monotonic
        self.sleeper = sleeper or time.sleep
        self.policy = policy or MinigamePolicy(self.config, start_time=self.clock())
        self.stats = MinigameStats()
        self.user_action: Optional[str] = None
        self.paused: bool = False
        self._last_rest_skip_logged: bool = False
        self._pending_observation: Optional[MinigameObservation] = None
        self._mission_claim_pending: bool = False
        self._upgrades_in_current_cycle: int = 0
        self.diagnostic_history = MinigameEvidence(clock=self.clock)

    def _remember_frame(self, obs: Optional[MinigameObservation], label: Optional[str] = None) -> None:
        frame = getattr(self.observer, "last_screen", None)
        state = obs.screen_state.value if obs is not None else None
        details = obs.details if obs is not None else None
        self.diagnostic_history.remember(frame, state=state, label=label, details=details)

    def _observe(self, label: Optional[str] = None) -> MinigameObservation:
        obs = self.observer.observe()
        self._remember_frame(obs, label=label)
        return obs

    def set_user_action(self, action: str) -> None:
        """Receive pause, resume, or stop commands from the GUI thread."""
        self.user_action = action
        if action == "pause":
            self.paused = True
        elif action == "resume":
            self.paused = False

    def get_stats(self) -> Dict[str, Any]:
        """Return a thread-safe snapshot dictionary of current runtime statistics."""
        snapshot = self.stats.to_dict()
        if self.stats.start_time is not None and self.stats.end_time is None:
            snapshot["elapsed_time"] = max(0.0, time.time() - self.stats.start_time)
        snapshot["next_bag_check_sec"] = int(round(self.policy.seconds_until_next_bag_check(self.clock())))
        return snapshot

    def run(self) -> Dict[str, Any]:
        """Execute the minigame automation loop until stopped or failed."""
        self.stats = MinigameStats(start_time=time.time(), status="running")
        self._pending_observation = None
        self._mission_claim_pending = False
        self._upgrades_in_current_cycle = 0
        self.diagnostic_history.clear()
        consecutive_unknown = 0
        logger.info("미니게임 이벤트 자동화를 시작합니다.")

        try:
            while True:
                if not self._wait_if_paused():
                    self.stats.status = "stopped"
                    self.stats.reason = "user_stopped"
                    break

                if self.user_action == "stop":
                    self.stats.status = "stopped"
                    self.stats.reason = "user_stopped"
                    break

                if self._is_event_ended():
                    raise EventEndedError("이벤트 종료 시각이 지나 자동화를 중지합니다.")

                if self._pending_observation is not None:
                    observation = self._pending_observation
                    self._pending_observation = None
                else:
                    observation = self._observe()
                    if self.user_action == "stop":
                        self.stats.status = "stopped"
                        self.stats.reason = "user_stopped"
                        break

                if observation.screen_state == MinigameScreenState.UNKNOWN:
                    consecutive_unknown += 1
                    self.stats.unknown_count += 1
                    if consecutive_unknown > self.config.max_consecutive_unknown:
                        self.stats.status = "failed"
                        self.stats.reason = "unknown_screen_limit"
                        logger.error("미니게임 화면을 연속으로 판별하지 못해 중지합니다.")
                        break
                else:
                    consecutive_unknown = 0
                    if observation.screen_state in MAIN_STATES:
                        self._complete_upgrade_cycle_if_needed()

                now = self.clock()
                decision = self.policy.decide(observation, now)

                if decision.action == MinigameAction.STOP:
                    self.stats.status = "stopped"
                    self.stats.reason = decision.reason
                    break

                if decision.action == MinigameAction.CLOSE_POPUP:
                    self._last_rest_skip_logged = False
                    self._remember_frame(observation, label=f"before_{decision.action.value}")
                    if decision.reason == "challenge_failed":
                        logger.info("승급 도전 실패 팝업이 감지되어 돌아가기 버튼을 누릅니다.")
                        self.stats.challenges_failed += 1
                    elif decision.reason == "challenge_result":
                        logger.info("승급 도전 성공 팝업을 닫습니다.")
                    else:
                        logger.info("안내/레벨업 팝업을 닫습니다.")
                    self.executor.close_popup(observation)
                    next_obs = self._wait_for_states(
                        (
                            *MAIN_STATES,
                            MinigameScreenState.REWARD_POPUP,
                            MinigameScreenState.CONFIRM_POPUP,
                        ),
                        self.config.bag_transition_timeout_sec,
                    )
                    if next_obs is not None:
                        self._pending_observation = next_obs
                    if decision.reason == "challenge_failed":
                        self.policy.mark_challenge_failed(self.clock())
                        if self.config.challenge_retry_upgrade_count == 0:
                            logger.info("도전 재시도 업그레이드 사이클이 0회로 설정되어 이후 자동 도전하기를 재시도하지 않습니다.")
                        else:
                            logger.info(
                                "업그레이드 사이클 %d회 완료 전까지 자동 도전하기를 보류합니다.",
                                self.config.challenge_retry_upgrade_count,
                            )
                    elif decision.reason == "challenge_result":
                        self.policy.clear_challenge_backoff()
                    continue

                if decision.action == MinigameAction.CLEAR_BAG:
                    self._last_rest_skip_logged = False
                    self._remember_frame(observation, label=f"before_{decision.action.value}")
                    self._handle_clear_bag(observation)
                    continue

                if decision.action == MinigameAction.CHECK_BAG:
                    self._last_rest_skip_logged = False
                    self._remember_frame(observation, label=f"before_{decision.action.value}")
                    self._handle_check_bag(observation)
                    continue

                if decision.action == MinigameAction.OPEN_UPGRADE:
                    self._last_rest_skip_logged = False
                    self._remember_frame(observation, label=f"before_{decision.action.value}")
                    self._handle_open_upgrade(observation, reason=decision.reason)
                    continue

                if decision.action == MinigameAction.PERFORM_UPGRADE:
                    self._last_rest_skip_logged = False
                    self._remember_frame(observation, label=f"before_{decision.action.value}")
                    self._handle_perform_upgrade(observation)
                    continue

                if decision.action == MinigameAction.OPEN_CHALLENGE:
                    self._last_rest_skip_logged = False
                    self._remember_frame(observation, label=f"before_{decision.action.value}")
                    self._handle_open_challenge(observation)
                    continue

                if decision.action == MinigameAction.START_CHALLENGE:
                    self._last_rest_skip_logged = False
                    self._remember_frame(observation, label=f"before_{decision.action.value}")
                    self._handle_start_challenge(observation)
                    continue

                if decision.action == MinigameAction.ACTIVATE_FEVER:
                    self._last_rest_skip_logged = False
                    self._remember_frame(observation, label=f"before_{decision.action.value}")
                    self.stats.fever_attempts += 1
                    self.executor.tap_fever(observation)
                    activated = self.observer.verify_fever_activated(
                        timeout_sec=self.config.fever_verify_timeout_sec
                    )
                    if activated:
                        self.stats.fever_activations += 1
                        self.policy.clear_fever_backoff()
                        self._mission_claim_pending = True
                        logger.info("피버 버튼을 발동했습니다.")
                    else:
                        self.stats.fever_no_effect_backoffs += 1
                        self.policy.mark_fever_no_effect(self.clock())
                        logger.info(
                            "피버 발동이 확인되지 않아 휴식/미발동 상태로 판단하고 %ss 동안 재시도를 보류합니다.",
                            self.config.fever_rest_backoff_sec,
                        )
                    continue

                if decision.reason == "resting_skip_fever":
                    self.stats.fever_rest_skips += 1
                    if not self._last_rest_skip_logged:
                        logger.info("캐릭터 휴식 상태가 감지되어 피버 버튼 클릭을 건너뜁니다.")
                        self._last_rest_skip_logged = True
                else:
                    self._last_rest_skip_logged = False

                if self._should_claim_mission_now(observation, now):
                    self._handle_claim_mission()
                    continue

                self._interruptible_sleep(self.config.poll_interval_sec)

        except _CaptureStopped:
            self.stats.status = "stopped"
            self.stats.reason = "user_stopped"
        except EventEndedError as exc:
            logger.info("%s", exc)
            self.stats.status = "stopped"
            self.stats.reason = "event_ended"
        except (EventRecognitionError, EventInputError, NotImplementedError) as exc:
            logger.error("미니게임 이벤트 자동화 중단: %s", exc)
            self.stats.status = "failed"
            self.stats.reason = str(exc)

        return self._finish_stats()

    def _wait_for_states(
        self,
        target_states: tuple[MinigameScreenState, ...],
        timeout_sec: float,
    ) -> Optional[MinigameObservation]:
        deadline = self.clock() + max(0.0, float(timeout_sec))
        latest: Optional[MinigameObservation] = None
        while True:
            if self.user_action == "stop" or self.paused:
                return latest
            latest = self._observe()
            if latest.screen_state in target_states:
                return latest
            now = self.clock()
            if now >= deadline:
                return latest
            self._interruptible_sleep(min(self.TRANSITION_POLL_SLICE_SEC, max(0.0, deadline - now)))

    def _handle_check_bag(self, observation: MinigameObservation) -> None:
        self.stats.bag_checks += 1
        self.executor.open_bag(observation)
        next_obs = self._wait_for_states(
            (MinigameScreenState.BAG_OPEN, MinigameScreenState.CONFIRM_POPUP, MinigameScreenState.REWARD_POPUP),
            self.config.bag_transition_timeout_sec,
        )
        if next_obs is not None:
            self._pending_observation = next_obs
            if next_obs.screen_state not in (
                MinigameScreenState.BAG_OPEN,
                MinigameScreenState.CONFIRM_POPUP,
                MinigameScreenState.REWARD_POPUP,
            ):
                self._interruptible_sleep(self.TRANSITION_POLL_SLICE_SEC)

    def _handle_clear_bag(self, observation: MinigameObservation) -> None:
        sell_active = observation.details.get("sell_button_active", True)
        if not sell_active:
            self._interruptible_sleep(self.TRANSITION_POLL_SLICE_SEC)
            if self.user_action == "stop" or self.paused:
                return
            recheck = self._observe()
            if recheck.screen_state in MAIN_STATES:
                self._pending_observation = recheck
                self.policy.mark_bag_checked(self.clock())
                return
            if recheck.screen_state != MinigameScreenState.BAG_OPEN:
                self._pending_observation = recheck
                return
            observation = recheck
            sell_active = observation.details.get("sell_button_active", True)

        if not sell_active:
            logger.info("보관함이 비어 있어 일괄 판매 없이 창을 닫습니다.")
            self.executor.close_bag()
            next_obs = self._wait_for_states(MAIN_STATES, self.config.bag_transition_timeout_sec)
            if next_obs is not None:
                self._pending_observation = next_obs
            self.policy.mark_bag_checked(self.clock())
            return

        self.executor.clear_bag(observation)
        next_obs = self._wait_for_states(MAIN_STATES, self.config.bag_transition_timeout_sec)
        if next_obs is not None and next_obs.screen_state in MAIN_STATES:
            self.stats.bag_clears += 1
            self.policy.mark_bag_checked(self.clock())
            if self.policy.record_bag_sell():
                logger.info(
                    "장비 일괄 판매 %d회가 누적되어 업그레이드 확인을 다시 활성화합니다.",
                    self.config.upgrade_retry_sell_count,
                )
            self._pending_observation = next_obs
            self._mission_claim_pending = True
            logger.info("보관함 일괄 판매 완료 후 메인 화면으로 복귀했습니다.")
            return

        if next_obs is None or next_obs.screen_state == MinigameScreenState.BAG_OPEN:
            logger.info("일괄 판매 후 보관함 창이 남아 있어 닫기 영역을 누릅니다.")
            self.executor.close_bag()
            closed_obs = self._wait_for_states(MAIN_STATES, self.config.bag_transition_timeout_sec)
            if closed_obs is not None:
                self._pending_observation = closed_obs
        elif next_obs is not None:
            self._pending_observation = next_obs
        self.policy.mark_bag_checked(self.clock())

    def _handle_open_upgrade(
        self,
        observation: MinigameObservation,
        reason: str = "upgrade_available",
    ) -> None:
        if reason == "upgrade_new_badge":
            self.policy.mark_upgrade_new_checked()
            logger.info("새 업그레이드 표시(N)가 감지되어 작업 전 업그레이드 창 진입을 시도합니다.")
        else:
            logger.info("업그레이드 가능 화살표가 감지되어 업그레이드 창을 엽니다.")
        self.executor.open_upgrade(observation)
        next_obs = self._wait_for_states(
            (MinigameScreenState.UPGRADE_OPEN, MinigameScreenState.CONFIRM_POPUP, MinigameScreenState.REWARD_POPUP),
            self.config.bag_transition_timeout_sec,
        )
        if next_obs is not None:
            self._pending_observation = next_obs
            if next_obs.screen_state not in (
                MinigameScreenState.UPGRADE_OPEN,
                MinigameScreenState.CONFIRM_POPUP,
                MinigameScreenState.REWARD_POPUP,
            ):
                self._interruptible_sleep(self.TRANSITION_POLL_SLICE_SEC)

    def _complete_upgrade_cycle_if_needed(self) -> None:
        if self._upgrades_in_current_cycle <= 0:
            return
        self._upgrades_in_current_cycle = 0
        if self.policy.record_upgrade_cycle_completed():
            logger.info(
                "업그레이드 사이클 %d회가 완료되어 자동 도전하기를 다시 활성화합니다.",
                self.config.challenge_retry_upgrade_count,
            )

    def _close_upgrade_and_backoff(self) -> None:
        self.executor.close_upgrade()
        next_obs = self._wait_for_states(MAIN_STATES, self.config.bag_transition_timeout_sec)
        if next_obs is not None:
            self._pending_observation = next_obs
        self.policy.mark_upgrade_unavailable(self.clock())
        self._complete_upgrade_cycle_if_needed()
        if self.config.upgrade_retry_sell_count == 0:
            logger.info("업그레이드 재시도 판매 횟수가 0회로 설정되어 이후 자동 업그레이드를 재시도하지 않습니다.")
        else:
            logger.info(
                "장비 일괄 판매 %d회 완료 후 업그레이드를 다시 확인합니다.",
                self.config.upgrade_retry_sell_count,
            )

    def _handle_perform_upgrade(self, observation: MinigameObservation) -> None:
        current_obs = observation
        for _ in range(self.config.max_upgrades_per_visit):
            if self.user_action == "stop" or self.paused:
                return
            if current_obs.details.get("first_upgrade_red_cost", False):
                logger.info("업그레이드 비용 부족(빨간색 표시)으로 업그레이드 창을 닫습니다.")
                self._close_upgrade_and_backoff()
                return

            before_card = self.observer.extract_first_upgrade_card(getattr(self.observer, "last_screen", None))
            self.executor.tap_first_upgrade(current_obs)

            deadline = self.clock() + self.config.upgrade_effect_timeout_sec
            saw_transition = False
            upgraded = False

            while True:
                if self.user_action == "stop" or self.paused:
                    return
                latest = self._observe()
                if latest.screen_state in (MinigameScreenState.REWARD_POPUP, MinigameScreenState.CONFIRM_POPUP):
                    self._pending_observation = latest
                    return
                if latest.screen_state != MinigameScreenState.UPGRADE_OPEN:
                    saw_transition = True
                else:
                    after_card = self.observer.extract_first_upgrade_card(getattr(self.observer, "last_screen", None))
                    changed = bool(self.observer.card_changed(before_card, after_card))
                    if saw_transition or changed:
                        self._interruptible_sleep(self.UPGRADE_SETTLE_DELAY_SEC)
                        if self.user_action == "stop" or self.paused:
                            return
                        latest = self._observe()
                        if latest.screen_state in (
                            MinigameScreenState.REWARD_POPUP,
                            MinigameScreenState.CONFIRM_POPUP,
                        ):
                            self._pending_observation = latest
                            return
                        self.stats.upgrades_completed += 1
                        self._upgrades_in_current_cycle += 1
                        logger.info("업그레이드 1회를 완료했습니다. (누적 %d회)", self.stats.upgrades_completed)
                        if latest.screen_state != MinigameScreenState.UPGRADE_OPEN:
                            self._pending_observation = latest
                            if latest.screen_state in MAIN_STATES:
                                self._complete_upgrade_cycle_if_needed()
                            return
                        current_obs = latest
                        upgraded = True
                        break

                now = self.clock()
                if now >= deadline:
                    logger.info("업그레이드 반응이 없어(비용 부족) 업그레이드 창을 닫습니다.")
                    self._close_upgrade_and_backoff()
                    return
                self._interruptible_sleep(min(self.TRANSITION_POLL_SLICE_SEC, max(0.0, deadline - now)))

            if not upgraded:
                return

        self._close_upgrade_and_backoff()

    def _handle_open_challenge(self, observation: MinigameObservation) -> None:
        logger.info("도전하기 버튼(초록불 4개)이 활성화되어 도전하기 팝업을 엽니다.")
        self.executor.open_challenge(observation)
        next_obs = self._wait_for_states(
            (
                MinigameScreenState.CHALLENGE_OPEN,
                MinigameScreenState.CONFIRM_POPUP,
                MinigameScreenState.REWARD_POPUP,
            ),
            self.config.bag_transition_timeout_sec,
        )
        if next_obs is not None:
            self._pending_observation = next_obs
        if next_obs is None or next_obs.screen_state not in (
            MinigameScreenState.CHALLENGE_OPEN,
            MinigameScreenState.CONFIRM_POPUP,
            MinigameScreenState.REWARD_POPUP,
        ):
            self.policy.mark_challenge_backoff(self.clock())
            self._interruptible_sleep(self.TRANSITION_POLL_SLICE_SEC)

    def _handle_start_challenge(self, observation: MinigameObservation) -> None:
        popup_ready = bool(observation.details.get("popup_challenge_ready", observation.challenge_ready))
        if not popup_ready:
            logger.info("도전하기 팝업의 초록불 4개가 확인되지 않아 팝업을 닫습니다.")
            self.executor.close_popup(observation)
            next_obs = self._wait_for_states(MAIN_STATES, self.config.bag_transition_timeout_sec)
            if next_obs is not None:
                self._pending_observation = next_obs
            self.policy.mark_challenge_backoff(self.clock())
            return

        logger.info("도전하기 팝업에서 하단 도전하기 버튼(초록불 4개 확인)을 클릭합니다.")
        self.executor.start_challenge(observation)
        started_at = self.clock()
        deadline = started_at + self.config.challenge_start_timeout_sec
        saw_leave = False
        while True:
            if self.user_action == "stop" or self.paused:
                return
            latest = self._observe()
            if latest.screen_state != MinigameScreenState.CHALLENGE_OPEN:
                saw_leave = True
            if latest.screen_state in (
                MinigameScreenState.CHALLENGE_RUNNING,
                MinigameScreenState.CHALLENGE_RESULT,
                MinigameScreenState.CHALLENGE_FAILED,
                MinigameScreenState.REWARD_POPUP,
                MinigameScreenState.CONFIRM_POPUP,
                *MAIN_STATES,
            ):
                self.stats.challenges_started += 1
                self.policy.mark_challenge_backoff(self.clock())
                if latest.screen_state == MinigameScreenState.CHALLENGE_RUNNING:
                    logger.info("도전하기가 시작되었습니다. 완료될 때까지 대기합니다.")
                else:
                    logger.info("도전하기 진입 요청을 완료했습니다. (누적 %d회)", self.stats.challenges_started)
                self._pending_observation = latest
                return
            now = self.clock()
            if not saw_leave and (now - started_at) >= self.config.bag_transition_timeout_sec:
                break
            if now >= deadline:
                if saw_leave:
                    self.stats.challenges_started += 1
                    self.policy.mark_challenge_backoff(now)
                    logger.info("도전하기 시작 후 화면 전환을 계속 확인합니다.")
                    return
                break
            self._interruptible_sleep(min(self.TRANSITION_POLL_SLICE_SEC, max(0.0, deadline - now)))

        logger.info("도전하기 버튼 클릭 후 화면 전환이 확인되지 않아 팝업을 닫습니다.")
        self.executor.close_popup(MinigameObservation(screen_state=MinigameScreenState.CHALLENGE_OPEN))
        closed_obs = self._wait_for_states(MAIN_STATES, self.config.bag_transition_timeout_sec)
        if closed_obs is not None:
            self._pending_observation = closed_obs
        self.policy.mark_challenge_backoff(self.clock())

    def _should_claim_mission_now(self, observation: MinigameObservation, now: float) -> bool:
        if not self._mission_claim_pending or self.config.mission_tap_count <= 0:
            return False
        if observation.screen_state not in (
            MinigameScreenState.MAIN_ACTIVE,
            MinigameScreenState.MAIN_RESTING,
        ):
            return False
        fever_imminent = (
            self.config.auto_fever
            and observation.fever_ready
            and not self.policy.is_fever_in_backoff(now)
        )
        return not fever_imminent

    def _handle_claim_mission(self) -> None:
        self._mission_claim_pending = False
        tap_count = self.config.mission_tap_count
        for index in range(tap_count):
            if self.user_action == "stop" or self.paused:
                return
            self.executor.tap_mission()
            if index + 1 < tap_count:
                self._interruptible_sleep(self.config.mission_tap_interval_sec)
        self.stats.mission_claims += 1
        logger.info("우상단 미션 박스를 %d회 클릭했습니다.", tap_count)

    def _wait_for_capture_retry(self, delay: float) -> None:
        self._interruptible_sleep(delay)
        if not self._wait_if_paused():
            raise _CaptureStopped()
        if self._is_event_ended():
            raise EventEndedError("이벤트 종료 시각이 지나 자동화를 중지합니다.")

    def _wait_if_paused(self) -> bool:
        while self.paused and self.user_action != "stop":
            self.sleeper(self.PAUSE_SLEEP_SLICE_SEC)
        return self.user_action != "stop"

    def _interruptible_sleep(self, duration_sec: float) -> None:
        remaining = max(0.0, float(duration_sec))
        while remaining > 0.0:
            if self.user_action == "stop" or self.paused:
                return
            slice_sec = min(remaining, self.PAUSE_SLEEP_SLICE_SEC)
            self.sleeper(slice_sec)
            remaining -= slice_sec

    def _is_event_ended(self) -> bool:
        if not self.config.end_time:
            return False
        end_dt = datetime.fromisoformat(self.config.end_time)
        now_dt = datetime.now(tz=end_dt.tzinfo)
        return now_dt >= end_dt

    def _finish_stats(self) -> Dict[str, Any]:
        self.stats.end_time = time.time()
        if self.stats.start_time is not None:
            self.stats.elapsed_time = max(0.0, self.stats.end_time - self.stats.start_time)
        if self.stats.status == "running":
            self.stats.status = "stopped"
        return self.stats.to_dict()
