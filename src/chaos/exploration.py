"""Connect recruitment to verified exploration nodes with shared cancellation."""

import logging
import time
import hashlib
import json
import random
import subprocess
import tempfile
from pathlib import Path

import numpy as np
import cv2

from .bot import KnightRecruitmentBot, PartyRecruitmentBot, _Stopped, RecognitionTimeout
from .node_observer import DETAIL_STATES, NodeObserver
from .errors import RecognitionPending
from .pause import ExplorationPause, ResumeExploration
from .event_flow import run_event_flow, EVENT_STATES, TERMINALS
from src.log_retention import trim_records

logger = logging.getLogger(__name__)

EVENT_FOLLOWUPS = {'event_hero_menu', 'hero_departure', 'event_intro', 'map', 'battle_setup', 'battle', 'story', 'story_confirm',
    'rank_menu', 'rank_result', 'rank_reward', 'event', 'unknown_event', 'event_result',
    'unknown_event_result', 'loot', 'event_loot_popup', 'event_loot_consume',
    'recruit_reward', 'unclaimed_reward', 'battle_unclaimed_reward', 'event_warning', 'levelup', 'victory', 'battle_rank_complete'} | TERMINALS
REWARD_POPUPS = {'rank_result': 'rank_close', 'event_loot_popup': 'event_loot_close', 'levelup': 'level_close'}
POPUP_FOLLOWUPS = EVENT_FOLLOWUPS | {'rest', 'supply', 'shop'}
STORY_FOLLOWUPS = {'map', 'battle_setup', 'battle', 'story', 'levelup', 'victory',
    'battle_rank_complete', 'rank_reward', 'recruit_reward', 'loot', 'rank_result',
    'event_loot_popup', 'event', 'unknown_event', 'event_result', 'unknown_event_result'} | TERMINALS

HERO_NAMES = {
    'wukong': '오공',
    'jenua': '제뉴아',
    'shadow_rose': '그림자 로제',
    'destina': '데스티나',
    'savior_adin': '구원자 아딘',
    'rhianna_luciella': '리안나 루시엘라',
    'lisette': '리제트',
}
try:
    _rec_layout = Path(__file__).resolve().parent / 'recruitment_layout.json'
    if _rec_layout.is_file():
        _rec_data = json.loads(_rec_layout.read_text(encoding='utf-8'))
        for _hid, _hinfo in _rec_data.get('heroes', {}).items():
            if 'name' in _hinfo:
                HERO_NAMES.setdefault(_hid, _hinfo['name'])
except Exception:
    pass


