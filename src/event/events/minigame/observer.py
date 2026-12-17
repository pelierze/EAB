"""Language-independent screen observer for the minigame event."""

from __future__ import annotations

import logging
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

import cv2
import numpy as np

from src.chaos.template_masks import apply_exclusions, matches_fixed_mask
from src.event.ports import DeviceLike, EventRecognitionError
from src.image_matcher import read_image

from .config import load_screen_layout
from .models import MinigameObservation, MinigameScreenState

DEFAULT_RESOURCE_ROOT = Path(__file__).resolve().parents[4]
logger = logging.getLogger(__name__)
CAPTURE_ATTEMPTS = 3


class MinigameObserver:
    """Classifies 1280x720 minigame frames using language-independent visual cues."""

    def __init__(
        self,
        device: Optional[DeviceLike],
        layout: Optional[Dict[str, Any]] = None,
        resource_dir: Optional[Path] = None,
        retry_wait: Callable[[float], None] = time.sleep,
    ) -> None:
        self.device = device
        self.retry_wait = retry_wait
        self.layout = layout if layout is not None else load_screen_layout()
        self.resource_dir = Path(resource_dir) if resource_dir is not None else DEFAULT_RESOURCE_ROOT
        self.last_screen: Optional[np.ndarray] = None
        self._templates: Dict[str, np.ndarray] = {}

    def _get_template(self, marker_name: str) -> np.ndarray:
        if marker_name in self._templates:
            return self._templates[marker_name]
        marker = self.layout["markers"][marker_name]
        path = self.resource_dir / marker["file"]
        image = read_image(str(path), cv2.IMREAD_COLOR)
        if image is None:
            raise EventRecognitionError(f"미니게임 템플릿 이미지를 읽지 못했습니다: {path}")
        exclusions = marker.get("exclusions")
        if exclusions:
            image = apply_exclusions(image, exclusions, marker_name)
        self._templates[marker_name] = image
        return image

    @staticmethod
    def _normalize_frame(frame: np.ndarray) -> np.ndarray:
        if frame.ndim == 3 and frame.shape[2] == 4:
            frame = frame[:, :, :3]
        if frame.shape[:2] != (720, 1280):
            frame = cv2.resize(frame, (1280, 720), interpolation=cv2.INTER_AREA)
        return frame

    @staticmethod
    def _crop(frame: np.ndarray, roi: list[int]) -> np.ndarray:
        x, y, w, h = (int(v) for v in roi)
        return frame[y : y + h, x : x + w]

    def _match_marker(self, frame: np.ndarray, marker_name: str) -> Tuple[float, Tuple[int, int]]:
        marker = self.layout["markers"][marker_name]
        roi = marker["roi"]
        sample = self._crop(frame, roi)
        template = self._get_template(marker_name)[:, :, :3]
        result = cv2.matchTemplate(sample, template, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(result)
        cx = int(roi[0] + max_loc[0] + template.shape[1] // 2)
        cy = int(roi[1] + max_loc[1] + template.shape[0] // 2)
        return float(max_val), (cx, cy)

    def _matches_masked_marker(self, frame: np.ndarray, marker_name: str) -> bool:
        marker = self.layout["markers"][marker_name]
        sample = self._crop(frame, marker["roi"])
        template = self._get_template(marker_name)
        if sample.shape[:2] != template.shape[:2]:
            return False
        return matches_fixed_mask(
            sample,
            template,
            threshold=float(marker.get("threshold", 0.88)),
            max_error=float(marker.get("max_error", 0.10)),
        )

    @staticmethod
    def _count_red_pixels(roi_bgr: np.ndarray) -> int:
        hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
        mask = ((hsv[:, :, 0] <= 10) | (hsv[:, :, 0] >= 170)) & (hsv[:, :, 1] >= 120) & (hsv[:, :, 2] >= 90)
        return int(mask.sum())

    @staticmethod
    def _count_cyan_pixels(roi_bgr: np.ndarray) -> int:
        hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
        mask = (hsv[:, :, 0] >= 82) & (hsv[:, :, 0] <= 105) & (hsv[:, :, 1] >= 140) & (hsv[:, :, 2] >= 150)
        return int(mask.sum())

    @staticmethod
    def _count_fire_pixels(roi_bgr: np.ndarray) -> int:
        hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
        mask = (hsv[:, :, 0] <= 32) & (hsv[:, :, 1] >= 110) & (hsv[:, :, 2] >= 200)
        return int(mask.sum())

    @staticmethod
    def _count_active_fever_border_pixels(roi_bgr: np.ndarray) -> int:
        hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
        mask = (hsv[:, :, 0] <= 30) & (hsv[:, :, 1] >= 140) & (hsv[:, :, 2] >= 180)
        return int(mask.sum())

    @staticmethod
    def _count_upgrade_arrow_pixels(roi_bgr: np.ndarray) -> int:
        hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
        mask = ((hsv[:, :, 0] <= 25) | (hsv[:, :, 0] >= 170)) & (hsv[:, :, 1] >= 110) & (hsv[:, :, 2] >= 160)
        return int(mask.sum())

    @staticmethod
    def _count_cost_yellow_pixels(roi_bgr: np.ndarray) -> int:
        hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
        mask = (hsv[:, :, 0] >= 15) & (hsv[:, :, 0] <= 38) & (hsv[:, :, 1] >= 100) & (hsv[:, :, 2] >= 150)
        return int(mask.sum())

    @staticmethod
    def _count_cost_red_pixels(roi_bgr: np.ndarray) -> int:
        hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
        mask = ((hsv[:, :, 0] <= 10) | (hsv[:, :, 0] >= 168)) & (hsv[:, :, 1] >= 110) & (hsv[:, :, 2] >= 120)
        return int(mask.sum())

    @staticmethod
    def _count_challenge_green_pixels(roi_bgr: np.ndarray) -> int:
        hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
        mask = (hsv[:, :, 0] >= 35) & (hsv[:, :, 0] <= 85) & (hsv[:, :, 1] >= 80) & (hsv[:, :, 2] >= 80)
        return int(mask.sum())

    def _measure_challenge_dots(self, frame: np.ndarray, cfg: Optional[Dict[str, Any]]) -> Tuple[bool, list[int]]:
        if not cfg:
            return False, []
        slots = cfg.get("slots") or []
        min_px = int(cfg.get("min_pixels_per_dot", 50))
        counts = [self._count_challenge_green_pixels(self._crop(frame, slot)) for slot in slots]
        ready = len(counts) == 4 and all(c >= min_px for c in counts)
        return ready, counts

    def extract_first_upgrade_card(self, frame: Optional[np.ndarray]) -> Optional[np.ndarray]:
        """Crop the leftmost upgrade card ROI in 1280x720 logical coordinates."""
        if frame is None or not isinstance(frame, np.ndarray) or frame.size == 0:
            return None
        cfg = self.layout.get("color_regions", {}).get("upgrade_first_card")
        if not cfg:
            return None
        norm = self._normalize_frame(frame)
        return self._crop(norm, cfg["roi"]).copy()

    def card_changed(self, before: Optional[np.ndarray], after: Optional[np.ndarray]) -> bool:
        """Return True if the leftmost upgrade card visually changed after tapping."""
        if before is None or after is None or before.shape != after.shape:
            return False
        cfg = self.layout.get("color_regions", {}).get("upgrade_first_card", {})
        min_diff = float(cfg.get("min_change_diff", 8.0))
        mean_diff = float(np.abs(before.astype(np.float32) - after.astype(np.float32)).mean())
        return mean_diff >= min_diff

    def _point(self, key: str) -> Tuple[int, int]:
        coords = self.layout.get("points", {}).get(key)
        if not coords or len(coords) != 2:
            raise EventRecognitionError(f"레이아웃 좌표가 누락되었습니다: {key}")
        return (int(coords[0]), int(coords[1]))

    def _matches_levelup_banner(self, frame: np.ndarray, details: Dict[str, Any]) -> bool:
        cfg = self.layout.get("popup_regions", {}).get("levelup_banner")
        if not cfg:
            return False
        white_band = self._crop(frame, cfg["white_band_roi"])
        below_band = self._crop(frame, cfg["below_band_roi"])
        top_dim = self._crop(frame, cfg["top_dim_roi"])
        white_frac = float((white_band.min(axis=2) > 225).mean())
        below_mean = float(below_band.mean())
        top_mean = float(top_dim.mean())
        details["levelup_white_frac"] = round(white_frac, 4)
        details["levelup_below_mean"] = round(below_mean, 2)
        details["levelup_top_mean"] = round(top_mean, 2)
        return (
            white_frac >= float(cfg["min_white_fraction"])
            and below_mean <= float(cfg["max_below_mean"])
            and top_mean <= float(cfg["max_top_mean"])
        )

    def classify_frame(self, frame: np.ndarray, timestamp: float = 0.0) -> MinigameObservation:
        """Classify an in-memory 1280x720 BGR frame without language-dependent text."""
        if frame is None or not isinstance(frame, np.ndarray) or frame.size == 0:
            raise EventRecognitionError("빈 프레임은 판별할 수 없습니다.")

        norm = self._normalize_frame(frame)
        markers = self.layout["markers"]
        color_regions = self.layout["color_regions"]

        chest_score, _ = self._match_marker(norm, "bag_chest")
        coin_score, _ = self._match_marker(norm, "coin_icon")
        corner_score, _ = self._match_marker(norm, "storage_modal_corner")
        upgrade_corner_score = (
            self._match_marker(norm, "upgrade_drawer_corner")[0]
            if "upgrade_drawer_corner" in markers
            else 0.0
        )
        challenge_corner_score = (
            self._match_marker(norm, "challenge_modal_corner")[0]
            if "challenge_modal_corner" in markers
            else 0.0
        )
        challenge_running_score = (
            self._match_marker(norm, "challenge_running_gem")[0]
            if "challenge_running_gem" in markers
            else 0.0
        )
        challenge_result_corner_score = (
            self._match_marker(norm, "challenge_result_corner")[0]
            if "challenge_result_corner" in markers
            else 0.0
        )
        challenge_result_watermark_score = (
            self._match_marker(norm, "challenge_result_watermark")[0]
            if "challenge_result_watermark" in markers
            else 0.0
        )
        challenge_retry_icon_score = (
            self._match_marker(norm, "challenge_retry_icon")[0]
            if "challenge_retry_icon" in markers
            else 0.0
        )
        if "challenge_fail_back_button" in markers:
            challenge_fail_back_score, challenge_fail_back_pos = self._match_marker(norm, "challenge_fail_back_button")
        else:
            challenge_fail_back_score, challenge_fail_back_pos = 0.0, self._point("challenge_fail_back")

        chest_ok = chest_score >= float(markers["bag_chest"].get("threshold", 0.85))
        coin_ok = coin_score >= float(markers["coin_icon"].get("threshold", 0.85))
        corner_ok = corner_score >= float(markers["storage_modal_corner"].get("threshold", 0.85))
        upgrade_corner_ok = (
            "upgrade_drawer_corner" in markers
            and upgrade_corner_score >= float(markers["upgrade_drawer_corner"].get("threshold", 0.85))
        )
        challenge_corner_ok = (
            "challenge_modal_corner" in markers
            and challenge_corner_score >= float(markers["challenge_modal_corner"].get("threshold", 0.85))
        )
        challenge_running_ok = (
            "challenge_running_gem" in markers
            and challenge_running_score >= float(markers["challenge_running_gem"].get("threshold", 0.85))
        )
        challenge_retry_icon_ok = (
            "challenge_retry_icon" in markers
            and challenge_retry_icon_score >= float(markers["challenge_retry_icon"].get("threshold", 0.85))
        )
        challenge_result_corner_ok = (
            "challenge_result_corner" in markers
            and challenge_result_corner_score >= float(markers["challenge_result_corner"].get("threshold", 0.85))
        )
        challenge_result_watermark_ok = (
            "challenge_result_watermark" in markers
            and challenge_result_watermark_score
            >= float(markers["challenge_result_watermark"].get("threshold", 0.85))
        )
        challenge_fail_back_ok = (
            "challenge_fail_back_button" in markers
            and challenge_fail_back_score >= float(markers["challenge_fail_back_button"].get("threshold", 0.85))
        )

        details: Dict[str, Any] = {
            "bag_chest_score": round(chest_score, 4),
            "coin_icon_score": round(coin_score, 4),
            "storage_modal_corner_score": round(corner_score, 4),
            "upgrade_drawer_corner_score": round(upgrade_corner_score, 4),
            "challenge_modal_corner_score": round(challenge_corner_score, 4),
            "challenge_running_gem_score": round(challenge_running_score, 4),
            "challenge_retry_icon_score": round(challenge_retry_icon_score, 4),
            "challenge_result_corner_score": round(challenge_result_corner_score, 4),
            "challenge_result_watermark_score": round(challenge_result_watermark_score, 4),
            "challenge_fail_back_score": round(challenge_fail_back_score, 4),
        }

        if corner_ok:
            sell_active = self._matches_masked_marker(norm, "sell_all_button")
            details["sell_button_active"] = sell_active
            if sell_active or not (chest_ok and coin_ok):
                confirm_pos = self._point("sell_all_button") if sell_active else self._point("modal_close")
                return MinigameObservation(
                    screen_state=MinigameScreenState.BAG_OPEN,
                    confirm_button_pos=confirm_pos,
                    timestamp=timestamp,
                    details=details,
                )

        if upgrade_corner_ok and not (chest_ok and coin_ok):
            cost_cfg = color_regions.get("upgrade_first_cost")
            if cost_cfg:
                cost_roi = self._crop(norm, cost_cfg["roi"])
                red_px = self._count_cost_red_pixels(cost_roi)
                yellow_px = self._count_cost_yellow_pixels(cost_roi)
                min_red = int(cost_cfg.get("min_red_pixels", 35))
                details["upgrade_cost_red_px"] = red_px
                details["upgrade_cost_yellow_px"] = yellow_px
                details["first_upgrade_red_cost"] = (red_px >= min_red) and (red_px >= yellow_px)
            return MinigameObservation(
                screen_state=MinigameScreenState.UPGRADE_OPEN,
                confirm_button_pos=self._point("upgrade_first_button"),
                timestamp=timestamp,
                details=details,
            )

        if challenge_corner_ok and not corner_ok and not upgrade_corner_ok and not (chest_ok and coin_ok):
            popup_ready, popup_counts = self._measure_challenge_dots(
                norm, color_regions.get("challenge_popup_dots")
            )
            details["challenge_popup_dots"] = popup_counts
            details["popup_challenge_ready"] = popup_ready
            return MinigameObservation(
                screen_state=MinigameScreenState.CHALLENGE_OPEN,
                challenge_ready=popup_ready,
                confirm_button_pos=self._point("challenge_popup_button") if popup_ready else self._point("modal_close"),
                timestamp=timestamp,
                details=details,
            )

        if (
            challenge_result_corner_ok
            and challenge_result_watermark_ok
            and not corner_ok
            and not upgrade_corner_ok
            and not challenge_corner_ok
            and not (chest_ok and coin_ok)
        ):
            return MinigameObservation(
                screen_state=MinigameScreenState.CHALLENGE_RESULT,
                confirm_button_pos=self._point("challenge_result_confirm"),
                timestamp=timestamp,
                details=details,
            )

        if (
            challenge_result_corner_ok
            and challenge_fail_back_ok
            and not challenge_result_watermark_ok
            and not corner_ok
            and not upgrade_corner_ok
            and not challenge_corner_ok
            and not (chest_ok and coin_ok)
        ):
            return MinigameObservation(
                screen_state=MinigameScreenState.CHALLENGE_FAILED,
                confirm_button_pos=challenge_fail_back_pos,
                timestamp=timestamp,
                details=details,
            )

        if (challenge_running_ok or challenge_retry_icon_ok) and not (chest_ok and coin_ok):
            return MinigameObservation(
                screen_state=MinigameScreenState.CHALLENGE_RUNNING,
                timestamp=timestamp,
                details=details,
            )

        if chest_ok and coin_ok:
            bag_full_cfg = color_regions["bag_full_badge"]
            stamina_cfg = color_regions["stamina_working"]
            fever_cfg = color_regions["fever_ready_flame"]
            fever_active_cfg = color_regions.get("fever_active_border")
            upgrade_arrow_cfg = color_regions.get("upgrade_available_arrow")
            upgrade_new_cfg = color_regions.get("upgrade_new_badge")

            red_px = self._count_red_pixels(self._crop(norm, bag_full_cfg["roi"]))
            cyan_px = self._count_cyan_pixels(self._crop(norm, stamina_cfg["roi"]))
            fire_px = self._count_fire_pixels(self._crop(norm, fever_cfg["roi"]))
            fever_active_px = (
                self._count_active_fever_border_pixels(self._crop(norm, fever_active_cfg["roi"]))
                if fever_active_cfg
                else 0
            )
            upgrade_arrow_px = (
                self._count_upgrade_arrow_pixels(self._crop(norm, upgrade_arrow_cfg["roi"]))
                if upgrade_arrow_cfg
                else 0
            )
            upgrade_new_badge_px = (
                self._count_upgrade_arrow_pixels(self._crop(norm, upgrade_new_cfg["roi"]))
                if upgrade_new_cfg
                else 0
            )

            bag_full = red_px >= int(bag_full_cfg["min_pixels"])
            is_working = cyan_px >= int(stamina_cfg["min_pixels"])
            fever_active = bool(fever_active_cfg) and fever_active_px >= int(fever_active_cfg["min_pixels"])
            fever_ready = (not fever_active) and (fire_px >= int(fever_cfg["min_pixels"]))
            upgrade_available = bool(upgrade_arrow_cfg) and upgrade_arrow_px >= int(upgrade_arrow_cfg["min_pixels"])
            upgrade_new_badge = bool(upgrade_new_cfg) and upgrade_new_badge_px >= int(upgrade_new_cfg["min_pixels"])
            challenge_ready, top_counts = self._measure_challenge_dots(
                norm, color_regions.get("challenge_top_dots")
            )

            details.update(
                {
                    "bag_full_red_px": red_px,
                    "stamina_cyan_px": cyan_px,
                    "fever_fire_px": fire_px,
                    "fever_active_border_px": fever_active_px,
                    "upgrade_arrow_px": upgrade_arrow_px,
                    "upgrade_new_badge_px": upgrade_new_badge_px,
                    "challenge_top_dots": top_counts,
                }
            )

            if bag_full:
                screen_state = MinigameScreenState.BAG_FULL
            elif fever_active:
                screen_state = MinigameScreenState.MAIN_FEVER_ACTIVE
            elif is_working:
                screen_state = MinigameScreenState.MAIN_ACTIVE
            else:
                screen_state = MinigameScreenState.MAIN_RESTING

            return MinigameObservation(
                screen_state=screen_state,
                fever_ready=fever_ready,
                is_resting=(screen_state == MinigameScreenState.MAIN_RESTING),
                bag_full_indicator=bag_full,
                upgrade_available=upgrade_available,
                upgrade_new_badge=upgrade_new_badge,
                challenge_ready=challenge_ready,
                fever_button_pos=self._point("fever_button"),
                bag_button_pos=self._point("bag_area"),
                upgrade_button_pos=self._point("upgrade_icon") if (upgrade_available or upgrade_new_badge) else None,
                challenge_button_pos=self._point("challenge_top_button") if challenge_ready else None,
                timestamp=timestamp,
                details=details,
            )

        if self._matches_levelup_banner(norm, details):
            return MinigameObservation(
                screen_state=MinigameScreenState.REWARD_POPUP,
                confirm_button_pos=self._point("modal_close"),
                timestamp=timestamp,
                details=details,
            )

        return MinigameObservation(
            screen_state=MinigameScreenState.UNKNOWN,
            timestamp=timestamp,
            details=details,
        )

    def observe(self) -> MinigameObservation:
        """Capture and classify the current minigame screen."""
        if self.device is None:
            raise EventRecognitionError("화면 캡처 장치가 설정되지 않았습니다.")
        for attempt in range(1, CAPTURE_ATTEMPTS + 1):
            try:
                frame = self.device.capture_frame()
            except (OSError, subprocess.TimeoutExpired, cv2.error) as exc:
                reason = f"{type(exc).__name__}: {exc}"
            else:
                if isinstance(frame, np.ndarray) and frame.size:
                    if attempt > 1:
                        logger.info("미니게임 화면 캡처 정상 복구 (%d/%d)", attempt, CAPTURE_ATTEMPTS)
                    self.last_screen = frame
                    return self.classify_frame(frame, timestamp=time.monotonic())
                reason = "빈 프레임" if frame is None else f"유효하지 않은 프레임 ({type(frame).__name__})"
            logger.warning("미니게임 화면 캡처 실패 (%d/%d, %s): %s",
                           attempt, CAPTURE_ATTEMPTS, type(self.device).__name__, reason)
            if attempt < CAPTURE_ATTEMPTS:
                self.retry_wait(0.5)
        raise EventRecognitionError(f"장치에서 화면 프레임을 캡처하지 못했습니다. ({CAPTURE_ATTEMPTS}회 연속 실패)")

    def verify_fever_activated(
        self,
        timeout_sec: float = 3.0,
        poll_interval: float = 0.4,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> bool:
        """Verify whether tapping the fever button transitioned the game out of ready state."""
        deadline = clock() + max(0.0, float(timeout_sec))
        while True:
            obs = self.observe()
            if obs.screen_state == MinigameScreenState.MAIN_FEVER_ACTIVE:
                return True
            if obs.screen_state in (MinigameScreenState.MAIN_ACTIVE, MinigameScreenState.MAIN_RESTING) and not obs.fever_ready:
                return True
            now = clock()
            if now >= deadline:
                return False
            sleeper(min(poll_interval, max(0.0, deadline - now)))
