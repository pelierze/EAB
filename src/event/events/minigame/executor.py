"""Device input executor for the minigame event."""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from src.event.ports import DeviceLike, EventInputError

from .config import load_screen_layout
from .models import MinigameObservation


class MinigameExecutor:
    """Dispatches 1280x720 logical taps for minigame event actions."""

    def __init__(
        self,
        device: DeviceLike,
        layout: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.device = device
        self.layout = layout if layout is not None else load_screen_layout()

    def _layout_point(self, key: str) -> Optional[Tuple[int, int]]:
        coords = self.layout.get("points", {}).get(key)
        if coords and len(coords) == 2:
            return (int(coords[0]), int(coords[1]))
        return None

    def tap_point(self, point: Tuple[int, int], delay: float = 0.5) -> None:
        """Tap a validated 1280x720 logical coordinate on the device."""
        x, y = int(point[0]), int(point[1])
        ok = self.device.tap(x, y, delay=delay)
        if not ok:
            raise EventInputError(f"장치 탭 입력 실패: ({x}, {y})")

    def tap_fever(self, observation: MinigameObservation) -> None:
        """Tap the fever button using observed or layout coordinates."""
        point = observation.fever_button_pos or self._layout_point("fever_button")
        if point is None:
            raise EventInputError("피버 버튼 좌표가 관측되지 않았습니다.")
        self.tap_point(point)

    def open_bag(self, observation: MinigameObservation) -> None:
        """Open the minigame inventory using observed or layout coordinates."""
        point = observation.bag_button_pos or self._layout_point("bag_area")
        if point is None:
            raise EventInputError("가방 버튼 좌표가 관측되지 않았습니다.")
        self.tap_point(point)

    def clear_bag(self, observation: Optional[MinigameObservation] = None) -> None:
        """Tap the Sell All button inside the open storage modal."""
        point = (observation.confirm_button_pos if observation else None) or self._layout_point("sell_all_button")
        if point is None:
            raise EventInputError("일괄 판매 버튼 좌표가 설정되지 않았습니다.")
        self.tap_point(point)

    def close_bag(self) -> None:
        """Tap the modal close area below the storage popup."""
        point = self._layout_point("modal_close")
        if point is None:
            raise EventInputError("보관함 닫기 좌표가 설정되지 않았습니다.")
        self.tap_point(point)

    def open_upgrade(self, observation: MinigameObservation) -> None:
        """Open the upgrade drawer by tapping the left anvil icon."""
        point = observation.upgrade_button_pos or self._layout_point("upgrade_icon")
        if point is None:
            raise EventInputError("업그레이드 아이콘 좌표가 설정되지 않았습니다.")
        self.tap_point(point)

    def tap_first_upgrade(self, observation: Optional[MinigameObservation] = None) -> None:
        """Tap the leftmost upgrade card button inside the open upgrade drawer."""
        point = (observation.confirm_button_pos if observation else None) or self._layout_point("upgrade_first_button")
        if point is None:
            raise EventInputError("첫 번째 업그레이드 버튼 좌표가 설정되지 않았습니다.")
        self.tap_point(point)

    def close_upgrade(self) -> None:
        """Close the upgrade drawer by tapping the empty backdrop above it."""
        point = self._layout_point("upgrade_close")
        if point is None:
            raise EventInputError("업그레이드 닫기 좌표가 설정되지 않았습니다.")
        self.tap_point(point)

    def open_challenge(self, observation: MinigameObservation) -> None:
        """Open the challenge popup by tapping the top center Challenge button."""
        point = observation.challenge_button_pos or self._layout_point("challenge_top_button")
        if point is None:
            raise EventInputError("도전하기 버튼 좌표가 설정되지 않았습니다.")
        self.tap_point(point)

    def start_challenge(self, observation: Optional[MinigameObservation] = None) -> None:
        """Tap the bottom Challenge button inside the open Challenge popup."""
        point = (observation.confirm_button_pos if observation else None) or self._layout_point("challenge_popup_button")
        if point is None:
            raise EventInputError("도전하기 팝업 버튼 좌표가 설정되지 않았습니다.")
        self.tap_point(point)

    def tap_mission(self) -> None:
        """Tap the top-right mission box once without extra post-tap delay."""
        point = self._layout_point("mission_box")
        if point is None:
            raise EventInputError("미션 박스 좌표가 설정되지 않았습니다.")
        self.tap_point(point, delay=0.0)

    def close_popup(self, observation: MinigameObservation) -> None:
        """Dismiss an open confirmation or reward popup."""
        point = observation.confirm_button_pos or self._layout_point("modal_close")
        if point is None:
            raise EventInputError("팝업 닫기 좌표가 관측되지 않았습니다.")
        self.tap_point(point)
