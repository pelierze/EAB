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
from .executor import MinigameExecutor
from .models import MinigameAction, MinigameScreenState, MinigameStats
from .observer import MinigameObserver
from .policy import MinigamePolicy

logger = logging.getLogger(__name__)


class MinigameEventBot:
    """Runs periodic bag checks and rest-safe fever activation for the minigame event."""

    PAUSE_SLEEP_SLICE_SEC = 0.25

    def __init__(
        self,
        device: DeviceLike,
        config: Optional[MinigameEventConfig] = None,
        layout: Optional[Dict[str, Any]] = None,
        resource_dir: Optional[Path] = None,
        runtime_dir: Optional[Path] = None,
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
        self.observer = observer or MinigameObserver(
            device=device,
            layout=self.layout,
            resource_dir=self.resource_dir,
        )
        self.executor = executor or MinigameExecutor(device=device)
        self.clock = clock or time.monotonic
        self.sleeper = sleeper or time.sleep
        self.policy = policy or MinigamePolicy(self.config, start_time=self.clock())
        self.stats = MinigameStats()
        self.user_action: Optional[str] = None
        self.paused: bool = False
        self._last_rest_skip_logged: bool = False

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
        return snapshot

    def run(self) -> Dict[str, Any]:
        """Execute the minigame automation loop until stopped or failed."""
        self.stats = MinigameStats(start_time=time.time(), status="running")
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

                observation = self.observer.observe()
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

                now = self.clock()
                decision = self.policy.decide(observation, now)

                if decision.action == MinigameAction.STOP:
                    self.stats.status = "stopped"
                    self.stats.reason = decision.reason
                    break

                if decision.action == MinigameAction.CLOSE_POPUP:
                    self._last_rest_skip_logged = False
                    self.executor.close_popup(observation)
                    continue

                if decision.action == MinigameAction.CLEAR_BAG:
                    self._last_rest_skip_logged = False
                    self.executor.clear_bag()
                    self.stats.bag_clears += 1
                    self.policy.mark_bag_checked(self.clock())
                    continue

                if decision.action == MinigameAction.CHECK_BAG:
                    self._last_rest_skip_logged = False
                    self.stats.bag_checks += 1
                    self.executor.open_bag(observation)
                    self.policy.mark_bag_checked(self.clock())
                    continue

                if decision.action == MinigameAction.ACTIVATE_FEVER:
                    self._last_rest_skip_logged = False
                    self.stats.fever_attempts += 1
                    self.executor.tap_fever(observation)
                    activated = self.observer.verify_fever_activated(
                        timeout_sec=self.config.fever_verify_timeout_sec
                    )
                    if activated:
                        self.stats.fever_activations += 1
                        self.policy.clear_fever_backoff()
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

                self._interruptible_sleep(self.config.poll_interval_sec)

        except EventEndedError as exc:
            logger.info("%s", exc)
            self.stats.status = "stopped"
            self.stats.reason = "event_ended"
        except (EventRecognitionError, EventInputError, NotImplementedError) as exc:
            logger.error("미니게임 이벤트 자동화 중단: %s", exc)
            self.stats.status = "failed"
            self.stats.reason = str(exc)

        return self._finish_stats()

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