class NodeProgressionBot(KnightRecruitmentBot):
    def __init__(self, adb, root, runtime_dir, observer=None, max_nodes=None,
                 event_mode='random', save_unknown_events=False, diagnostic_capture=False,
                 rank_priority=None, buy_future_investment=False):
        super().__init__(adb, root, runtime_dir, observer or NodeObserver(root))
        if event_mode not in ('ocr','random'): raise ValueError('지원하지 않는 이벤트 처리 방식')
        # Legacy callers using ocr now follow the sole supported choice policy.
        self.event_mode = 'random'
        self.buy_future_investment = bool(buy_future_investment)
        self.save_unknown_events = save_unknown_events
        self.diagnostic_capture = diagnostic_capture
        self.rank_priority = list(rank_priority) if rank_priority else ['wukong', 'jenua']
        self.last_screen = None
        if diagnostic_capture:
            self.runtime_dir.mkdir(parents=True, exist_ok=True)
            self.screen_path = self.runtime_dir / 'current.png'
        self.event_context = False
        self._event_intro_pending = False
        self.report_root = Path(runtime_dir) / 'unknown_events'
        self.report_dir = None
        self.report_sequence = 0
        self.auto_verified = False
        self.auto_tapped = False
        self.max_nodes = max_nodes
        self.current_node_kind = None
        self._verified_noncombat_node = None
        self.pending_event_id = None
        self.rejected_event_choices = set()
        self._last_event_choice_bounds = None
        self.stats.update(nodes=0, auto_verified=False)

    def _capture(self):
        self._check_stop()
        attempts = self.observer.config.get('recognition_attempts', 3)
        for attempt in range(1, attempts+1):
            try:
                screen = self.adb.capture_frame()
            except (OSError, subprocess.TimeoutExpired, cv2.error) as exc:
                logger.warning('화면 캡처 실패 (%d/%d): %s', attempt, attempts, exc)
                screen = None
            if screen is not None and screen.shape[:2] == (720,1280):
                break
            self.stats['phase'] = f'화면 캡처 재확인 {attempt}/{attempts}'
            if attempt < attempts and self.stop_event.wait(self.observer.config.get('recognition_retry_seconds', 1)):
                raise _Stopped()
        self._check_stop()
        self.observer.validate_screen(screen)
        self._check_clipped_edge(screen)
        self.last_screen = screen
        self._remember_evidence(screen)
        if self.diagnostic_capture:
            cv2.imencode('.png',screen)[1].tofile(str(self.screen_path))
        return screen

    def _wait(self, phase, predicate):
        attempts = self.observer.config.get('recognition_attempts', 3)
        for attempt in range(1, attempts+1):
            try:
                result = super()._wait(f'{phase} ({attempt}/{attempts})', predicate)
                # Clear only an accepted, stable map outcome, never a map
                # observation which the current entry predicate rejects.
                if isinstance(result, tuple) and result and isinstance(result[0], str):
                    if (result[0] == 'map' or (result[0] in ('closed', 'followup')
                                             and len(result) == 2 and result[1] == 'map')):
                        self._verified_noncombat_node = None
                return result
            except RecognitionTimeout:
                if attempt == attempts:
                    self._save_failure_diagnostic('recognition_timeout', phase)
                    raise
                logger.warning('%s: 화면 인식 재시도 %d/%d (입력 없음)', phase, attempt+1, attempts)
                if self.stop_event.wait(self.observer.config.get('recognition_retry_seconds', 1)):
                    raise _Stopped()

    def _record(self, label):
        if label == 'before_input' and self.last_screen is not None:
            self._remember_evidence(self.last_screen, label=label)
        if label == 'failed':
            self._save_failure_diagnostic('failure', self.stats.get('phase'))
        if self.diagnostic_capture: super()._record(label)
        if label == 'failed' and self.last_screen is not None:
            if self.event_context and self.report_dir is None:
                self._start_report(self.last_screen, {'mode': self.event_mode,
                    'stage': 'unrecognized_event', 'reason': self.stats.get('reason','')})
            self._report('failed', self.last_screen, {'phase': self.stats.get('phase'),
                'reason': self.stats.get('reason'), 'registered_event': self.pending_event_id})

    def _save_failure_diagnostic(self, label, phase=None):
        trace = getattr(self, 'debug_recorder', None)
        if trace:
            trace.failure(self, label)
        # Capture only bounded failure evidence, even when continuous capture is off.
        if not isinstance(self.last_screen, np.ndarray):
            return
        try:
            self.runtime_dir.mkdir(parents=True, exist_ok=True)
            path = self.runtime_dir / label
            success, encoded = cv2.imencode('.png', self.last_screen)
            if not success:
                raise OSError('진단 화면 인코딩 실패')
            encoded.tofile(str(path.with_suffix('.png')))
            markers = ('skip', 'story_replay', 'story_history', 'story_confirm', 'story_cancel',
                       'levelup', 'level_close', 'victory', 'continue', 'defeat', 'defeat_ornament', 'supply_loot',
                       'expedition_summary', 'summary_nodes_icon', 'summary_fragments_icon',
                       'summary_loot_icon', 'summary_close',
                       'event_rank_reward_icon', 'event_rank_reward_button', 'event_reward_continue',
                       'rank_result_arrow', 'rank_result_before_icon', 'rank_result_after_icon',
                       'rank_close',
                       'event_hero_rank_mark', 'event_hero_action_dim', 'rank_button',
                       'supply_done', 'loot_button', 'loot_button_dim', 'loot_selected_edge', 'event_loot_close',
                       'loot_reward', 'reward_hero', 'battle_rank_reward', 'battle_reward_button',
                       'battle_loot_icon', 'battle_rank_icon',
                       'battle_warning_cancel', 'battle_unresolved_reward',
                       'event_loot_consume_selected_slot', 'consume_confirm_active', 'consume_confirm_dim',
                       'enter_node', 'action_frame', 'detail_battle', 'rest_detail',
                       'supply_detail', 'elite_detail', 'boss_detail', 'event_detail', 'shop_detail',
                       'rest_static_left', 'rest_static_roof', 'detail_rest', 'rest_done',
                       'rest_option_disabled', 'rest_option_2', 'rest_option_3', 'rest_option_4', 'rest_option_4_active',
                       'leave', 'rank_title', 'rank_button', 'supply_chest_closed',
                       'supply_chest_open', 'supply_menu_first', 'supply_option_disabled',
                       'supply_menu_first_variant', 'supply_loot_variant',
                       'supply_first_disabled', 'recruit_card_frame', 'recruit_reward_title',
                       'recruit_continue', 'recruit_skip_confirm_frame', 'recruit_skip_cancel_frame',
                       'ticket_class_knight', 'ticket_class_warrior', 'ticket_class_thief',
                       'ticket_class_soul_weaver', 'ticket_class_ranger', 'ticket_class_mage', 'ticket_class_all')
            metadata = {'phase': phase, 'reason': self.stats.get('reason'), 'markers': {},
                        'story_skip_confirmation_pending': getattr(self, '_story_skip_confirmation_pending', False)}
            try:
                metadata['state'] = self.observer.classify(self.last_screen)
                metadata['context_state'] = self._classify(self.last_screen)
                metadata['verified_node'] = getattr(self, '_verified_noncombat_node', None)
                metadata['noncombat_scene'] = self.observer.noncombat_controls(
                    self.last_screen, metadata['verified_node'])
                metadata['warning_controls'] = self.observer.event_warning_controls(self.last_screen)
                metadata['consume_slots'] = self.observer.loot_consume_slots(self.last_screen)
            except Exception as exc:
                metadata['classification_error'] = str(exc)
            for name in markers:
                try:
                    metadata['markers'][name] = self.observer.find(self.last_screen, name)
                except Exception as exc:
                    metadata.setdefault('marker_errors', {})[name] = str(exc)
            path.with_suffix('.json').write_text(json.dumps(metadata, ensure_ascii=False,
                indent=2), encoding='utf-8')
            self.diagnostic_files.add(path.with_suffix('.json').name)
            logger.warning('탐사 진단 기록: %s (.png, .json)', path)
        except Exception:
            logger.exception('탐사 진단 기록 저장 실패 — 기존 오류를 유지합니다.')

    def _report(self, label, screen, metadata=None):
        if not self.save_unknown_events or self.report_dir is None or self.report_sequence >= 12: return
        self.report_dir.mkdir(parents=True,exist_ok=True)
        self.report_sequence += 1
        path = self.report_dir / f'{self.report_sequence:02d}_{label}'
        cv2.imencode('.png',screen)[1].tofile(str(path.with_suffix('.png')))
        path.with_suffix('.json').write_text(json.dumps(metadata or {},ensure_ascii=False,indent=2),encoding='utf-8')

    def _start_report(self, screen, metadata):
        if self.save_unknown_events and self.report_dir is None:
            self.report_dir = self.report_root / (time.strftime('%Y%m%d_%H%M%S')+'_'+str(time.time_ns()%1000000))
            self.report_sequence = 0
            self._report('choices',screen,metadata)
            trim_records(self.report_root, 'unknown_events')

    @staticmethod
    def _event_signature(screen):
        hsv = cv2.cvtColor(screen[455:688,75:1205],cv2.COLOR_BGR2HSV)
        text = ((hsv[:,:,1]<110)&(hsv[:,:,2]>170)).astype(np.uint8)
        return hashlib.sha256(cv2.resize(text,(282,58),interpolation=cv2.INTER_AREA).tobytes()).hexdigest()

    def _tap_with_verify(self, bounds, phase, predicate, max_retries=3, wait_seconds=1.2, expected_state=None):
        before = self._capture()
        state = self._classify(before)
        if state is None or (expected_state is not None and state != expected_state):
            raise RecognitionTimeout(f'{phase}: 입력 전 화면 미확인')
        self._tap(bounds)
        def confirmed(after):
            if self._classify(after) is None:
                return None
            ok, result = predicate(after, before)
            return (result,) if ok else None
        return self._wait(phase, confirmed)[0]

    def _classify(self, screen):
        state = self._classify_observed(screen)
        if isinstance(screen, np.ndarray):
            self._remember_evidence(screen, state=state)
        trace = getattr(self, 'debug_recorder', None)
        if trace:
            trace.event('state', phase=self.stats.get('phase'), state=state,
                        node=self.current_node_kind, event_id=self.pending_event_id)
        return state

    def _classify_observed(self, screen):
        if screen is None: return None
        if self.event_context and isinstance(screen, np.ndarray):
            cards = self.observer.event_hero_candidates(screen)
            if isinstance(cards, list) and cards:
                return 'event_hero_menu'
        state = self.observer.classify(screen)
        expected_node = getattr(self, '_verified_noncombat_node', None)
        if (expected_node in ('rest', 'supply', 'shop', 'event')
                and state in ('rest', 'supply', 'shop', 'event', 'unknown_event')
                and ('event' if state == 'unknown_event' else state) != expected_node):
            return None
        if state is None:
            scene = self._noncombat_scene(screen)
            if scene:
                state = scene['state']
        if (getattr(self, '_story_skip_confirmation_pending', False)
                and state in ('story_confirm', 'event_warning')
                and self.observer.find(screen, 'story_confirm')
                and self.observer.find(screen, 'story_cancel')):
            return 'story_confirm'
        if (getattr(self, '_shop_exit_confirmation_pending', False)
                and self.observer.find(screen, 'story_confirm')
                and self.observer.find(screen, 'story_cancel')):
            return 'shop_exit_confirm'
        if getattr(self, '_shop_exit_confirmation_pending', False):
            buttons = self.observer.recruit_skip_buttons(screen)
            if isinstance(buttons, dict):
                return 'shop_exit_confirm'
        if getattr(self, '_supply_exit_confirmation_pending', False):
            buttons = self.observer.recruit_skip_buttons(screen)
            if isinstance(buttons, dict):
                return 'unclaimed_reward'
        if state == 'event':
            known = self.observer.known_event(screen)
            if known:
                self.pending_event_id = known
        if state is not None:
            if state in EVENT_FOLLOWUPS:
                self._event_intro_pending = False
            return state
        if self.event_context:
            if self.observer.event_cards(screen):
                self._event_intro_pending = False
                return 'event' if self.pending_event_id or self.observer.known_event_candidates(screen) else 'unknown_event'
            if self.observer.find(screen,'event_advance'):
                self._event_intro_pending = False
                return 'unknown_event_result'
            if self._event_intro_pending and self.observer.event_intro_panel(screen):
                return 'event_intro'
        return None

    def _noncombat_scene(self, screen):
        kind = getattr(self, '_verified_noncombat_node', None)
        if kind not in ('rest', 'supply', 'shop', 'event'):
            return None
        scene = self.observer.noncombat_controls(screen, kind)
        if not isinstance(scene, dict):
            return None
        trace = getattr(self, 'debug_recorder', None)
        signature = repr(scene)
        if trace and signature != getattr(self, '_last_noncombat_coordinates', None):
            trace.event('noncombat_coordinates', node=kind, symbols=scene['symbols'],
                        menus=scene.get('menus'), controls=scene['controls'])
            self._last_noncombat_coordinates = signature
        return scene

    def _find_control(self, screen, marker):
        if (marker in ('story_confirm', 'story_cancel')
                and (getattr(self, '_shop_exit_confirmation_pending', False)
                     or getattr(self, '_supply_exit_confirmation_pending', False))):
            existing = self.observer.find(screen, marker)
            if existing:
                return existing
            buttons = self.observer.recruit_skip_buttons(screen)
            if isinstance(buttons, dict):
                return buttons['confirm' if marker == 'story_confirm' else 'cancel']
        if marker in ('detail_rest', 'rest_done', 'supply_loot', 'supply_done', 'leave', 'shop_exit'):
            scene = self._noncombat_scene(screen)
            if scene and marker in scene['controls']:
                return scene['controls'][marker]
        return self.observer.find(screen, marker)

    def _state(self, phase, allowed, retry_tap=None, max_retries=3):
        # retry_tap is retained for call compatibility, but recognition retries
        # must never replay a previous screen's coordinates.
        state = self._wait(phase, lambda s: (kind,) if (kind := self._classify(s)) in allowed else None)[0]
        if state == 'map':
            self._verified_noncombat_node = None
        return state

    def _guarded_tap(self, phase, state, marker, *, exiting=False, followups=None, defer_markers=()):
        def ready(screen):
            kind = self._classify(screen)
            if followups and kind in followups:
                return ('followup', kind)
            if kind != state:
                return None
            if any(self.observer.find(screen, name) for name in defer_markers):
                return ('followup', kind)
            blocked = self.observer.forbidden(screen)
            trace = getattr(self, 'debug_recorder', None)
            if blocked and trace:
                trace.event('forbidden_items', phase=phase, node=self.current_node_kind,
                            items=blocked, exiting=exiting)
            if blocked and not exiting:
                raise RuntimeError('금지 항목이 발견되어 입력을 중지했습니다.')
            return self._find_control(screen, marker)
        for attempt in range(self.observer.config.get('recognition_attempts', 3)):
            bounds = self._wait(phase, ready)
            if ready(self._capture()) == bounds:
                if bounds[0] == 'followup':
                    if bounds[1] == state:
                        logger.info('%s: 남은 보상 확인 — 계속 탐사 입력 보류, 보상 재검사', phase)
                    else:
                        logger.info('%s: 닫기 전 화면 전환 확인 (%s → %s), 새 화면 처리', phase, state, bounds[1])
                    return bounds[1]
                self._tap(bounds)
                return
            self._check_stop()
            logger.warning('%s: 클릭 직전 화면 변경, 입력 없이 재확인', phase)
        if followups:
            # The final pre-input frame may already be the destination. Let it
            # stabilize even when the source-check retry budget is exhausted.
            return self._state(phase + ' 입력 취소 후 후속 화면 확인', followups)
        raise RecognitionTimeout('클릭 직전 화면 변경이 반복되어 중지했습니다.')

    def _dismiss_popup(self, phase, state, marker, allowed, max_retries=2, wait_seconds=3, after_input=None):
        """Retry only a freshly recognized close control, never a prior click."""
        allowed = allowed - {state}
        next_state = self._guarded_tap(phase, state, marker, exiting=True, followups=allowed)
        if next_state in allowed:
            return next_state
        if after_input:
            after_input()
        sent_at = time.monotonic()
        retries = 0
        changed_before_retry = 0

        def outcome(screen):
            kind = self._classify(screen)
            if kind in allowed:
                return ('closed', kind)
            if kind == state and retries < max_retries and time.monotonic() - sent_at >= wait_seconds:
                bounds = self._find_control(screen, marker)
                if bounds:
                    return ('retry', bounds)
            return None

        while True:
            try:
                action, value = self._wait(phase + ' 후속 화면 확인', outcome)
            except RecognitionTimeout as exc:
                screen = self._capture()
                observed = self._classify(screen)
                if observed in allowed:
                    logger.info('%s: 시간 초과 직후 기대 화면 확인 (%s), 안정화 확인 진행', phase, observed)
                    return self._state(phase + ' 시간 초과 후 화면 확인', allowed)
                logger.warning('%s: 후속 화면 확인 실패, 현재 화면=%s, 기대 화면=%s',
                               phase, observed or '미인식', ', '.join(sorted(allowed)))
                if observed == state and self._find_control(screen, marker):
                    raise RecognitionTimeout(f'{phase}: 닫기 입력 후에도 결과창이 남아 있습니다.') from exc
                raise
            if action == 'closed':
                return value
            # A transition can start after stable retry frames. Recheck both
            # the source screen and its control immediately before any input.
            screen = self._capture()
            if self._classify(screen) != state or self._find_control(screen, marker) != value:
                changed_before_retry += 1
                if changed_before_retry >= max_retries + 1:
                    # Allow a newly observed destination to stabilize even if
                    # the final retry candidate became stale.
                    return self._state(phase + ' 재입력 취소 후 화면 확인', allowed)
                continue
            retries += 1
            logger.warning('%s: 결과창과 닫기 버튼 재확인, 닫기 재입력 %d/%d', phase, retries, max_retries)
            self._tap(value)
            if after_input:
                after_input()
            sent_at = time.monotonic()

    def _story(self, state):
        try:
            if state == 'story_confirm' and not getattr(self, '_story_skip_confirmation_pending', False):
                raise RecognitionTimeout('스토리 스킵 입력 이력이 없어 확인 입력을 보류합니다.')
            allowed = set(STORY_FOLLOWUPS)
            verified_node = getattr(self, '_verified_noncombat_node', None)
            if verified_node in ('rest', 'supply', 'shop'):
                allowed.add(verified_node)
            if self.event_context:
                allowed |= EVENT_FOLLOWUPS - {'story_confirm', 'event_warning', 'unclaimed_reward', 'battle_unclaimed_reward'}
            if state == 'story':
                self._story_skip_confirmation_pending = False
                def skipped():
                    self._story_skip_confirmation_pending = True
                    if isinstance(getattr(self, 'last_screen', None), np.ndarray):
                        self._remember_evidence(self.last_screen, label='skip_sent')
                state = self._dismiss_popup('스토리 건너뛰기', 'story', 'skip',
                    allowed | {'story_confirm'}, after_input=skipped,
                    wait_seconds=self.observer.config.get('story_retry_seconds', 3))
                if state != 'story_confirm':
                    return state
            return self._dismiss_popup('스토리 건너뛰기 확인', 'story_confirm', 'story_confirm', allowed,
                wait_seconds=self.observer.config.get('story_retry_seconds', 3))
        finally:
            self._story_skip_confirmation_pending = False

    def _settle_reward_popups(self, state, allowed):
        for _ in range(3):
            if state not in REWARD_POPUPS:
                return state
            state = self._dismiss_popup('획득 결과 닫기', state, REWARD_POPUPS[state], allowed | set(REWARD_POPUPS))
        if state in REWARD_POPUPS:
            raise RecognitionTimeout('획득 결과창 반복 — 추가 입력 없이 중지')
        return state

    def _battle(self):
        self.stats['phase'] = '전투 진행 확인'
        start = last_progress = time.monotonic()
        reference = None
        progress_hits = 0
        cfg = self.observer.config
        while time.monotonic()-start < cfg['battle_timeout_seconds']:
            screen = self._capture()
            state = self._classify(screen)
            if state == 'defeat':
                self.stats['outcome'] = 'defeat'
                return
            if state == 'expedition_summary':
                # Final boss can skip the ordinary victory/reward page entirely.
                if self.observer.summary_boss_count(screen) == 3:
                    self.stats['outcome'] = 'victory'
                return
            if self.event_context and state in ('event', 'unknown_event'):
                # An event battle can return directly to another choice page.
                # Let the event flow re-observe and validate the next choice.
                logger.info('이벤트 전투 후 선택 화면 복귀: %s', state)
                return
            if state in ('event_hero_menu', 'victory', 'battle_rank_complete', 'levelup', 'event_loot_popup', 'rank_result', 'rank_reward',
                         'rank_menu', 'recruit_reward', 'loot', 'event_result', 'unknown_event_result', 'map'):
                self.auto_verified = True
                self.stats['auto_verified'] = True
                return
            if state in ('story', 'story_confirm'):
                next_state = self._story(state)
                if next_state != 'battle':
                    # Reward/terminal/setup screens belong to the dispatcher,
                    # including destinations reached while preparing a skip.
                    return next_state
                last_progress = time.monotonic()
                reference = None
                continue
            now = time.monotonic()
            if state == 'battle':
                signature = self.observer.progress_signature(screen)
                if reference is None:
                    reference = signature
                    last_progress = now
                elif float(np.abs(reference-signature).mean()) > cfg['progress_difference']:
                    reference = signature
                    last_progress = now
                    progress_hits += 1
                    if progress_hits >= 2:
                        self.auto_verified = True
                        self.stats['auto_verified'] = True
                if not self.auto_verified and not self.auto_tapped and now-last_progress >= cfg['initial_stall_seconds']:
                    # Portrait controls are a second protection against toggling active auto off.
                    if not self.observer.find(screen, 'auto_controls'):
                        self._guarded_tap('첫 전투 정체: 자동 전투 한 번 켜기', 'battle', 'auto')
                        self.auto_tapped = True
                        self._record('auto_enabled_once')
                        last_progress = time.monotonic()
                    else:
                        self.stats['phase'] = '자동 전투 진행 신호 대기'
                if now-last_progress >= cfg['battle_stall_seconds']:
                    raise RuntimeError('전투 진행 신호 없음 — 자동 전투를 다시 누르지 않고 중지합니다.')
            # Loading/cutscenes do not trigger the initial auto toggle.
            else:
                reference = None
                last_progress = now
            if self.stop_event.wait(2):
                raise _Stopped()
        raise RuntimeError('전투 제한 시간 초과')

    def _rank_target(self, screen):
        if self.observer.classify(screen) != 'rank_menu': return None
        if self.observer.forbidden(screen):
            raise RuntimeError('랭크업 화면에서 금지 항목 발견')
        for i, target in enumerate(self.rank_priority):
            rank = self.observer.rank(screen, target)
            if rank is None:
                sub_rank = None
                for next_target in self.rank_priority[i+1:]:
                    try:
                        r = self.observer.rank(screen, next_target)
                        if r is not None and r < 5:
                            sub_rank = r
                            break
                    except Exception:
                        pass
                if sub_rank is not None:
                    target_name = HERO_NAMES.get(target, target)
                    logger.info('%s 랭크 판독 불가 — %s 5랭크(MAX)로 판단하여 다음 우선순위 영웅으로 전환합니다.', target_name, target_name)
                    rank = 5
                else:
                    raise RecognitionPending(f'{HERO_NAMES.get(target, target)} 랭크를 확실하게 읽지 못했습니다.')
            if rank < 5:
                bounds = self.observer.find(screen, target)
                return (target, rank, *bounds) if bounds else None

        last_hero = self.rank_priority[-1] if self.rank_priority else '영웅'
        raise RuntimeError(f'{HERO_NAMES.get(last_hero, last_hero)} 랭크업 가능 여부를 확인하지 못했습니다.')

    def _rankup(self):
        target = self._wait('우선순위 랭크 확인', self._rank_target)
        if self._rank_target(self._capture()) != target:
            raise RuntimeError('랭크업 대상이 변경됐습니다.')
        hero, old_rank, *bounds = target
        self._tap(bounds)
        # Verify the target party class and its gold selection border.
        def selected(screen):
            if self.observer.classify(screen) != 'rank_menu': return None
            if self.observer.forbidden(screen): raise RuntimeError('금지 항목 발견')
            return self.observer.find(screen, 'rank_button') if self.observer.rank_hero_selected(screen, hero) else None
        button = self._wait('선택 영웅과 랭크업 버튼 확인', selected)
        if selected(self._capture()) != button: raise RuntimeError('랭크업 선택 상태 변경')
        self._tap(button)
        state = self._state('랭크업 결과 대기', {'rank_result', 'battle_rank_complete'})
        if state == 'battle_rank_complete':
            return state
        # Completion uses shared rank marks and arrow, independent of hero art
        # and the card's rank-number position. _state requires stable frames.
        return self._dismiss_popup('랭크업 결과 닫기', 'rank_result', 'rank_close', EVENT_FOLLOWUPS | {'rest'})

    def _rest(self):
        screen = self._capture()
        if not self._find_control(screen, 'rest_done'):
            self._guarded_tap('휴식: 랭크업 선택', 'rest', 'detail_rest')
            self._state('랭크업 영웅 목록 대기', {'rank_menu'})
            state = self._rankup()
            self._settle_reward_popups(state, {'rest', 'map'})
            state = self._state('휴식 랭크업 결과 닫힘 및 복귀 확인', {'rest', 'map'})
            self._record('rankup_completed')
            if state == 'map':
                self.stats['nodes'] += 1
                return
            def rankup_disabled(s):
                if self._classify(s) != 'rest':
                    return None
                if self._find_control(s, 'rest_done'):
                    return self._find_control(s, 'leave')
                return None
            leave_btn = self._wait('휴식 랭크업 비활성화(완료표시) 및 떠나기 확인', rankup_disabled)
        else:
            leave_btn = self._wait('휴식 떠나기 확인', lambda s: self._find_control(s, 'leave') if self._classify(s) == 'rest' else None)
        self._guarded_tap('휴식 떠나기', 'rest', 'leave', exiting=True)
        self._state('휴식 후 지도 복귀', {'map'})
        self.stats['nodes'] += 1

    def _loot(self):
        def choice(screen):
            if self.observer.classify(screen) != 'loot': return None
            allowed = self.observer.loot_choices(screen)
            if not allowed: raise RuntimeError('모든 전리품이 금지 항목입니다. 선택 없이 중지합니다.')
            return allowed[0]
        target = self._wait('금지 전리품 제외 후 선택', choice)
        screen = self._capture()
        if choice(screen) != target: raise RuntimeError('전리품 후보가 변경됐습니다.')
        if self.observer.selected_loot(screen) != target:
            self._tap(target)
        def confirmed(screen):
            if self.observer.classify(screen) != 'loot': return None
            allowed = self.observer.loot_choices(screen)
            if target not in allowed: raise RuntimeError('선택 전리품이 금지 항목으로 확인됐습니다.')
            if self.observer.selected_loot(screen) != target: return None
            return self.observer.find(screen, 'loot_button')
        button = self._wait('허용 전리품 선택 상태 확인', confirmed)
        if confirmed(self._capture()) != button: raise RuntimeError('전리품 확정 직전 화면 변경')
        self._tap(button)
        def after_claim(frame):
            state = self._classify(frame)
            if state == 'loot' and self.observer.selected_loot(frame) is not None:
                return None  # A still-selected card has not acknowledged the claim.
            return (state,) if state in ({'supply','victory'} | EVENT_FOLLOWUPS) else None
        return self._wait('전리품 수령 후 다음 화면 확인', after_claim)[0]

    def _supply(self):
        screen = self._capture()
        if screen is not None and (self._classify(screen) in ('unclaimed_reward', 'story_confirm') or self._find_control(screen, 'story_confirm')):
            logger.info('보급 노드: 진입 시 미획득 알림 팝업 감지 — 취소 버튼으로 닫고 전리품 획득 시도')
            cancel_btn = self._find_control(screen, 'story_cancel')
            if not cancel_btn:
                buttons = self.observer.recruit_skip_buttons(screen)
                cancel_btn = buttons.get('cancel') if isinstance(buttons, dict) else None
            if not cancel_btn:
                raise RecognitionTimeout('보급 경고 취소 버튼 미확인 — 고정 좌표 입력 없이 중지')
            self._tap(cancel_btn)
            if self.stop_event.wait(0.5):
                raise _Stopped()
            screen = self._capture()

        loot_btn = self._find_control(screen, 'supply_loot') if screen is not None else None
        done_marker = self._find_control(screen, 'supply_done') if screen is not None else None

        if not done_marker or loot_btn:
            def find_loot_btn(s):
                if self._find_control(s, 'supply_done'):
                    return ('already_done',)
                btn = self._find_control(s, 'supply_loot')
                return ('btn', *btn) if btn else None

            res = self._wait('보급: 전리품 획득 버튼 확인', find_loot_btn)
            if res[0] == 'btn':
                target_loot_btn = res[1:]
                verified = self._capture()
                if (self._classify(verified) != 'supply'
                        or self._find_control(verified, 'supply_loot') != target_loot_btn
                        or self._find_control(verified, 'supply_done')):
                    raise RecognitionTimeout('보급 전리품 클릭 직전 화면 변경 — 입력 없이 중지')
                self._tap(target_loot_btn)
                loot_entered = False
                for attempt in range(1, 4):
                    fresh = self._capture()
                    fresh_state = self._classify(fresh)
                    if fresh_state == 'loot':
                        loot_entered = True
                        break
                    # A delayed transition or an unrecognized loot page must
                    # not replay supply coordinates on another screen.
                    if fresh_state != 'supply' or self._find_control(fresh, 'supply_done'):
                        break
                    if attempt < 3:
                        if self.stop_event.wait(3):
                            raise _Stopped()
                        fresh = self._capture()
                        fresh_state = self._classify(fresh)
                        if fresh_state == 'loot':
                            loot_entered = True
                            break
                        if fresh_state != 'supply' or self._find_control(fresh, 'supply_done'):
                            break
                        retry_btn = self._find_control(fresh, 'supply_loot')
                        verified = self._capture()
                        if (not retry_btn or self._classify(verified) != 'supply'
                                or self._find_control(verified, 'supply_done')
                                or self._find_control(verified, 'supply_loot') != retry_btn):
                            break
                        logger.warning('보급 전리품 획득: 현재 버튼 재확인 후 재입력 %d/2', attempt)
                        self._tap(retry_btn)
                if loot_entered or self._classify(self._capture()) == 'loot':
                    state = 'loot'
                else:
                    state = self._state('보급 전리품 목록 진입 대기', {'loot', 'supply', 'map'} | set(REWARD_POPUPS))
                state = self._settle_reward_popups(state, {'loot', 'supply', 'map'})
                if state == 'map':
                    self.stats['nodes'] += 1
                    return state
                if state == 'loot':
                    state = self._settle_reward_popups(self._loot(), {'supply', 'map'})
                    if state == 'map':
                        self.stats['nodes'] += 1
                        return state
                    if state != 'supply':
                        return state

        leave_btn = self._wait('보급 완료 체크 및 떠나기 확인', lambda s: self._find_control(s, 'leave')
                               if self._classify(s) == 'supply' and self._find_control(s, 'supply_done') else None)
        verified = self._capture()
        if (self._classify(verified) != 'supply' or not self._find_control(verified, 'supply_done')
                or self._find_control(verified, 'leave') != leave_btn):
            raise RecognitionTimeout('보급 떠나기 직전 화면 변경 — 입력 없이 중지')
        self._supply_exit_confirmation_pending = True
        try:
            self._tap(leave_btn)

            def after_leave(s):
                state = self._classify(s)
                if state in ('map', 'unclaimed_reward', 'story_confirm'):
                    return (state,)
                if self._find_control(s, 'unclaimed_dialog') or self._find_control(s, 'story_confirm'):
                    return ('unclaimed_reward',)
                return None

            state = self._wait('보급 떠나기 후 결과(지도 또는 미획득 팝업) 확인', after_leave)[0]
            if state == 'unclaimed_reward':
                logger.info('보급 노드: 미획득 전리품 팝업 감지 — 확인 버튼 클릭하여 퇴장 진행')
                confirm_btn = self._wait('미획득 전리품 팝업 확인 버튼', lambda s: self._find_control(s, 'story_confirm'))
                def popup_closed(after, before):
                    return (self._classify(after) == 'map' or not self._find_control(after, 'story_confirm')), None
                self._tap_with_verify(confirm_btn, '미획득 전리품 팝업 확인', popup_closed, max_retries=3)
                self._state('팝업 확인 후 지도 복귀', {'map'})
        finally:
            self._supply_exit_confirmation_pending = False

        self.stats['nodes'] += 1

    def _shop(self):
        if self._classify(self._capture()) == 'shop_purchase_confirm':
            # A resumed confirmation has no verified originating selection.
            self._dismiss_popup('기존 상점 구매 확인 취소', 'shop_purchase_confirm', 'shop_purchase_cancel', {'shop'})
        if self.buy_future_investment:
            self._purchase_future_investment()
        self._guarded_tap('상점 나가기', 'shop', 'shop_exit', exiting=True)
        # Interpret generic buttons only after our verified shop exit input.
        self._shop_exit_confirmation_pending = True
        try:
            state = self._state('상점 퇴장 확인', {'map','shop_exit_confirm'})
            if state == 'shop_exit_confirm':
                logger.info('상점 나가기 직후 확인·취소 버튼 확인 — 확인을 눌러 퇴장')
                self._shop_confirm()
            else:
                self.stats['nodes'] += 1
        finally:
            self._shop_exit_confirmation_pending = False

    def _purchase_future_investment(self):
        offer = self._wait('미래 투자 상품·가격·재화 확인', self.observer.shop_investment_offer)
        if offer[0] == 'skip':
            logger.info('미래 투자 구매 생략: 미진열·구매 완료·금지·재화 부족')
            return
        before_screen = self._capture()
        if self.observer.shop_investment_offer(before_screen) != offer:
            raise RecognitionTimeout('미래 투자 선택 직전 상품 또는 재화 변경')
        currency_before = self.observer.shop_currency_mask(before_screen)
        if currency_before is None:
            raise RecognitionTimeout('구매 전 파편 숫자 표시 미확인 — 구매 입력 없이 중지')
        _, price, balance, x, y, *button = offer
        self._tap(button)
        def opened(screen):
            state = self._classify(screen)
            if state == 'shop' and self.observer.find(screen, 'shop_insufficient_notice'):
                return ('insufficient',)
            return ('confirm',) if state == 'shop_purchase_confirm' else None
        if self._wait('상품 구매 확인 창 또는 재화 부족 안내', opened)[0] == 'insufficient':
            logger.info('미래 투자 구매 생략: 게임의 재화 부족 안내 확인')
            return
        def confirm(screen):
            if self._classify(screen) != 'shop_purchase_confirm': return None
            if not self.observer.find(screen, 'shop_investment_confirm_item'): return ('cancel', '미래 투자 아이콘 미확인')
            for _, (bx,by,bw,bh) in self.observer.forbidden(screen):
                if 300 <= by+bh/2 <= 415 and 480 <= bx+bw/2 <= 800: return ('cancel', '금지 상품 감지')
            cfg = self.observer.config['shop_purchase']
            if self.observer.shop_price_unaffordable(screen, cfg['confirm_price_region']): return ('cancel', '구매 금액 재화 부족')
            actual_price = self.observer.shop_number(screen, cfg['confirm_price_region'])
            if actual_price != price: return ('cancel', f'구매 금액 변경: {price} → {actual_price}')
            button = self.observer.find(screen, 'shop_purchase_button')
            return ('confirm', *button) if button else None
        action = self._wait('미래 투자 아이콘·구매 금액 재확인', confirm)
        if confirm(self._capture()) != action:
            raise RecognitionTimeout('구매 확정 직전 화면 변경')
        if action[0] == 'cancel':
            logger.info('미래 투자 구매 취소: %s', action[1])
            self._dismiss_popup('상품 불일치 구매 취소', 'shop_purchase_confirm', 'shop_purchase_cancel', {'shop'})
            return
        last_change_pixels = None
        last_state = None
        changed_digits = None
        logger.info('미래 투자 구매 확정: 보유 파편 %d, 가격 %d — 구매 후 숫자 표시 변화로 확인', balance, price)
        self._tap(action[1:])
        def completed(screen):
            nonlocal last_change_pixels, last_state, changed_digits
            state = self._classify(screen)
            last_state = state
            if state in REWARD_POPUPS:
                return ('popup', state)
            if state != 'shop':
                changed_digits = None
                return None
            if self.observer.find(screen, 'shop_insufficient_notice'): return ('insufficient',)
            digits = self.observer.shop_currency_mask(screen)
            if digits is None:
                last_change_pixels = None
                changed_digits = None
                return None
            last_change_pixels = int(np.count_nonzero(currency_before != digits))
            if not self.observer.shop_currency_changed(currency_before, digits):
                changed_digits = None
                return None
            if changed_digits is None or not self.observer.shop_currency_stable(changed_digits, digits):
                changed_digits = digits.copy()
            return ('done', changed_digits.tobytes())
        try:
            for _ in range(4):
                outcome = self._wait('미래 투자 상점 복귀·숫자 표시 변화 확인', completed)
                if outcome[0] != 'popup':
                    break
                self._settle_reward_popups(outcome[1], {'shop'})
            else:
                raise RecognitionTimeout('구매 후 결과창 반복')
        except RecognitionTimeout as exc:
            reason = (f'미래 투자 구매 성공 여부 미확인: 숫자 표시 변화 '
                      f'{last_change_pixels if last_change_pixels is not None else "미확인"}픽셀, '
                      f'화면 {last_state or "미인식"} — 구매 재입력 없이 중지')
            logger.warning(reason)
            raise RecognitionTimeout(reason) from exc
        if outcome[0] == 'insufficient':
            logger.info('미래 투자 구매 실패: 재화 부족 안내 — 재클릭 없이 퇴장')
            return
        self.stats['shop_purchases'] = self.stats.get('shop_purchases', 0)+1
        logger.info('미래 투자 구매 완료: 상점 복귀 및 파편 숫자 표시 변화 안정 확인 (변화 %d픽셀)', last_change_pixels)

    def _shop_confirm(self):
        self._dismiss_popup('상점 구매 없이 퇴장 확인', 'shop_exit_confirm', 'story_confirm', {'map'})
        self.stats['nodes'] += 1

    def _defeat(self):
        self.stats['outcome'] = 'defeat'
        self._record('battle_defeat')
        self._guarded_tap('패배 결과 정산으로 이동', 'defeat', 'defeat', exiting=True)
        self._state('탐사 정산 화면 대기', {'expedition_summary'})

    def _finish_results(self):
        cleared = False
        if self.stats.get('outcome') != 'defeat':
            def count(frame):
                value = self.observer.summary_boss_count(frame)
                return (value,) if value is not None else None
            bosses = self._wait('정산 보스 처치 횟수 확인', count)[0]
            self.stats['summary_boss_count'] = bosses
            cleared = bosses == 3
            logger.info('탐사 정산 판정: 보스 처치 %d/3, 완주=%s', bosses, cleared)
            self.stats['outcome'] = 'victory' if cleared else 'incomplete'
            if not cleared:
                logger.info('탐사 미완주 정산: 보스 처치 %d/3 — 완주 횟수에 포함하지 않습니다.', bosses)
        self._record('expedition_summary')
        self._guarded_tap('탐사 정산 닫기', 'expedition_summary', 'summary_close', exiting=True)
        self._state('탐사 초기 화면 복귀', {'exploration_entry'}, retry_tap=lambda s: self.observer.find(s, 'summary_close'))
        if self.stats.get('outcome') == 'defeat':
            self.stats.update(status='round_failed', reason='패배 결과 처리 및 초기 화면 복귀 완료')
        elif cleared:
            self.stats.update(status='round_cleared', reason='탐사 완료 및 초기 화면 복귀 완료')
        else:
            self.stats.update(status='round_failed', reason=f'미완주 정산 처리 및 초기 화면 복귀 완료 (보스 {bosses}/3)')

    def _event(self):
        return self._unknown_event()

    def _event_transition(self, previous_signature=None, *, choice_warning=False):
        def changed(screen):
            if choice_warning and self.observer.event_choice_warning_controls(screen):
                return ('event_warning',)
            state = self._classify(screen)
            if state in ('unknown_event', 'event') and previous_signature is not None:
                if self._event_signature(screen) == previous_signature:
                    return None
            return (state,) if state in EVENT_FOLLOWUPS else None
        state = self._wait('이벤트 선택 결과 확인', changed)[0]
        self._accept_event_page(state)
        self._report('result', self._capture(), {'state': state})
        return state

    def _dispatch_event_screen(self, state):
        """A handler performs one verified task, then the flow observes again."""
        if state == 'hero_departure':
            return self._event_hero_departure()
        if state == 'event_hero_menu':
            return self._event_hero_menu()
        if state == 'event_intro':
            return self._event_intro()
        if state in ('event', 'unknown_event'):
            return self._event()
        if state in ('event_result', 'unknown_event_result'):
            return self._event_result()
        if state in ('story', 'story_confirm'):
            self._story(state)
            return self._state('스크립트 이후 화면 확인', EVENT_FOLLOWUPS)
        if state == 'loot':
            return self._loot()
        if state == 'event_loot_consume':
            return self._handle_loot_consume()
        if state == 'recruit_reward':
            return self._skip_recruit_reward()
        if state == 'rank_reward':
            return self._event_rank_reward()
        if state == 'rank_menu':
            self._rankup()
            after = self._state('랭크업 이후 화면 확인', EVENT_FOLLOWUPS)
            return self._leave_used_rank_reward(after)
        if state in ('rank_result', 'event_loot_popup', 'levelup'):
            marker = {'rank_result':'rank_close', 'event_loot_popup':'event_loot_close', 'levelup':'level_close'}[state]
            return self._close_event_popup(state, marker)
        if state in ('event_warning', 'unclaimed_reward'):
            return self._handle_event_confirm(self._last_event_choice_bounds)
        if state == 'battle_setup':
            self._guarded_tap('이벤트 전투 시작', state, 'battle_start')
            return self._state('이벤트 전투 시작 후 화면', EVENT_FOLLOWUPS - {'battle_setup'})
        if state == 'battle':
            return self._battle()
        if state == 'victory':
            return self._victory()
        if state == 'battle_unclaimed_reward':
            self._guarded_tap('미수령 전투 보상 경고 취소', state, 'battle_warning_cancel', exiting=True)
            return self._state('남은 전투 보상 재확인', {'victory', 'battle_rank_complete'})
        if state == 'battle_rank_complete':
            screen = self._capture()
            if self.observer.find(screen, 'battle_unresolved_reward'):
                raise RecognitionTimeout('종류를 확인하지 못한 전투 보상이 있어 계속 탐사를 중지했습니다.')
            if self.observer.find(screen, 'loot_reward'):
                self._guarded_tap('랭크업 후 남은 전리품 보상 열기', state, 'loot_reward')
                return self._state('추가 전투 보상 확인', EVENT_FOLLOWUPS - {state})
            skip_hero = bool(self.observer.find(screen, 'reward_hero'))
            if self._guarded_tap('전투 랭크업 완료 후 계속 탐사', state, 'continue', exiting=True,
                                 defer_markers=('loot_reward', 'battle_unresolved_reward')) == state:
                return state
            allowed = EVENT_FOLLOWUPS - {state}
            if skip_hero:
                return self._wait_skipped_hero(allowed)
            return self._state('전투 랭크업 완료 후속 화면', allowed)
        raise RecognitionTimeout('지원하지 않는 이벤트 화면: ' + state)

    def _leave_used_rank_reward(self, state):
        if state == 'rank_reward':
            self._guarded_tap('랭크업 완료 보상에서 계속 탐사', state, 'event_reward_continue', exiting=True)
            return self._state('랭크업 완료 후속 화면', EVENT_FOLLOWUPS - {'rank_reward'})
        return state

    def _close_event_popup(self, state, marker):
        after = self._dismiss_popup('이벤트 보상 결과 닫기', state, marker, POPUP_FOLLOWUPS)
        if state == 'rank_result':
            after = self._leave_used_rank_reward(after)
        return after

    def _accept_event_page(self, state):
        # Warnings can return to the same choices; other confirmed pages start
        # a new step even when their card coordinates are unchanged.
        if state not in ('event_warning', 'unclaimed_reward'):
            self.pending_event_id = None
            self.rejected_event_choices.clear()
            self._last_event_choice_bounds = None

    def _handle_loot_consume(self):
        def layout(screen):
            if self._classify(screen) != 'event_loot_consume': return None
            slots = self.observer.loot_consume_slots(screen)
            return tuple(slots) if slots else None
        initial = self._wait('소모 슬롯 개수와 위치 확인', layout)
        screen = self._capture()
        if layout(screen) != initial:
            raise RecognitionTimeout('소모 슬롯 배치 변경')
        def same_slots(frame):
            current = layout(frame)
            return current if current and len(current) == len(initial) and all(
                abs(a[0]-b[0]) <= 4 and abs(a[1]-b[1]) <= 4
                for a, b in zip(initial, current)) else None
        filled = [slot for slot in initial if slot[4]]
        icons = [screen[y+20:y+64, x+20:x+64].copy() for x, y, _, _, _ in filled]
        targets = []
        for point in self.observer.loot_consume_targets(screen):
            x, y = point
            icon = screen[y-22:y+22, x-22:x+22].copy()
            # On resume, never toggle an item already present in a filled slot.
            if not any(self.observer.loot_consume_icon_in_slot(screen, icon, slot) for slot in filled):
                targets.append((point, icon))
        needed = len(initial)-len(filled)
        logger.info('전리품 소모 슬롯 확인: 총 %d개, 이미 선택 %d개, 추가 선택 %d개', len(initial), len(filled), needed)
        if len(targets) < needed:
            raise RecognitionTimeout('필요한 수의 서로 다른 소모 전리품을 확인하지 못했습니다.')
        for (x, y), icon in targets[:needed]:
            screen = self._capture()
            if (not same_slots(screen) or not self.observer.loot_consume_selection_matches(screen, icons)
                    or not self.observer.matches(screen, icon, [x-22, y-22, 44, 44], .90, .15)):
                raise RecognitionTimeout('소모 전리품 선택 전 슬롯 또는 후보 변경')
            self._tap((x, y, 0, 0))
            icons.append(icon)
            def selected(frame):
                current = same_slots(frame)
                if current and self.observer.loot_consume_selection_matches(frame, icons):
                    return current
                return None
            selection = self._wait('소모 슬롯에 선택한 아이콘 추가 확인', selected)
            if selected(self._capture()) != selection:
                raise RecognitionTimeout('소모 전리품 선택 직후 슬롯 변경')
        def selected(frame):
            if same_slots(frame) and self.observer.loot_consume_selection_matches(frame, icons, require_full=True):
                return self.observer.loot_consume_confirm(frame)
            return None
        confirm = self._wait('모든 소모 슬롯 아이콘 및 활성 확정 버튼 확인', selected)
        if selected(self._capture()) != confirm:
            raise RecognitionTimeout('전리품 소모 확정 직전 선택 상태 변경')
        self._tap(confirm)
        # The random outcome is never assumed from the selected event text.
        return self._state('전리품 소모 후 실제 보상 종류 확인', EVENT_FOLLOWUPS - {'event_loot_consume'})

    def _handle_event_confirm(self, failed_target=None, available_cards=None, *, choice_warning=False):
        # A generic Confirm label does not identify the consequence of a warning.
        def cancel_ready(screen):
            if choice_warning:
                controls = self.observer.event_choice_warning_controls(screen)
                return controls['cancel'] if isinstance(controls, dict) else None
            if self._classify(screen) not in ('event_warning', 'unclaimed_reward'):
                return None
            controls = self.observer.event_warning_controls(screen)
            if isinstance(controls, dict):
                return controls['cancel']
            return self.observer.find(screen, 'story_cancel')
        cancel = self._wait('이벤트 경고 취소 버튼 확인', cancel_ready)
        if cancel_ready(self._capture()) != cancel:
            raise RecognitionTimeout('이벤트 경고 화면 변경')
        if failed_target is not None:
            self.rejected_event_choices.add(tuple(failed_target))
        self._tap(cancel)
        # Re-enter the common policy; never choose randomly inside a popup handler.
        allowed = EVENT_FOLLOWUPS - {'event_warning','unclaimed_reward'}
        if choice_warning:
            def cancelled(frame):
                if self.observer.event_choice_warning_controls(frame):
                    return None
                state = self._classify(frame)
                return (state,) if state in allowed else None
            state = self._wait('이벤트 경고 취소 후 화면 확인', cancelled)[0]
        else:
            state = self._state('이벤트 경고 취소 후 화면 확인', allowed)
        if state not in ('event', 'unknown_event'):
            self._accept_event_page(state)
        return state

    def _unknown_event(self):
        def ready(screen):
            st = self._classify(screen)
            if st in ('event_result', 'unknown_event_result') or (st is None and not self.observer.event_cards(screen) and self.observer.find(screen, 'event_advance')):
                return ('result', None)
            if st in EVENT_FOLLOWUPS - {'event', 'unknown_event'}:
                return ('followup', st)
            if st not in ('event', 'unknown_event'): return None
            cards = self.observer.event_cards(screen)
            return (tuple(cards),self._event_signature(screen)) if cards else None

        for attempt in range(3):
            if attempt:
                logger.warning('이벤트 선택지 변경 감지 — 입력 없이 1초 대기 후 새 후보 확인 (%d/3)', attempt + 1)
                if self.stop_event.wait(1):
                    raise _Stopped()
            # _wait requires consecutive stable observations. A retry starts
            # afresh; it must never reuse the previous cards or selected target.
            ready_val = self._wait('이벤트 선택지 확인', ready)
            if ready_val[0] == 'followup':
                self._accept_event_page(ready_val[1])
                return ready_val[1]
            if ready_val[0] == 'result':
                logger.info('자동 탐사 [미등록 이벤트]: 대기 중 결과/대화 화면 감지 — 결과 닫기 진행')
                return self._event_result()
            cards, signature = ready_val

            screen = self._capture()
            if ready(screen) != (cards, signature):
                continue
            self._start_report(screen, {'mode': self.event_mode, 'cards': cards})
            available = [c for c in self.observer.available_event_cards(screen, cards)
                         if tuple(c) not in self.rejected_event_choices]
            if not available:
                raise RuntimeError('금지/비활성 선택지 제외 후 후보 없음')
            target = random.choice(available)
            fresh = self._capture()
            if (ready(fresh) != (cards, signature)
                    or target not in self.observer.available_event_cards(fresh, cards)):
                continue
            break
        else:
            raise RecognitionTimeout('이벤트 선택지가 계속 변경됩니다 — 추가 입력 없이 중지')
        self._report('selected',fresh,{'mode':self.event_mode,'target':target})
        logger.info('이벤트 선택 확정: 방식=%s, 후보=%d개, 위치=%s', self.event_mode, len(available), target)
        self._last_event_choice_bounds = target
        self._tap(target)
        state = self._event_transition(signature, choice_warning=True)
        choice_warning = True
        while state in ('event_loot_consume', 'event_warning', 'unclaimed_reward'):
            if state == 'event_loot_consume':
                choice_warning = False
                state = self._handle_loot_consume()
            elif state in ('event_warning', 'unclaimed_reward'):
                state = self._handle_event_confirm(target, available, choice_warning=choice_warning)
                choice_warning = False
        if state == 'map':
            self.stats['nodes'] += 1
        return state

    def _event_hero_departure(self):
        return self._event_hero_menu()

    def _event_hero_menu(self):
        def candidates(screen):
            cards = self.observer.event_hero_candidates(screen)
            return tuple(cards) if cards else None
        cards = self._wait('이벤트 영웅 목록의 직업·랭크 마크 확인', candidates)
        remaining = list(cards)
        while remaining:
            screen = self._capture()
            if candidates(screen) != cards:
                raise RecognitionTimeout('이벤트 영웅 목록 변경 — 입력 없이 중지')
            target = random.choice(remaining)
            remaining.remove(target)
            _, y, _, _ = target
            portrait = screen[y+6:y+71, 510:630].copy()
            logger.info('이벤트 영웅 무작위 선택: 남은 후보=%d명, 카드=%s', len(remaining)+1, target)
            self._tap(target)
            def selected(frame):
                return self.observer.event_hero_selected(frame, target, portrait)
            selection = self._wait('이벤트 영웅 선택 테두리 및 실행 상태 확인', selected)
            if selected(self._capture()) != selection:
                raise RecognitionTimeout('이벤트 영웅 선택 상태 변경 — 실행 없이 중지')
            if selection[0] == 'disabled':
                logger.info('이벤트 영웅 실행 비활성 — 해당 후보 제외 후 다른 영웅 확인')
                continue
            self._tap(selection[1])
            break
        else:
            raise RecognitionTimeout('실행 가능한 이벤트 영웅 없음 — 추가 입력 없이 중지')
        allowed = EVENT_FOLLOWUPS - {'hero_departure', 'event_hero_menu', 'rank_menu'}

        def outcome(frame):
            # Only this verified hero action authorizes its textless confirmation.
            buttons = self.observer.event_choice_warning_controls(frame)
            if buttons:
                return ('confirm', buttons['confirm'])
            state = self._classify(frame)
            if state in ('event_warning', 'story_confirm', 'unclaimed_reward'):
                return None
            return ('followup', state) if state in allowed else None

        action, value = self._wait('이벤트 영웅 실행 이후 실제 결과 확인', outcome)
        if action == 'confirm':
            if outcome(self._capture()) != (action, value):
                raise RecognitionTimeout('이벤트 영웅 확인창 변경 — 승인 없이 중지')
            self._tap(value)
            def confirmed(frame):
                if self.observer.event_choice_warning_controls(frame):
                    return None
                state = self._classify(frame)
                return (state,) if state in allowed - {'event_warning', 'story_confirm', 'unclaimed_reward'} else None
            value = self._wait('이벤트 영웅 승인 후 다음 화면', confirmed)[0]
        self.stats['event_hero_actions'] = self.stats.get('event_hero_actions', 0) + 1
        self._accept_event_page(value)
        logger.info('이벤트 영웅 실행 완료 — 다음 화면: %s', value)
        return value

    def _event_intro(self):
        screen = self._capture()
        if self._classify(screen) != 'event_intro':
            raise RecognitionTimeout('이벤트 설명 입력 전 화면 변경')
        text = self.observer.event_intro_text_mask(screen)
        logger.info('이벤트 진입 설명창 확인 — 본문을 한 번 눌러 다음 화면 확인')
        self._tap((640, 490, 0, 0))
        def changed(frame):
            state = self._classify(frame)
            if state == 'event_intro':
                current = self.observer.event_intro_text_mask(frame)
                if np.count_nonzero(current != text) < 200:
                    return None
            return (state,) if state in EVENT_FOLLOWUPS else None
        return self._wait('이벤트 설명 다음 화면 확인', changed)[0]

    def _event_result(self):
        def ready(screen):
            state = self._classify(screen)
            if state not in ('event_result','unknown_event_result'):
                if state in EVENT_FOLLOWUPS:
                    return ('followup', state)
                return None
            if self.observer.event_cards(screen):
                return None
            advance = self.observer.find(screen, 'event_advance')
            if not advance:
                return None
            return ('ready',)
        def completed(state):
            self.pending_event_id = None
            if state == 'map': self.stats['nodes'] += 1
            return state
        for _ in range(self.observer.config.get('recognition_attempts', 3)):
            target = self._wait('확인된 이벤트 결과 닫기', ready)
            if target[0] == 'followup':
                return completed(target[1])
            screen = self._capture()
            if ready(screen) == ('ready',):
                # Use the arrow on this fresh frame, not its previous position.
                advance = self.observer.find(screen, 'event_advance')
                if advance:
                    break
            self._check_stop()
            logger.info('이벤트 결과 클릭 전 화면 변화 — 입력 없이 재판별')
        else:
            raise RecognitionTimeout('이벤트 결과 화면 변경 반복 — 입력 없이 중지')
        if self._classify(screen) == 'unknown_event_result':
            self._start_report(screen, {'mode':self.event_mode, 'stage':'result'})
        self._report('dialogue', screen)
        identity = self.observer.event_result_marker(screen)
        self._tap(advance)
        def changed(frame):
            state = self._classify(frame)
            if state in ('event_result','unknown_event_result'):
                if ready(frame) != ('ready',):
                    return None
                current_identity = self.observer.event_result_marker(frame)
                if not (identity and current_identity and identity != current_identity
                        or self.observer.event_result_page_changed(screen, frame)):
                    return None
            return (state,) if state in EVENT_FOLLOWUPS else None
        # One page per dispatch: loot, heroes, new choices and text all go through
        # their own validation before any further input.
        state = self._wait('이벤트 결과 다음 화면', changed)[0]
        return completed(state)

    def _event_rank_reward(self):
        self.event_context = True
        self._guarded_tap('이벤트 랭크업 보상 사용', 'rank_reward', 'event_rank_reward_button')
        state = self._state('이벤트 랭크업 영웅 목록 또는 후속 화면', EVENT_FOLLOWUPS - {'rank_reward'})
        if state != 'rank_menu':
            return state
        self._rankup()
        state = self._state('이벤트 랭크업 보상 결과', EVENT_FOLLOWUPS)
        if state == 'rank_reward':
            # Only leave the reward card after _rankup verified the new rank.
            self._guarded_tap('이벤트 랭크업 후 계속 탐사', 'rank_reward', 'event_reward_continue', exiting=True)
            state = self._state('이벤트 랭크업 후속 화면', EVENT_FOLLOWUPS - {'rank_reward'})
        if state == 'map': self.stats['nodes'] += 1
        return state

    def _victory(self):
        self.stats['outcome'] = 'victory'
        # Battle reward cards have a different layout from event reward cards.
        # Collect loot first, then re-observe rank and other remaining rewards.
        screen = self._capture()
        if self.observer.find(screen, 'battle_unresolved_reward'):
            raise RecognitionTimeout('종류를 확인하지 못한 전투 보상이 있어 계속 탐사를 중지했습니다.')
        if (self.observer.find(screen, 'battle_rank_reward')
                and not self.observer.find(screen, 'loot_reward')):
            self._guarded_tap('전투 보상 영웅 랭크업 열기', 'victory', 'battle_rank_reward')
            state = self._state('전투 랭크업 보상 다음 화면', EVENT_FOLLOWUPS - {'victory'})
            if state == 'rank_menu':
                self._rankup()
                state = self._state('전투 랭크업 완료 후 보상 재확인', EVENT_FOLLOWUPS)
            return state
        if self.event_context:
            screen = self._capture()
            if self.observer.find(screen, 'loot_reward'):
                self._guarded_tap('이벤트 전투 전리품 보상 열기', 'victory', 'loot_reward')
                return self._state('전투 보상 종류 재확인', EVENT_FOLLOWUPS - {'victory'})
            skip_hero = bool(self.observer.find(screen, 'reward_hero'))
            if self._guarded_tap('이벤트 전투 후 계속 탐사', 'victory', 'continue', exiting=True,
                                 defer_markers=('loot_reward', 'battle_rank_reward', 'battle_unresolved_reward')) == 'victory':
                return 'victory'
            allowed = EVENT_FOLLOWUPS - {'victory'}
            if skip_hero:
                return self._wait_skipped_hero(allowed)
            return self._state('전투 이후 이벤트 화면 확인', allowed)
        if self.observer.find(self._capture(), 'loot_reward'):
            self._guarded_tap('전투 보상 전리품 선택', 'victory', 'loot_reward')
            self._state('전투 보상 전리품 목록', {'loot'})
            state = self._settle_reward_popups(self._loot(), EVENT_FOLLOWUPS)
            if state != 'victory':
                if state == 'map': self.stats['nodes'] += 1
                return state
            return 'victory'
        # A hero reward is not part of the configured party; do not recruit it.
        skip_hero = bool(self.observer.find(self._capture(), 'reward_hero'))
        if self._guarded_tap('계속 탐사하기', 'victory', 'continue', exiting=True,
                             defer_markers=('loot_reward', 'battle_rank_reward', 'battle_unresolved_reward')) == 'victory':
            return 'victory'
        allowed = (EVENT_FOLLOWUPS | {'expedition_summary','exploration_entry'}) - {'victory'}
        state = (self._wait_skipped_hero(allowed) if skip_hero
                 else self._state('승리 후 다음 화면 확인', allowed))
        if state in ('event_loot_popup', 'rank_result'):
            # A resumed event battle has no event_context yet. Let the outer
            # loop handle this reward and all subsequent rewards identically
            # to a run that observed the event entrance.
            return state
        if state == 'expedition_summary':
            self._finish_results()
        elif state == 'exploration_entry':
            self.stats.update(status='stopped', reason='초기 화면 복귀 — 최종 클리어 정산 미확인')
        elif state == 'map' or (not self.event_context and state in ('story','story_confirm')):
            self.stats['nodes'] += 1

    def _skip_recruit_reward(self):
        self._guarded_tap('영웅 영입 건너뛰기 버튼 확인', 'recruit_reward', 'recruit_continue', exiting=True)
        return self._wait_skipped_hero(EVENT_FOLLOWUPS - {'recruit_reward'})

    def _wait_skipped_hero(self, allowed):
        # Called only after a guarded continue input with a verified hero reward.
        # Only our own skip input authorizes this interpretation of generic
        # confirm/cancel buttons. Never let it leak into later event warnings.
        self._recruit_skip_confirmation_pending = True
        try:
            def ready(screen):
                if not self._recruit_skip_confirmation_pending:
                    return None
                confirm = self.observer.find(screen, 'story_confirm')
                cancel = self.observer.find(screen, 'story_cancel')
                if not (confirm and cancel):
                    buttons = self.observer.recruit_skip_buttons(screen)
                    if isinstance(buttons, dict):
                        confirm, cancel = buttons['confirm'], buttons['cancel']
                if confirm and cancel:
                    return ('confirm', *confirm, *cancel)
                state = self._classify(screen)
                if state in allowed - {'unclaimed_reward', 'event_warning'}:
                    return ('followup', state)
                return None

            for _ in range(self.observer.config.get('recognition_attempts', 3)):
                result = self._wait('추가 영웅 보상 건너뛰기 후 확인', ready)
                if ready(self._capture()) != result:
                    self._check_stop()
                    continue
                if result[0] == 'followup':
                    return result[1]
                logger.info('추가 영웅 보상 건너뛰기 직후 확인·취소 버튼 확인 — 확인을 눌러 계속 탐사')
                self._tap(result[1:5])
                self._recruit_skip_confirmation_pending = False
                return self._state('영웅 보상 건너뛰기 이후 화면',
                                   allowed - {'unclaimed_reward', 'event_warning'})
            raise RecognitionTimeout('영웅 영입 건너뛰기 확인창 변경 — 입력 없이 중지')
        finally:
            self._recruit_skip_confirmation_pending = False

    def _select_node(self):
        def choose(screen):
            if self.observer.classify(screen) != 'map': return None
            kind, bounds = self.observer.choose_node(screen)
            return (kind, *bounds)
        target = self._wait('진입 가능한 노드와 금지 이미지 확인', choose)
        kind = target[0]
        if kind not in self.observer.config['supported_nodes']:
            label = {'elite':'정예 전투','shop':'상점','supply':'보급','event':'랜덤 이벤트','boss':'보스'}.get(kind, kind)
            self.stats.update(status='stopped', phase='지원 범위 끝', reason=f'{label} 노드 내부 규칙 미구현 — 진입 전 중지')
            return False
        current = choose(self._capture())
        if not current:
            if self.stop_event.wait(0.2):
                raise _Stopped()
            current = choose(self._capture())
        if (not current or current[0] != target[0]
                or abs(current[1] - target[1]) > 10 or abs(current[2] - target[2]) > 10):
            raise RuntimeError('노드 후보 변경')
        self.current_node_kind = kind
        logger.info('자동 탐사 선택 노드: %s', kind)
        self.event_context = kind == 'event'
        self._tap(target[1:])
        detail_states = {node: {node+'_detail'} for node in self.observer.config['supported_nodes']}
        self._state('노드 상세 대기', detail_states[kind])
        return self._enter_confirmed_node(kind)

    def _enter_confirmed_node(self, kind):
        """Use the same checked entry path for selection and detail-pane resume."""
        if kind not in self.observer.config['supported_nodes']:
            raise RecognitionTimeout('지원하지 않는 상세 노드 — 진입 없이 중지')
        self.current_node_kind = kind
        self.event_context = kind == 'event'
        def entry(screen):
            if self._classify(screen) != kind+'_detail':
                return None
            return self.observer.find(screen, 'enter_node')
        enter_bounds = self._wait('노드 진입 버튼 확인', entry)
        if entry(self._capture()) != enter_bounds:
            raise RecognitionTimeout('노드 진입 직전 상세 종류 또는 버튼 위치 변경')
        self._verified_noncombat_node = kind if kind in ('rest', 'supply', 'shop', 'event') else None
        self._tap(enter_bounds)
        self._event_intro_pending = kind == 'event'
        target_state = {'battle':'battle_setup','elite':'battle_setup','boss':'battle_setup','rest':'rest','supply':'supply','shop':'shop','event':'event'}[kind]
        allowed = {target_state,'story','story_confirm'}
        if kind == 'event': allowed.update(EVENT_FOLLOWUPS - {'map'})
        if kind == 'supply': allowed.update({'unclaimed_reward'})
        self._state('노드 내부 진입 확인', allowed, retry_tap=lambda s: self.observer.find(s, 'enter_node'))
        return True

    def run(self):
        self.stats.update(status='running', reason='')
        try:
            while True:
                self._check_stop()
                if self.stats.get('status') in ('round_cleared', 'round_failed', 'stopped'):
                    break
                if self.max_nodes is not None and self.stats['nodes'] >= self.max_nodes:
                    self.stats.update(status='completed', reason='지정한 노드 검증 완료')
                    break
                state = self._wait('탐사 화면 확인', lambda s: (v,) if (v:=self._classify(s)) else None)[0]
                self.stats['phase'] = state
                if state in EVENT_STATES and (self.event_context or state in (
                        'event','unknown_event','event_result','unknown_event_result',
                        'event_loot_consume','event_warning','battle_unclaimed_reward','rank_reward','recruit_reward','battle_rank_complete','hero_departure')):
                    run_event_flow(self)
                    continue
                if state == 'defeat':
                    self._defeat()
                    continue
                if state == 'expedition_summary':
                    self._finish_results()
                    break
                if state == 'exploration_entry':
                    if self.stats.get('outcome') == 'defeat':
                        self.stats.update(status='round_failed', reason='패배 결과 처리 및 초기 화면 복귀 완료')
                    else:
                        self.stats.update(status='stopped', reason='초기 화면 복귀 — 최종 클리어 정산 미확인')
                    break
                if state == 'map':
                    self._verified_noncombat_node = None
                    self.event_context = False
                    self.report_dir = None
                    self.pending_event_id = None
                    self.rejected_event_choices.clear()
                    if not self._select_node(): break
                elif state in DETAIL_STATES.values():
                    self._enter_confirmed_node(state[:-len('_detail')])
                elif state == 'battle_setup':
                    self._guarded_tap('전투 시작', state, 'battle_start')
                    self._state('전투 화면 대기', {'battle','story','story_confirm'})
                elif state == 'battle': self._battle()
                elif state in ('story','story_confirm'): self._story(state)
                elif state == 'rest': self._rest()
                elif state == 'supply': self._supply()
                elif state == 'loot': self._loot()
                elif state in ('shop', 'shop_purchase_confirm'): self._shop()
                elif state == 'shop_exit_confirm': self._shop_confirm()
                elif state == 'rank_reward': self._event_rank_reward()
                elif state == 'rank_menu':
                    self._rankup()
                    self._state('이벤트 랭크업 후 결과', EVENT_FOLLOWUPS)
                elif state in ('event','unknown_event'):
                    self.event_context = True
                    self._event()
                elif state in ('event_result','unknown_event_result'):
                    self.event_context = True
                    self._event_result()
                elif state in ('event_loot_popup', 'rank_result'):
                    close_marker = 'rank_close' if state == 'rank_result' else 'event_loot_close'
                    next_state = self._dismiss_popup('전리품/결과 닫기', state, close_marker, POPUP_FOLLOWUPS)
                    if state == 'rank_result' and next_state == 'rank_reward':
                        # Resuming on an already completed rank result must not
                        # try to spend the same reward a second time.
                        self._guarded_tap('랭크업 완료 보상에서 계속 탐사', 'rank_reward', 'event_reward_continue', exiting=True)
                        next_state = self._state('랭크업 완료 후속 화면', EVENT_FOLLOWUPS - {'rank_reward'})
                    if next_state == 'map':
                        self.stats['nodes'] += 1
                elif state == 'event_loot_consume':
                    self._handle_loot_consume()
                elif state == 'levelup':
                    self._dismiss_popup('레벨업 팝업 닫기', state, 'level_close', POPUP_FOLLOWUPS)
                elif state == 'victory':
                    self._victory()
                elif state == 'recruit_reward':
                    self._skip_recruit_reward()
                elif state in ('unclaimed_reward', 'event_warning'):
                    if self.event_context:
                        self._handle_event_confirm()
                    elif state == 'unclaimed_reward':
                        confirm_btn = self._wait('미획득 보상 확인 버튼', lambda s: self.observer.find(s, 'story_confirm') if self._classify(s) in ('unclaimed_reward', 'story_confirm') or self.observer.find(s, 'story_confirm') else None)
                        def closed(after, before):
                            return (self.observer.find(after, 'story_confirm') is None), None
                        self._tap_with_verify(confirm_btn, '미획득 보상 확인', closed, max_retries=3)
                        allowed = {'map','story','story_confirm','expedition_summary','exploration_entry','event','unknown_event','event_result','unknown_event_result','event_loot_popup','recruit_reward','rank_result','levelup','event_loot_consume'}
                        self._state('보상 확인 후 복귀', allowed)
                    else:
                        raise RecognitionTimeout('미등록 확인창의 의미를 확인하지 못했습니다.')
                else:
                    raise RuntimeError(f'{state}: 중간 화면에서 재개할 수 없습니다. 지도에서 시작해 주세요.')
            self._record('end')
        except _Stopped:
            self.stats.update(status='stopped', reason='사용자 중지')
        except Exception as exc:
            self.stats.update(status='failed', reason=str(exc))
            self._record('failed')
            logger.exception('노드 진행 중지')
        return self.get_stats()


