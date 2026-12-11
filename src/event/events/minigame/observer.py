"""Language-independent screen observer skeleton for the minigame event."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from src.event.ports import DeviceLike

from .models import MinigameObservation


class MinigameObserver:
    """Classifies 1280x720 minigame frames using language-independent visual cues."""

    def __init__(
        self,
        device: DeviceLike,
        layout: Optional[Dict[str, Any]] = None,
        resource_dir: Optional[Path] = None,
    ) -> None:
        self.device = device
        self.layout = layout or {}
        self.resource_dir = Path(resource_dir) if resource_dir is not None else None

    def observe(self) -> MinigameObservation:
        """Capture and classify the current minigame screen."""
        raise NotImplementedError("미니게임 화면 템플릿 및 ROI 확정 후 구현 예정")

    def verify_fever_activated(self, timeout_sec: float = 3.0) -> bool:
        """Verify whether tapping the fever button transitioned the game into fever."""
        raise NotImplementedError("미니게임 화면 템플릿 및 ROI 확정 후 구현 예정")
