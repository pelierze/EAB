"""Bounded, stoppable hero recruitment ending before exploration entry."""

import logging
import shutil
import threading
import time
from pathlib import Path

import cv2

from src.image_matcher import detect_clipped_black_edge
from .debug import ExplorationEvidence
from .observer import KnightObserver, RecruitmentObserver
from .errors import RecognitionPending
from .pause import ResumeExploration

logger = logging.getLogger(__name__)


def _stove_viewport(screen):
    """Fit centered 16:9 controls even when the background fills one axis."""
    def band(lines, limit):
        if lines[0].any():
            return 0
        for index, active in enumerate(lines[:limit + 1].any(axis=(1, 2))):
            if active:
                return index
        return None

    # Limit trimming to 2.5% per edge. Reject fades, large bars and clipping.
    columns = screen.swapaxes(0, 1)
    left, right = band(columns, 32), band(columns[::-1], 32)
    top, bottom = band(screen, 18), band(screen[::-1], 18)
    margins = (left, right, top, bottom)
    if (None in margins or not any(margins) or left != right or top != bottom):
        return None, margins
    x = max(left, round(top * 16 / 9))
    y = max(top, round(left * 9 / 16))
    return (x, y, 1280 - 2*x, 720 - 2*y), margins


class _Stopped(Exception):
    pass


class RecognitionTimeout(RuntimeError):
    """A read-only observation window expired, rather than a policy failure."""


class PartyCostExceededError(RuntimeError):
    """Raised when hero recruitment fails due to exceeding party cost or missing hero."""
    def __init__(self, hero_name, class_id=None, fallback_hero=None, message=None):
        self.hero_name = hero_name
        self.class_id = class_id
        self.fallback_hero = fallback_hero
        default_msg = f"'{hero_name}' 목록 미노출 (영웅 미소지 또는 파티 코스트 초과)"
        super().__init__(message or default_msg)


