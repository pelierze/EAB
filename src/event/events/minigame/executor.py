"""Device input executor skeleton for the minigame event."""

from __future__ import annotations

from typing import Tuple

from src.event.ports import DeviceLike, EventInputError

from .models import MinigameObservation


class MinigameExecutor:
    """Dispatches 1280x720 logical taps for minigame event actions."""

    def __init__(self, device: DeviceLike) -> None:
        self.device = device

    def tap_point(self, point: Tuple[int, int], delay: float = 0.5) -> None:
        """Tap a validated 1280x720 logical coordinate on the device."""
        x, y = int(point[0]), int(point[1])
        ok = self.device.tap(x, y, delay=delay)
        if not ok:
            raise EventInputError(f"장치 탭 입력 실패: ({x}, {y})")

    def tap_fever(self, observation: MinigameObservation) -> None:
        """Tap the fever button using coordinates from the latest observation."""
        if observation.fever_button_pos is None:
            raise EventInputError("피버 버튼 좌표가 관측되지 않았습니다.")
        self.tap_point(observation.fever_button_pos)

    def open_bag(self, observation: MinigameObservation) -> None:
        """Open the minigame inventory using coordinates from the latest observation."""
        if observation.bag_button_pos is None:
            raise EventInputError("가방 버튼 좌표가 관측되지 않았습니다.")
        self.tap_point(observation.bag_button_pos)

    def clear_bag(self) -> None:
        """Execute the inventory clearing sequence inside the open bag screen."""
        raise NotImplementedError("가방 내부 정리 버튼 좌표 및 절차 확정 후 구현 예정")

    def close_popup(self, observation: MinigameObservation) -> None:
        """Dismiss an open confirmation or reward popup."""
        if observation.confirm_button_pos is None:
            raise NotImplementedError("팝업 닫기 좌표 및 절차 확정 후 구현 예정")
        self.tap_point(observation.confirm_button_pos)