class ExplorationBot:
    """GUI facade: one stop event and live stats across both stages."""
    def __init__(self, adb, root, runtime_dir, hero_ids=None, rank_priority=None, max_nodes=None, repeat_on_failure=True,
                 target_clears=1, event_mode='random', save_unknown_events=False, diagnostic_capture=False, auto_fallback=True,
                 buy_future_investment=False, debug_mode=False):
        self._args = (adb, root, runtime_dir, hero_ids, rank_priority, max_nodes)
        self.node_options = dict(event_mode=event_mode, save_unknown_events=save_unknown_events,
                                 diagnostic_capture=diagnostic_capture, rank_priority=rank_priority,
                                 buy_future_investment=buy_future_investment)
        self.repeat_on_failure = repeat_on_failure
        self.target_clears = max(1, int(target_clears)) if target_clears is not None else 1
        self.auto_fallback = auto_fallback
        self.cleared_rounds = 0
        self.failed_rounds = 0
        self.attempt = 1
        self.recruitment = PartyRecruitmentBot(adb, root, runtime_dir, hero_ids=hero_ids, auto_fallback=self.auto_fallback)
        self.nodes = NodeProgressionBot(adb, root, runtime_dir, max_nodes=max_nodes, **self.node_options)
        self.nodes.stop_event = self.recruitment.stop_event
        self.active = self.recruitment
        self.pause_control = ExplorationPause()
        self.recruitment.pause_control = self.nodes.pause_control = self.pause_control
        self._resume_scan = False
        self.diagnostic_history = self.nodes.diagnostic_history
        self.debug_mode = debug_mode
        self.debug_recorder = None
        self._prepare_round()

    def _prepare_round(self):
        self.recruitment.diagnostic_history = self.nodes.diagnostic_history = self.diagnostic_history
        if not self.debug_mode:
            return
        from .debug import ExplorationDebugRecorder
        if self.debug_recorder:
            self.debug_recorder.close()
            self.debug_recorder = None
        try:
            parent = Path(self._args[2])
            parent.mkdir(parents=True, exist_ok=True)
            folder = Path(tempfile.mkdtemp(prefix='chaos_recruitment_', dir=parent))
            self.debug_recorder = ExplorationDebugRecorder(folder / 'debug')
            logger.info('탐사 디버그 기록: %s', self.debug_recorder.directory)
        except OSError:
            logger.warning('탐사 디버그 기록 초기화 실패', exc_info=True)

    def set_user_action(self, action):
        if action == 'pause':
            self.pause_control.pause()
        elif action == 'resume':
            self.pause_control.resume()
        else:
            self.active.set_user_action(action)
            if action == 'stop':
                self.pause_control.resume()

    @property
    def paused(self):
        return self.pause_control.acknowledged.is_set()

    @property
    def pause_requested(self):
        return self.pause_control.requested.is_set()

    def _restart_after_pause(self):
        """Keep round progress, discard handler-local coordinates and timers."""
        stop = self.nodes.stop_event
        old_nodes = self.nodes
        old_recruitment = self.recruitment
        adb, root, runtime_dir, hero_ids, rank_priority, max_nodes = self._args
        self.recruitment = PartyRecruitmentBot(adb, root, runtime_dir, hero_ids=hero_ids, auto_fallback=self.auto_fallback)
        self.nodes = NodeProgressionBot(adb, root, runtime_dir, max_nodes=max_nodes, **self.node_options)
        self.recruitment.stop_event = self.nodes.stop_event = stop
        self.recruitment.pause_control = self.nodes.pause_control = self.pause_control
        for key in ('clicks', 'nodes', 'auto_verified', 'outcome'):
            if key in old_nodes.stats:
                self.nodes.stats[key] = old_nodes.stats[key]
        self.recruitment.stats['clicks'] = old_recruitment.stats.get('clicks', 0)
        self.recruitment.diagnostic_history = self.nodes.diagnostic_history = self.diagnostic_history
        self.nodes.auto_verified = old_nodes.auto_verified
        self.nodes.auto_tapped = old_nodes.auto_tapped
        self.nodes.event_context = old_nodes.event_context
        self.nodes._event_intro_pending = old_nodes.event_context
        self.active = self.nodes
        self._resume_scan = True
        logger.info('탐사 재개: 이전 입력 대상을 버리고 현재 화면부터 재판별합니다.')

    def get_stats(self):
        stats = getattr(self.active, 'stats', {})
        if hasattr(self.active, 'get_stats'):
            res = self.active.get_stats()
            if isinstance(res, dict):
                stats = res
        base = dict(stats) if isinstance(stats, dict) else {}
        if self.paused:
            base.update(status='paused', phase='일시 정지 중 — 탐사 화면으로 돌아온 뒤 재개하세요.')
        elif self.pause_requested:
            base.update(status='pausing', phase='일시 정지 요청 중 — 멈춤 확인 후 다른 작업을 진행하세요.')
        return dict(base,
                    cleared_rounds=self.cleared_rounds,
                    failed_rounds=self.failed_rounds,
                    target_clears=self.target_clears,
                    attempt=self.attempt)

    def run(self):
        try:
            result = self._run()
            if self.debug_recorder:
                self.debug_recorder.event('finished', result=result)
            return result
        finally:
            if self.debug_recorder:
                self.debug_recorder.close()

    def _run(self):
        try:
            logger.info('자동 탐사 반복 설정: 목표 완주 %d회, 패배 재도전=%s', self.target_clears, self.repeat_on_failure)
            while True:
                try:
                    if self.debug_recorder and not self._resume_scan:
                        trim_records(self.debug_recorder.directory.parent.parent, 'exploration')
                    result = self._run_stages()
                except ResumeExploration:
                    self._restart_after_pause()
                    continue
                status = result.get('status') if isinstance(result, dict) else None
                logger.info('탐사 회차 결과: %d회차, 상태=%s, 사유=%s, 누적 완주=%d/%d',
                            self.attempt, status, result.get('reason', '') if isinstance(result, dict) else '',
                            self.cleared_rounds, self.target_clears)
                if status == 'round_failed':
                    self.failed_rounds += 1
                    if not self.repeat_on_failure:
                        if hasattr(self.active, 'stats') and isinstance(self.active.stats, dict):
                            self.active.stats.update(status='stopped', reason='미완주 또는 패배 결과 처리 후 중지')
                        base = dict(result) if isinstance(result, dict) else self.get_stats()
                        return dict(base,
                                    status='stopped',
                                    reason='미완주 또는 패배 결과 처리 후 중지',
                                    cleared_rounds=self.cleared_rounds,
                                    failed_rounds=self.failed_rounds,
                                    target_clears=self.target_clears,
                                    attempt=self.attempt)
                    stop = self.nodes.stop_event
                    if stop.is_set(): raise _Stopped()
                    self.attempt += 1
                    adb, root, runtime_dir, hero_ids, rank_priority, max_nodes = self._args
                    self.recruitment = PartyRecruitmentBot(adb, root, runtime_dir, hero_ids=hero_ids, auto_fallback=self.auto_fallback)
                    self.nodes = NodeProgressionBot(adb, root, runtime_dir, max_nodes=max_nodes, **self.node_options)
                    self.recruitment.stop_event = self.nodes.stop_event = stop
                    self.active = self.recruitment
                    self._prepare_round()
                    logger.info('탐사 미완주·패배 후 재도전 시작: %d회차 (완주 %d/%d회, 패배 %d회)',
                                self.attempt, self.cleared_rounds, self.target_clears, self.failed_rounds)
                    continue

                if status == 'round_cleared':
                    self.cleared_rounds += 1
                    if self.cleared_rounds >= self.target_clears:
                        if hasattr(self.active, 'stats') and isinstance(self.active.stats, dict):
                            self.active.stats.update(status='completed', reason=f'목표 완주 {self.target_clears}회 달성')
                        base = dict(result) if isinstance(result, dict) else self.get_stats()
                        base.update(status='completed', reason=f'목표 완주 {self.target_clears}회 달성')
                        return dict(base,
                                    cleared_rounds=self.cleared_rounds,
                                    failed_rounds=self.failed_rounds,
                                    target_clears=self.target_clears,
                                    attempt=self.attempt)
                    stop = self.nodes.stop_event
                    if stop.is_set(): raise _Stopped()
                    self.attempt += 1
                    adb, root, runtime_dir, hero_ids, rank_priority, max_nodes = self._args
                    self.recruitment = PartyRecruitmentBot(adb, root, runtime_dir, hero_ids=hero_ids, auto_fallback=self.auto_fallback)
                    self.nodes = NodeProgressionBot(adb, root, runtime_dir, max_nodes=max_nodes, **self.node_options)
                    self.recruitment.stop_event = self.nodes.stop_event = stop
                    self.active = self.recruitment
                    self._prepare_round()
                    logger.info('탐사 완주 후 다음 회차 시작: %d회차 (완주 %d/%d회, 패배 %d회)',
                                self.attempt, self.cleared_rounds, self.target_clears, self.failed_rounds)
                    continue

                if isinstance(result, dict):
                    return dict(result,
                                cleared_rounds=self.cleared_rounds,
                                failed_rounds=self.failed_rounds,
                                target_clears=self.target_clears,
                                attempt=self.attempt)
                return self.get_stats()
        except _Stopped:
            if hasattr(self.active, 'stats') and isinstance(self.active.stats, dict):
                self.active.stats.update(status='stopped', reason='사용자 중지')
            return dict(self.get_stats(), status='stopped', reason='사용자 중지')
        except Exception as exc:
            if hasattr(self.active, 'stats') and isinstance(self.active.stats, dict):
                self.active.stats.update(status='failed', reason=str(exc))
            if hasattr(self.active, '_record'):
                self.active._record('failed')
            logger.exception('자동 탐사 단계 전환 실패')
            return dict(self.get_stats(), status='failed', reason=str(exc))

    def _run_stages(self):
        self.recruitment.pause_control = self.nodes.pause_control = self.pause_control
        if self.debug_recorder:
            self.recruitment.debug_recorder = self.debug_recorder
            self.nodes.debug_recorder = self.debug_recorder
        screen = self.nodes._capture()
        state = self.nodes._classify(screen) if self._resume_scan else self.nodes.observer.classify(screen)
        if state == 'exploration_entry': state = None
        if state is None and self.recruitment._entry(screen) is None:
            self.active = self.nodes
            def ready(frame):
                kind = self.nodes._classify(frame) if self._resume_scan else self.nodes.observer.classify(frame)
                if kind: return ('nodes', kind)
                candidate = self.nodes.observer.noncombat_kind(frame)
                if candidate in ('rest', 'supply', 'shop', 'event'):
                    scene = self.nodes.observer.noncombat_controls(frame, candidate)
                    if isinstance(scene, dict):
                        return ('resume_node', candidate)
                return ('recruitment',) if self.recruitment._entry(frame) else None
            entry = self.nodes._wait('현재 탐사 화면 안정화 대기', ready)
            state = entry[1] if entry[0] == 'nodes' else None
            if entry[0] == 'resume_node':
                state = entry[1]
                self.nodes._verified_noncombat_node = state
                self.nodes.current_node_kind = state
                self.nodes.event_context = state == 'event'
                logger.info('중간 탐사 화면 복구: 상징 이미지·버튼 배치 확인 (%s)', state)
        if state == 'exploration_entry': state = None
        self._resume_scan = False
        if state is None:
            self.active = self.recruitment
            result = self.recruitment.run()
            if result['status'] != 'completed': return result
            self.nodes._wait('네 영웅 구성 및 입장 확인', lambda s: self.nodes.observer.find(s,'enter') if self.recruitment.observer.completed(s) else None)
            self.active = self.nodes
            screen = self.nodes._capture()
            if not self.recruitment.observer.completed(screen):
                raise RuntimeError('영웅 구성 상태가 변경됐습니다.')
            bounds = self.nodes.observer.find(screen, 'enter')
            if not bounds: raise RuntimeError('탐사 입장 버튼 없음')
            self.nodes._tap(bounds)
        else:
            self.active = self.nodes
        if state in ('rest', 'supply', 'shop', 'event', 'unknown_event'):
            kind = 'event' if state == 'unknown_event' else state
            self.nodes._verified_noncombat_node = kind
            self.nodes.current_node_kind = kind
            self.nodes.event_context = kind == 'event'
        return self.nodes.run()