class KnightRecruitmentBot:
    def __init__(self, adb_controller, resource_root, runtime_dir, observer=None):
        self.adb = adb_controller
        self._viewport = None
        self._viewport_margins = None
        self.observer = observer or KnightObserver(resource_root)
        self.stop_event = threading.Event()
        self.runtime_dir = Path(runtime_dir) / "exploration"
        self.diagnostic_files = set()
        self.diagnostic_history = ExplorationEvidence()
        self.stats = {"phase": "준비", "status": "ready", "reason": "", "clicks": 0}
        self.sequence = 0
        self.hero_name = "그림자 로제"
        self.completion_phase = "그림자 로제 영입 완료"
        self.completion_reason = "기사 영입 완료 후 종료"

    def set_user_action(self, action):
        if action == "stop":
            self.stop_event.set()

    def get_stats(self):
        return dict(self.stats)

    def _check_stop(self):
        if self.stop_event.is_set():
            raise _Stopped()
        control = getattr(self, 'pause_control', None)
        if control and control.requested.is_set():
            control.acknowledged.set()
            try:
                while control.requested.is_set():
                    if self.stop_event.wait(.05):
                        raise _Stopped()
                if self.stop_event.is_set():
                    raise _Stopped()
                raise ResumeExploration()
            finally:
                control.acknowledged.clear()

    def _prepare_screen(self, screen):
        self.observer.validate_screen(screen)
        self._check_clipped_edge(screen)
        view, margins = None, None
        if (getattr(self.adb, "backend_name", None) == "Win32 (STOVE)"
                and screen.shape[:2] == (720, 1280)):
            view, margins = _stove_viewport(screen)
        if view != self._viewport or (view and margins != self._viewport_margins):
            self._viewport = view
            self._viewport_margins = margins
            logger.info("자동 탐사: STOVE 화면 보정 %s, 여백(좌/우/상/하)=%s",
                        view or "해제", margins)
        if view is None:
            return screen
        x, y, w, h = view
        return cv2.resize(screen[y:y+h, x:x+w], (1280, 720))

    def _input_point(self, px, py):
        if self._viewport is None:
            return px, py
        x, y, w, h = self._viewport
        return x + round(px * w / 1280), y + round(py * h / 720)

    def _capture(self):
        self._check_stop()
        screen = self.adb.capture_frame()
        if screen is None:
            raise RuntimeError("화면 캡처 실패 — 이전 화면으로 입력하지 않습니다.")
        self._check_stop()
        screen = self._prepare_screen(screen)
        self.last_screen = screen
        self._remember_evidence(screen)
        return screen

    def _check_clipped_edge(self, screen):
        edge = detect_clipped_black_edge(screen)
        if edge and not getattr(self, '_clipped_edge_warned', False):
            self._clipped_edge_warned = True
            edge_labels = {'left': '왼쪽', 'right': '오른쪽', 'top': '위쪽', 'bottom': '아래쪽'}
            logger.warning(
                '⚠️ 게임 화면 %s 가장자리가 검은색으로 잘려 캡처되었습니다. 게임 창이 모니터 화면 밖으로 벗어나 있거나 최소화되어 있으면 정상 동작하지 않습니다. 창 전체를 모니터 화면 안에 배치해 주세요.',
                edge_labels.get(edge, edge),
            )
        elif not edge:
            self._clipped_edge_warned = False

    def _remember_evidence(self, screen, state=None, label=None):
        if not isinstance(getattr(self, 'diagnostic_history', None), ExplorationEvidence):
            return
        try:
            self.diagnostic_history.remember(
                screen, phase=self.stats.get('phase'), state=state,
                pending=getattr(self, '_story_skip_confirmation_pending', False), label=label)
        except Exception:
            logger.warning('탐사 화면 이력 보관 실패', exc_info=True)

    def _record(self, label):
        trace = getattr(self, 'debug_recorder', None)
        if trace and label in ('failed', 'hero_missing_or_cost_exceeded'):
            trace.failure(self, label)
        if not getattr(self, 'diagnostic_capture', False):
            if label in ('before_input', 'before_scroll') and getattr(self, 'last_screen', None) is not None:
                self._remember_evidence(self.last_screen, label=label)
            return
        if self.screen_path.exists():
            self.sequence += 1
            shutil.copyfile(self.screen_path, self.runtime_dir / f"{self.sequence:02d}_{label}.png")

    def _wait(self, phase, predicate):
        self.stats["phase"] = phase
        logger.info("자동 탐사: %s", phase)
        deadline = time.monotonic() + self.observer.config["timeout_seconds"]
        previous, count = None, 0
        while time.monotonic() < deadline:
            try:
                value = predicate(self._capture())
            except RecognitionPending as exc:
                value = None
                trace = getattr(self, 'debug_recorder', None)
                if trace:
                    trace.event('pending', phase=phase, reason=str(exc))
            self._check_stop()
            trace = getattr(self, 'debug_recorder', None)
            if trace:
                trace.event('observation', stage=type(self).__name__, phase=phase,
                            result=value, stable_count=(count + 1 if value == previous else 1)
                            if value is not None else 0)
            if value is not None:
                # Stable outcomes must refer to the same position, not just any match.
                if value == previous:
                    count += 1
                else:
                    previous, count = value, 1
                if count >= self.observer.config["stable_frames"]:
                    self._record("observed")
                    return value
            else:
                previous, count = None, 0
            if self.stop_event.wait(self.observer.config["poll_seconds"]):
                raise _Stopped()
        raise RecognitionTimeout(f"{phase}: 대기 시간 초과. 화면 또는 대상 영웅을 확인해 주세요.")

    def _tap(self, bounds):
        self._check_stop()
        x, y, w, h = bounds
        px, py = int(x + w // 2), int(y + h // 2)
        if not (0 <= px < 1280 and 0 <= py < 720):
            raise RuntimeError("클릭 좌표가 화면 밖입니다.")
        self._record("before_input")
        self._check_stop()
        px, py = self._input_point(px, py)
        if not self.adb.tap(px, py, delay=0):
            raise RuntimeError("ADB 입력 실패 — 중복 입력하지 않고 중지합니다.")
        self.stats["clicks"] += 1
        trace = getattr(self, 'debug_recorder', None)
        if trace:
            trace.event('input', stage=type(self).__name__, phase=self.stats.get('phase'),
                        bounds=bounds, point=[px, py])
        logger.info("자동 탐사 입력: (%s, %s)", px, py)
        if self.stop_event.wait(self.observer.config["poll_seconds"]):
            raise _Stopped()

    def _point(self, name):
        x, y = self.observer.config[name]
        self._tap((x, y, 0, 0))

    def _entry(self, screen):
        if self.observer.completed(screen):
            return ("done",)
        button = self.observer.find(screen, "start")
        if button:
            return ("start", *button)
        theme = self.observer.theme.observe(screen)
        if theme.state in ('unselected', 'selected') and theme.bounds:
            return ("theme",)
        return None

    def _theme_ready(self, screen):
        if self.observer.find(screen, "unlock"):
            return ("popup",)
        theme = self.observer.theme.observe(screen)
        return (theme.state, *theme.bounds) if theme.bounds else None

    def _theme_confirm(self, screen):
        if self.observer.theme.observe(screen).state == "selected":
            return self.observer.find(screen, "confirm_theme")
        return None

    def _filter_button(self, screen):
        if self.observer.find(screen, "knight_header") and not self.observer.find(screen, "filter_panel"):
            return self.observer.find(screen, "filter")
        return None

    def _element_state(self, screen):
        if not self.observer.find(screen, "filter_panel"):
            return None
        for other in ("fire_2", "ice_2", "forest_2", "light_2"):
            if self.observer.find(screen, other):
                raise RuntimeError("다른 속성이 이미 선택되어 있습니다. 필터를 초기화한 뒤 다시 실행해 주세요.")
        selected = self.observer.find(screen, "dark_2")
        plain = self.observer.find(screen, "dark_1")
        if selected and not plain:
            return ("selected", *selected)
        if plain and not selected:
            return ("unselected", *plain)
        return None

    def _target_portrait(self, screen):
        if self.observer.find(screen, "knight_header") and not self.observer.find(screen, "filter_panel"):
            return self.observer.find(screen, "rose")
        return None

    def _configure_element_filter(self):
        # Verify the class while the list is visible. The popup may hide every
        # list icon, so later checks use only the popup and its element buttons.
        self._wait(f"{self.hero_name}: 목록 및 필터 버튼 확인", self._filter_button)

        def menu_state(screen):
            if self.observer.find(screen, "filter_panel"):
                return ("open",)
            button = self._filter_button(screen)
            return ("closed", *button) if button else None

        def element_state(screen):
            value = self._element_state(screen)
            if value is not None:
                return value
            menu = menu_state(screen)
            return menu if menu and menu[0] == "closed" else None

        def settle():
            if self.stop_event.wait(self.observer.config.get("filter_settle_seconds", 1)):
                raise _Stopped()

        for attempt in range(1, 4):
            try:
                menu = self._wait("속성 필터 메뉴 상태 확인", menu_state)
                if menu[0] == "closed":
                    if menu_state(self._capture()) != menu:
                        continue
                    self._tap(menu[1:])
                    settle()
                    menu = self._wait("속성 필터 열림 확인", menu_state)
                    if menu[0] != "open":
                        logger.warning("필터 열림 변화 없음 — 현재 상태 재확인 (%d/3)", attempt)
                        continue
                before = self._wait("속성 버튼 상태 확인", element_state)
                if before[0] == "closed":
                    continue
                if before[0] == "selected":
                    logger.info("자동 탐사: 속성 선택 완료 확인 — 이미 선택되어 있어 입력 생략")
                    return
                fresh = self._element_state(self._capture())
                if fresh != before:
                    continue
                self._tap(before[1:])
                settle()
                after = self._wait("속성 선택 완료 확인", element_state)
                if after[0] == "selected":
                    _, x, y, w, h = after
                    _, ox, oy, ow, oh = before
                    if abs(x+w/2-ox-ow/2) < 10 and abs(y+h/2-oy-oh/2) < 10:
                        return
                logger.warning("속성 버튼 선택 변화 미확인 — 현재 상태 재확인 (%d/3)", attempt)
            except RecognitionTimeout:
                logger.warning("필터/속성 상태 확인 지연 — 현재 상태 재확인 (%d/3)", attempt)
        raise RecognitionTimeout("필터/속성 선택을 3회 확인하지 못했습니다 — 추가 입력 없이 중지합니다.")

    def _recruit(self, screen):
        if self._selected_portrait(screen):
            return self.observer.find(screen, "recruit_active")
        return None

    def _select_hero(self, portrait):
        self._selection_target = portrait
        self._tap(portrait)

    def _selected_portrait(self, screen):
        target = getattr(self, '_selection_target', None)
        if target is None:
            portrait = self._target_portrait(screen)
        else:
            # Verify the clicked copy even when several copies are visible.
            if self.observer.find(screen, 'filter_panel'):
                return None
            x, y, w, h = target
            x1, y1 = max(0, x - 12), max(0, y - 12)
            x2, y2 = min(1280, x + w + 12), min(720, y + h + 12)
            hero = getattr(self, 'active_hero', None)
            marker = hero['portrait'] if hero else 'rose'
            portrait = self.observer.find(screen, marker, (x1, y1, x2-x1, y2-y1))
        if portrait and self.observer.hero_selected(screen, portrait):
            return portrait
        return None

    def _class_button(self, screen):
        return self.observer.knight_button(screen)

    def _current_completed(self, screen):
        return self.observer.completed(screen)

    def _confirm_recruitment(self):
        sent_at = time.monotonic()
        retries = 0

        def outcome(screen):
            if self._current_completed(screen):
                return ("done",)
            if retries < 2 and time.monotonic() - sent_at >= 3:
                # _recruit checks the same clicked hero's portrait, gold
                # selection outline, closed filter and active recruit button.
                button = self._recruit(screen)
                if button:
                    return ("retry", *button)
            return None

        while True:
            state = self._wait(f"{self.hero_name} 영입 완료 확인", outcome)
            if state[0] == "done":
                return
            fresh = self._capture()
            if self._current_completed(fresh) or self._recruit(fresh) != state[1:]:
                continue
            retries += 1
            logger.warning("%s 영입 완료 미확인 — 같은 영웅 선택 및 활성 버튼 확인 후 재입력 (%d/2)",
                           self.hero_name, retries)
            self._tap(state[1:])
            sent_at = time.monotonic()

    def _recruit_one(self):
        self._selection_target = None
        self._tap(self._wait(f"{self.hero_name}: 직업 영입권 확인", self._class_button))
        self._configure_element_filter()
        self._point("filter_dismiss_point")
        self._select_hero(self._wait(f"{self.hero_name} 찾기 (스크롤 없음)", self._target_portrait))
        self._tap(self._wait(f"{self.hero_name} 선택 및 영입 버튼 확인", self._recruit))
        self._confirm_recruitment()

    def _recruit_all(self):
        self._recruit_one()

    def run(self):
        self.stats["status"] = "running"
        try:
            entry = self._wait("탐사 시작 화면 확인", self._entry)
            if entry[0] != "done":
                if entry[0] in ("start", "theme"):
                    if entry[0] == "start":
                        self._tap(entry[1:])
                    theme = self._wait("고용 서약서 화면 대기", self._theme_ready)
                    if theme[0] == "popup":
                        self._point("popup_dismiss_point")
                        theme = self._wait("해금 팝업 닫힘 확인", lambda s: None if self.observer.find(s, "unlock") else self._theme_ready(s))
                    if theme[0] == "unselected":
                        self._tap(theme[1:])
                    self._tap(self._wait("고용 서약서 선택 완료 확인", self._theme_confirm))
                self._recruit_all()
            self.stats.update(status="completed", phase=self.completion_phase, reason=self.completion_reason)
            if "recruited" in self.stats:
                self.stats["recruited"] = len(self.observer.heroes)
            self._record("completed")
        except _Stopped:
            self.stats.update(status="stopped", reason="사용자 중지")
        except PartyCostExceededError as exc:
            self.stats.update(status="failed", phase="영웅 소지/코스트 오류", reason=str(exc))
            self._record("hero_missing_or_cost_exceeded")
            logger.error("영웅 영입 실패: %s", exc)
        except Exception as exc:
            self.stats.update(status="failed", reason=str(exc))
            self._record("failed")
            logger.exception("자동 탐사 중지: %s", exc)
        logger.info("자동 탐사 결과: %s, %s", self.stats["status"], self.stats["reason"])
        return self.get_stats()


class PartyRecruitmentBot(KnightRecruitmentBot):
    """Use one verified recruitment sequence for each configured class."""

    def __init__(self, adb_controller, resource_root, runtime_dir, hero_ids=None, observer=None, auto_fallback=True):
        observer = observer or RecruitmentObserver(resource_root, hero_ids)
        super().__init__(adb_controller, resource_root, runtime_dir, observer)
        self.active_hero = observer.heroes[0]
        self.completion_phase = "영웅 4명 영입 완료"
        self.completion_reason = "탐사 입장 전 중지"
        self.auto_fallback = auto_fallback
        if len(observer.heroes) != 4:
            raise ValueError("기사·전사·정령사·도적을 각각 한 명씩 선택해 주세요.")
        self.stats["recruited"] = 0

    def _entry(self, screen):
        value = super()._entry(screen)
        if value is not None:
            return value
        # Resume only from a verified card screen; never replace an occupied slot.
        if any(self.observer.class_button(screen, hero) for hero in self.observer.heroes):
            return ("cards",)
        return None

    def _class_button(self, screen):
        return self.observer.class_button(screen, self.active_hero)

    def _current_completed(self, screen):
        return self.observer.hero_completed(screen, self.active_hero)

    def _filter_button(self, screen):
        if self.observer.header(screen, self.active_hero) and not self.observer.find(screen, "filter_panel"):
            return self.observer.find(screen, "filter")
        return None

    def _element_state(self, screen):
        if not self.observer.find(screen, "filter_panel"):
            return None
        element = self.active_hero["element"]
        for other in ("dark", "fire", "ice", "forest", "light"):
            if other != element and self.observer.find(screen, other + "_2"):
                raise RuntimeError("다른 속성이 이미 선택되어 있습니다. 필터를 초기화해 주세요.")
        selected = self.observer.find(screen, element + "_2")
        plain = self.observer.find(screen, element + "_1")
        if selected and not plain:
            return ("selected", *selected)
        if plain and not selected:
            return ("unselected", *plain)
        return None

    def _target_portrait(self, screen):
        if self.observer.header(screen, self.active_hero) and not self.observer.find(screen, "filter_panel"):
            return self.observer.find(screen, self.active_hero["portrait"])
        return None

    def _recruit(self, screen):
        if self._selected_portrait(screen):
            return self.observer.find(screen, "recruit_active")
        return None

    def _return_to_cards(self):
        """Safely dismiss hero detail / list back to the class cards screen."""
        back_point = self.observer.config.get("back_button_point", [42, 35])
        for _ in range(6):
            screen = self._capture()
            if self._class_button(screen) is not None:
                return True
            self._tap((*back_point, 0, 0))
            if self.stop_event.wait(self.observer.config.get("poll_seconds", 0.3)):
                raise _Stopped()
        return self._class_button(self._capture()) is not None

    def _wait_recruit_action(self):
        """Wait for active recruit button or detect cost overflow."""
        self.stats["phase"] = f"{self.hero_name} 선택 및 영입 버튼 확인"
        logger.info("자동 탐사: %s", self.stats["phase"])
        timeout = self.observer.config.get("timeout_seconds", 30)
        poll = self.observer.config.get("poll_seconds", 0.3)
        deadline = time.monotonic() + timeout
        disabled_count = 0
        active_count = 0
        previous_button = None
        max_disabled_checks = 3

        while time.monotonic() < deadline:
            screen = self._capture()
            self._check_stop()

            recruit_btn = self._recruit(screen)
            if recruit_btn:
                active_count = active_count + 1 if recruit_btn == previous_button else 1
                previous_button = recruit_btn
                disabled_count = 0
                if active_count >= self.observer.config.get('stable_frames', 2):
                    logger.info("자동 탐사: %s 카드 금색 선택 테두리 및 영입 버튼 확인 완료", self.hero_name)
                    return ("active", recruit_btn)
            elif self._selected_portrait(screen):
                active_count, previous_button = 0, None
                disabled_count += 1
                if disabled_count >= max_disabled_checks:
                    logger.warning("영웅 '%s' 선택 확인되었으나 영입 버튼 비활성화 (파티 코스트 초과 감지)", self.hero_name)
                    return ("cost_exceeded", None)
            else:
                disabled_count = 0
                active_count, previous_button = 0, None

            if self.stop_event.wait(poll):
                raise _Stopped()

        raise RuntimeError(f"{self.hero_name} 선택 및 영입 버튼 확인: 대기 시간 초과.")

    def _handle_cost_exceeded(self):
        """Handle party cost overflow: fallback to alternative hero or raise error."""
        fallback = self.observer.get_fallback_hero(self.active_hero) if hasattr(self.observer, "get_fallback_hero") else None
        old_name = self.hero_name
        old_id = self.active_hero["id"]

        if self.auto_fallback and fallback and fallback["id"] != old_id:
            logger.warning(
                "파티 코스트 초과: '%s' 영입 불가 -> 대체 영웅 '%s'(으)로 자동 전환합니다.",
                old_name, fallback["name"]
            )
            self.stats["phase"] = f"{old_name} 코스트 초과 -> {fallback['name']} 대체 영입"
            self._return_to_cards()
            self.active_hero = fallback
            self.hero_name = fallback["name"]
            if hasattr(self.observer, "replace_hero"):
                self.observer.replace_hero(old_id, fallback)
            self._recruit_one()
            return

        self._return_to_cards()
        raise PartyCostExceededError(old_name, self.active_hero.get("class"), fallback)

    def _scroll_hero_list(self, reverse=False):
        """Reveal later columns; reverse sweeps back toward the first column."""
        self._check_stop()
        config = self.observer.config.get("hero_list_scroll", {})
        start = config.get("start", [1170, 335])
        end = config.get("end", [650, 335])
        if reverse:
            start, end = end, start
        self._record("before_scroll")
        start, end = self._input_point(*start), self._input_point(*end)
        if not self.adb.swipe(*start, *end, duration=config.get("duration_ms", 350), delay=0):
            raise RuntimeError("영웅 목록 스크롤 입력 실패 — 중지합니다.")
        logger.info("자동 탐사: %s 목록 %s 탐색", self.hero_name, "왼쪽" if reverse else "오른쪽")
        if self.stop_event.wait(config.get("settle_seconds", 0.5)):
            raise _Stopped()

    def _wait_hero_portrait(self):
        """Search stable list pages before treating a hero as unavailable."""
        self.stats["phase"] = f"{self.hero_name} 찾기 (가로 목록 탐색)"
        logger.info("자동 탐사: %s", self.stats["phase"])
        config = self.observer.config
        deadline = time.monotonic() + config.get("timeout_seconds", 30)
        poll = config.get("poll_seconds", 0.3)
        stable_frames = config.get("stable_frames", 2)
        limit = config.get("hero_list_scroll", {}).get("max_swipes_per_direction", 8)
        # Starting partway through a list requires a longer return sweep.
        directions = [False] * limit + [True] * (2 * limit)
        previous, count, missing_count, swipes = None, 0, 0, 0
        while time.monotonic() < deadline:
            screen = self._capture()
            self._check_stop()
            portrait = self._target_portrait(screen)
            if portrait:
                count = count + 1 if portrait == previous else 1
                previous, missing_count = portrait, 0
                if count >= stable_frames:
                    return portrait
            else:
                previous, count = None, 0
                if self.observer.header(screen, self.active_hero) and not self.observer.find(screen, "filter_panel"):
                    missing_count += 1
                    if missing_count >= max(3, stable_frames):
                        if swipes >= len(directions):
                            return None
                        self._scroll_hero_list(reverse=directions[swipes])
                        swipes += 1
                        deadline = time.monotonic() + config.get("timeout_seconds", 30)
                        missing_count = 0
                else:
                    missing_count = 0
            if self.stop_event.wait(poll):
                raise _Stopped()
        # Loading/unknown screens do not establish that the hero is missing.
        raise RecognitionTimeout(f"{self.hero_name} 목록 탐색: 대기 시간 초과.")

    def _handle_hero_not_found(self):
        """Handle missing hero: fallback to alternative hero or raise error with clear guidance."""
        fallback = self.observer.get_fallback_hero(self.active_hero) if hasattr(self.observer, "get_fallback_hero") else None
        old_name = self.hero_name
        old_id = self.active_hero["id"]

        notice = f"'{old_name}' 영웅을 목록에서 찾을 수 없습니다. (영웅 미소지 또는 파티 코스트 초과로 미노출)"

        if self.auto_fallback and fallback and fallback["id"] != old_id:
            logger.warning(
                "%s -> 대체 영웅 '%s'(으)로 자동 전환합니다.",
                notice, fallback["name"]
            )
            self.stats["phase"] = f"{old_name} 미노출 -> {fallback['name']} 대체 영입"
            self._return_to_cards()
            self.active_hero = fallback
            self.hero_name = fallback["name"]
            if hasattr(self.observer, "replace_hero"):
                self.observer.replace_hero(old_id, fallback)
            self._recruit_one()
            return

        error_msg = f"{notice} — 영웅 보유 여부 또는 스킬트리 코스트 확장을 확인해 주세요."
        raise PartyCostExceededError(old_name, self.active_hero.get("class"), fallback, message=error_msg)

    def _recruit_one(self):
        self._selection_target = None
        self._tap(self._wait(f"{self.hero_name}: 직업 영입권 확인", self._class_button))
        self._configure_element_filter()
        self._point("filter_dismiss_point")

        portrait = self._wait_hero_portrait()
        if portrait is None:
            self._handle_hero_not_found()
            return

        self._select_hero(portrait)

        action = self._wait_recruit_action()
        if action[0] == "cost_exceeded":
            self._handle_cost_exceeded()
            return

        self._tap(action[1])
        self._confirm_recruitment()

    def _recruit_all(self):
        for hero in list(self.observer.heroes):
            current_hero = next((h for h in self.observer.heroes if h["class"] == hero["class"]), hero)
            self.active_hero = current_hero
            self.hero_name = current_hero["name"]
            def card_state(screen):
                if self._current_completed(screen):
                    return ("done",)
                button = self._class_button(screen)
                return ("available", *button) if button else None
            state = self._wait(f"{self.hero_name}: 영입 상태 확인", card_state)
            if state[0] != "done":
                self._recruit_one()
            self.stats["recruited"] += 1
        self._wait("네 영웅 영입 완료 확인", lambda s: ("done",) if self.observer.completed(s) else None)
