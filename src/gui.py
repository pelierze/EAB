"""
GUI 인터페이스
tkinter를 사용한 사용자 인터페이스
"""
import contextvars
import copy
import json
import logging
import os
import queue
import shutil
import sys
import tempfile
import threading
import time
import webbrowser
from contextlib import contextmanager
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext, simpledialog
from PIL import Image, ImageDraw, ImageTk

# 사운드 출력을 위한 패키지 (윈도우 전용)
try:
    import winsound
except ImportError:
    winsound = None

# 모던 UI 테마 (pip install sv-ttk 필요)
try:
    import sv_ttk
except ImportError:
    sv_ttk = None

# libpng 경고 메시지 숨기기 (cv2 import 전에 설정)
os.environ["OPENCV_LOG_LEVEL"] = "ERROR"

if __package__ in (None, ""):
    project_root = Path(__file__).resolve().parent.parent
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from src.adb_controller import ADBController
    from src.backend.manager import BackendFactory
    from src.finder.window_finder import WindowFinder
    from src.finder.window_resizer import WindowResizer
    from src.app_updater import prepare_update, launch_update, release_assets
    from src.log_split_view import LogSplitView
    from src.auto_update import get_runtime_root
    from src.chaos.exploration import ExplorationBot
    from src.chaos.observer import RecruitmentObserver
    from src.chaos.ui_values import RANK_PRIORITIES, DEFAULT_PRIORITIES, priority_index, selected_priority
    from src.image_matcher import ImageMatcher, read_image, matching_failure_guidance
    from src.json_macro_engine import JsonMacroEngine
    from src.penguin_bot import PenguinBot
    from src.event.events.minigame import MinigameEventBot, MinigameEventConfig, load_event_config
    from src.release_checker import DEFAULT_RELEASES_PAGE_URL, ChannelResult, check_updates
    from src.update_dialog import UpdateConfirmationDialog
    from src.remote_script import RemoteScriptUpdater
    from src.secret_shop_bot import SecretShopBot
    from src.app_identity import APP_WINDOW_TITLE, resolve_updater_executable, resolve_window_title
    from src.version import APP_VERSION
    from src.failure_report import save_failure_report
    from src.session_settings import (
        get_session_settings_path,
        load_session_settings_store,
        update_active_session,
        update_session_settings,
    )
    from src import i18n
else:
    from .adb_controller import ADBController
    from .backend.manager import BackendFactory
    from .finder.window_finder import WindowFinder
    from .finder.window_resizer import WindowResizer
    from .app_updater import prepare_update, launch_update, release_assets
    from .log_split_view import LogSplitView
    from .auto_update import get_runtime_root
    from .chaos.exploration import ExplorationBot
    from .chaos.observer import RecruitmentObserver
    from .chaos.ui_values import RANK_PRIORITIES, DEFAULT_PRIORITIES, priority_index, selected_priority
    from .image_matcher import ImageMatcher, read_image, matching_failure_guidance
    from .json_macro_engine import JsonMacroEngine
    from .penguin_bot import PenguinBot
    from .event.events.minigame import MinigameEventBot, MinigameEventConfig, load_event_config
    from .release_checker import DEFAULT_RELEASES_PAGE_URL, ChannelResult, check_updates
    from .update_dialog import UpdateConfirmationDialog
    from .remote_script import RemoteScriptUpdater
    from .secret_shop_bot import SecretShopBot
    from .app_identity import APP_WINDOW_TITLE, resolve_updater_executable, resolve_window_title
    from .version import APP_VERSION
    from .failure_report import save_failure_report
    from .session_settings import (
        get_session_settings_path,
        load_session_settings_store,
        update_active_session,
        update_session_settings,
    )
    from . import i18n

from src.log_paths import MODULES, log_root
from src.log_retention import BotLogHandler, ModuleLogHandler, CleanupResult, cleanup_logs, trim_records

logger = logging.getLogger(__name__)
LOG_MODE = contextvars.ContextVar("log_mode", default=None)
LOG_SESSION = contextvars.ContextVar("log_session", default="App")
SUPPORT_URL = "https://buymeacoffee.com/pelierze"
GITHUB_URL = "https://github.com/pelierze/EAB"
try:
    from gear_approval_pin import ENABLE_GEAR_TAB
except ImportError:
    ENABLE_GEAR_TAB = False


def create_github_icon_image(size: int = 16):
    """Render a crisp white GitHub mark icon in memory for the header button."""
    try:
        from PIL import ImageDraw
        scale = 4
        canvas = size * scale
        img = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        # Outer circular badge
        margin = 2
        draw.ellipse((margin, margin, canvas - margin, canvas - margin), fill=(255, 255, 255, 255))
        # Dark silhouette cutout of Octocat head + ears + body (creates negative-space mark)
        bg = (36, 41, 47, 255)
        cx = canvas // 2
        # Ears
        draw.polygon([(cx - 16, 15), (cx - 19, 28), (cx - 8, 22)], fill=bg)
        draw.polygon([(cx + 16, 15), (cx + 19, 28), (cx + 8, 22)], fill=bg)
        # Head
        draw.ellipse((cx - 18, 18, cx + 18, 43), fill=bg)
        # Neck / body connecting to bottom edge
        draw.chord((cx - 10, 38, cx + 10, canvas + 6), start=180, end=360, fill=bg)
        draw.rectangle((cx - 9, 44, cx + 9, canvas - 2), fill=bg)
        # Subtle tail curve on left
        draw.arc((cx - 22, 42, cx - 6, 56), start=160, end=290, fill=bg, width=3)
        resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.LANCZOS)
        resized = img.resize((size, size), resampling)
        return ImageTk.PhotoImage(resized)
    except Exception:
        return None


def get_resource_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent.parent


def load_window_icon_image(image_path: Path):
    if not image_path.exists():
        return None
    try:
        if image_path.suffix.lower() == ".ico":
            with Image.open(image_path) as image:
                return ImageTk.PhotoImage(image.copy())
        return tk.PhotoImage(file=str(image_path))
    except Exception as exc:
        logger.warning("창 아이콘 이미지를 불러오지 못했습니다: %s (%s)", image_path, exc)
        return None


@contextmanager
def log_session(session_name: str, mode=None):
    mode_token = LOG_MODE.set(mode)
    token = LOG_SESSION.set(session_name)
    try:
        yield
    finally:
        LOG_SESSION.reset(token)
        LOG_MODE.reset(mode_token)


class SessionContextFilter(logging.Filter):
    def filter(self, record):
        record.mode = LOG_MODE.get()
        record.session_name = LOG_SESSION.get("App")
        return True


class TextHandler(logging.Handler):
    """세션별 로그를 텍스트 위젯에 출력하는 핸들러"""

    ACTIVE_POLL_MS = 50
    IDLE_POLL_MS = 250

    def __init__(self, text_widget, session_name):
        super().__init__()
        self.text_widget = text_widget
        self.session_name = session_name
        self._messages = queue.Queue(maxsize=2000)
        self._gui_closed = False
        self._poll_id = self.text_widget.after(self.IDLE_POLL_MS, self._drain)
        self.text_widget.bind('<Destroy>', self._on_destroy, add='+')

    def emit(self, record):
        record_session = getattr(record, "session_name", "App")
        if record_session not in (self.session_name, "App"):
            return

        if self._gui_closed:
            return
        # Handler.emit runs with the logging lock held. Never call Tk here:
        # a worker waiting for Tk can deadlock a GUI thread writing a log.
        try:
            self._messages.put_nowait(self.format(record))
        except queue.Full:
            pass  # The file handler still retains the complete log.

    def _drain(self):
        self._poll_id = None
        if self._gui_closed:
            return
        messages = []
        for _ in range(100):
            try:
                messages.append(self._messages.get_nowait())
            except queue.Empty:
                break
        try:
            if messages:
                is_at_bottom = self.text_widget.yview()[1] >= 0.99
                self.text_widget.configure(state='normal')
                self.text_widget.insert(tk.END, '\n'.join(messages) + '\n')
                self.text_widget.configure(state='disabled')
                if is_at_bottom:
                    self.text_widget.yview(tk.END)
            next_delay = self.ACTIVE_POLL_MS if messages else self.IDLE_POLL_MS
            self._poll_id = self.text_widget.after(next_delay, self._drain)
        except tk.TclError:
            self.close()

    def _on_destroy(self, event):
        if event.widget is not self.text_widget:
            return
        if self._poll_id is not None:
            try:
                self.text_widget.after_cancel(self._poll_id)
            except tk.TclError:
                pass
            self._poll_id = None
        logging.getLogger().removeHandler(self)
        self.close()

    def close(self):
        self._gui_closed = True
        super().close()


class ShopResolutionDialog(simpledialog.Dialog):
    def __init__(self, parent, size):
        self.width, self.height = size
        super().__init__(parent, title=i18n.tr("해상도 불일치"))

    def body(self, master):
        ttk.Label(
            master,
            text=i18n.tr(
                "현재 감지된 해상도는 {w}×{h}입니다.\n"
                "권장 해상도 1280×720과 달라 비밀상점 자동화가 오작동할 수 있습니다.",
                w=self.width,
                h=self.height,
            ),
            justify=tk.LEFT,
            wraplength=420,
        ).pack(padx=12, pady=10)

    def buttonbox(self):
        buttons = ttk.Frame(self)
        buttons.pack(anchor=tk.E, padx=12, pady=(0, 12))
        ttk.Button(buttons, text=i18n.tr("취소"), command=self.cancel).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(buttons, text=i18n.tr("계속하기"), command=self.ok).pack(side=tk.LEFT)
        self.bind("<Escape>", self.cancel)

    def apply(self):
        self.result = True


class SessionView:
    """하나의 앱플레이어/봇 세션을 관리합니다."""

    SKY_STONES_PER_REFRESH = 3
    MYSTIC_MEDALS_PER_PURCHASE = 50
    COVENANT_BOOKMARKS_PER_PURCHASE = 5

    _TAB_FEATURE_KEYS = {
        "shop": "secret_shop",
        "penguin": "penguin",
        "chaos": "dimensional_exploration",
        "event": "event",
    }

    _SHOP_LAZY_ATTRS = frozenset({
        "settings_frame",
        "refresh_count_label",
        "refresh_count_var",
        "refresh_count_entry",
        "refresh_count_unit_label",
        "sky_stone_budget_label",
        "sky_stone_budget_var",
        "sky_stone_budget_entry",
        "sky_stone_budget_unit_label",
        "natural_refresh_var",
        "natural_refresh_checkbox",
        "buy_count_label",
        "buy_count_entry",
        "buy_count_unit_label",
        "friendship_point_var",
        "friendship_point_checkbox",
        "threshold_header_label",
        "mystic_medal_threshold_label",
        "mystic_medal_threshold",
        "covenant_bookmark_threshold_label",
        "covenant_bookmark_threshold",
        "friendship_point_threshold_label",
        "friendship_point_threshold",
        "purchase_button_threshold_label",
        "purchase_button_threshold",
        "buy_button_threshold_label",
        "buy_button_threshold",
        "refresh_button_threshold_label",
        "refresh_button_threshold",
        "macro_select_label",
        "macro_combo",
        "start_btn",
        "continue_shop_btn",
        "pause_btn",
        "resume_btn",
        "stop_btn",
        "test_btn",
        "pause_label",
        "stats_frame",
        "total_refresh_title_label",
        "total_refresh_label",
        "mystic_title_label",
        "mystic_label",
        "bookmark_title_label",
        "bookmark_label",
        "elapsed_time_title_label",
        "elapsed_time_label",
        "sky_stone_title_label",
        "sky_stone_label",
        "bookmark_efficiency_title_label",
        "bookmark_efficiency_label",
        "mystic_efficiency_title_label",
        "mystic_efficiency_label",
        "friendship_title_label",
        "friendship_label",
        "estimated_remaining_title_label",
        "estimated_remaining_label",
        "shop_sound_var",
        "shop_sound_checkbox",
    })

    _SESSION_UI_LAZY_ATTRS = frozenset({
        "connection_frame",
        "connection_header_frame",
        "backend_label",
        "backend_adb_radio",
        "backend_stove_radio",
        "disconnect_btn",
        "connect_btn",
        "connection_status",
        "release_info_frame",
        "version_badge",
        "release_check_btn",
        "release_status_label",
        "release_link_btn",
        "prerelease_status_label",
        "prerelease_link_btn",
        "adb_ctrl_frame",
        "ip_label",
        "ip_entry",
        "port_label",
        "port_entry",
        "scan_btn",
        "device_label",
        "device_combo",
        "stove_ctrl_frame",
        "stove_label",
        "stove_combo",
        "stove_scan_btn",
        "stove_resize_btn",
        "stove_resize_status",
        "stove_admin_btn",
        "options_row_frame",
        "debug_mode_var",
        "debug_checkbox",
        "mumu_mode_var",
        "mumu_checkbox",
        "mode_notebook",
        "shop_tab",
        "penguin_tab",
        "chaos_tab",
        "event_tab",
        "log_frame",
        "log_title_label",
        "clear_log_btn",
        "cleanup_btn",
        "expand_log_btn",
        "log_text",
    })

    def __getattr__(self, name: str):
        if not self.__dict__.get("_lazy_ui_enabled", False) or self.__dict__.get("_resolving_lazy_attr", False):
            raise AttributeError(name)
        target_tab = None
        if name.startswith("event_"):
            target_tab = "event"
        elif name.startswith("penguin_"):
            target_tab = "penguin"
        elif name.startswith("chaos_"):
            target_tab = "chaos"
        elif name in self._SHOP_LAZY_ATTRS:
            target_tab = "shop"

        if target_tab is not None or name in self._SESSION_UI_LAZY_ATTRS:
            self._resolving_lazy_attr = True
            try:
                if not self.__dict__.get("_ui_initialized", False):
                    self.ensure_ui_built()
                if target_tab is not None and target_tab not in self._built_tabs:
                    self._ensure_tab_built(target_tab)
            finally:
                self._resolving_lazy_attr = False
            if name in self.__dict__:
                return self.__dict__[name]
        raise AttributeError(name)

    def __init__(self, app, index: int, parent, *, defer_ui: bool = False):
        self.app = app
        self.index = index
        self.name = f"세션 {index}"
        self.session_id = f"session_{index}"
        self.root = parent
        self.log_root = log_root()
        self.runtime_dir = self.log_root / "image_test" / self.session_id
        self.adb_controller = None
        self.bot = None
        self.bot_thread = None
        self.is_running = False
        self.was_stopped_by_user = False
        self.selected_macro_id = "secret_shop"
        self.scanned_devices = {}
        self.selected_device_info = None
        self.current_mode = None
        self.input_profile_label_text = "MuMu 앱플레이어 사용 (호환 드래그 사용)"
        self.buy_count_default_label_text = "구매 완료 확인 최대 횟수:"
        self.buy_count_default_unit_text = "회"
        self._saved_session_data = {}
        self._load_saved_session_data()
        saved_conn = self._saved_session_data.get("connection") if isinstance(self._saved_session_data, dict) else None
        saved_backend = saved_conn.get("backend_type") if isinstance(saved_conn, dict) else None
        # STOVE 모드는 단일 클라이언트 연결이므로 세션 1만 기본 활성화
        if saved_backend in ("adb", "stove"):
            initial_backend = saved_backend
        else:
            initial_backend = "stove" if ("--stove" in sys.argv and self.session_id == 1) else "adb"
        self.backend_type_var = tk.StringVar(value=initial_backend)
        self.scanned_stove_windows = []
        self._shop_input_syncing = False
        self._restoring_session_settings = False
        self._session_settings_save_after_id = None
        self._conn_status_raw = "● 연결 안됨"
        self._last_stats = None
        self._ui_initialized = False
        self._lazy_ui_enabled = True
        self._resolving_lazy_attr = False
        self._built_tabs = set()
        self._last_saved_settings_payload = None
        self._log_handler_attached = False
        self._pending_remote_config = None

        self.frame = LogSplitView(parent, get_runtime_root() / 'updates/ui-layout.json', self.session_id)
        if not defer_ui:
            self.ensure_ui_built()

    def ensure_ui_built(self) -> None:
        """Build session header, active mode tab, and log pane on first display."""
        if self._ui_initialized:
            return
        self._ui_initialized = True
        self._create_widgets()
        self._apply_session_visual_style()
        self.apply_ui_language()
        self.frame.options.bind_children()
        if getattr(self.app, "_logging_initialized", False) and not self._log_handler_attached:
            self.add_log_handler()
        pending_remote = (
            self._pending_remote_config
            if self._pending_remote_config is not None
            else getattr(self.app, "remote_settings", None)
        )
        if pending_remote:
            self.apply_settings_update(pending_remote)
        self._sync_release_status()
        if self._ui_initialized and self.mode_notebook.select():
            self._last_saved_settings_payload = copy.deepcopy(self._collect_session_settings())
        if "--stove" in sys.argv and self.session_id == 1:
            self.root.after(300, self._on_backend_type_changed)

    def _create_widgets(self):
        self.connection_frame = ttk.LabelFrame(self.frame.header, text="연결 설정 (ADB)", padding=10)
        self.connection_frame.pack(fill=tk.X, padx=10, pady=5)

        # Row 0: 실행 환경 선택 & 공통 제어 버튼
        self.connection_header_frame = ttk.Frame(self.connection_frame)
        self.connection_header_frame.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))

        self.backend_label = ttk.Label(self.connection_header_frame, text="실행 환경:")
        self.backend_label.pack(side=tk.LEFT, padx=(5, 8))

        self.backend_adb_radio = ttk.Radiobutton(
            self.connection_header_frame,
            text="앱플레이어 (ADB)",
            variable=self.backend_type_var,
            value="adb",
            command=self._on_backend_type_changed,
        )
        self.backend_adb_radio.pack(side=tk.LEFT, padx=(0, 16))

        self.backend_stove_radio = ttk.Radiobutton(
            self.connection_header_frame,
            text="STOVE PC 클라이언트",
            variable=self.backend_type_var,
            value="stove",
            command=self._on_backend_type_changed,
        )
        self.backend_stove_radio.pack(side=tk.LEFT, padx=(0, 16))

        self.disconnect_btn = ttk.Button(
            self.connection_header_frame,
            text="연결 해제",
            command=self._disconnect_device,
            state=tk.DISABLED,
        )
        self.disconnect_btn.pack(side=tk.RIGHT, padx=(4, 5))

        self.connect_btn = ttk.Button(self.connection_header_frame, text="연결", command=self._connect_device)
        self.connect_btn.pack(side=tk.RIGHT, padx=(4, 4))

        self.connection_status = ttk.Label(self.connection_header_frame, text="● 연결 안됨", foreground="#E53935")
        self.connection_status.pack(side=tk.RIGHT, padx=(10, 12))

        self.connection_frame.columnconfigure(0, weight=1)
        self.connection_frame.columnconfigure(1, weight=0)

        self.release_info_frame = ttk.Frame(self.connection_frame, style="CardInner.TFrame")
        self.release_info_frame.grid(row=1, column=1, rowspan=2, sticky=tk.E, padx=(12, 5))

        self.version_badge = ttk.Label(
            self.release_info_frame,
            text=f"v{APP_VERSION}",
            style="Badge.TLabel",
        )
        self.version_badge.pack(anchor="e", pady=(0, 6))

        self.release_status_label = ttk.Label(
            self.release_info_frame,
            text="릴리즈 확인 중...",
            style="StatusInline.TLabel",
        )
        self.release_status_label.pack(anchor="e")

        self.release_check_btn = ttk.Button(
            self.release_info_frame,
            style="Secondary.TButton",
            command=lambda: self.app._start_release_check(manual=True),
        )
        self.release_check_btn.pack(anchor="e", pady=(4, 0))

        self.release_link_btn = ttk.Button(
            self.release_info_frame,
            text="업데이트 후 재시작",
            style="Secondary.TButton",
            command=self._open_release_page,
        )
        self.release_link_btn.pack(anchor="e", pady=(8, 0))
        self.release_link_btn.pack_forget()

        self.prerelease_status_label = ttk.Label(
            self.release_info_frame,
            text="",
            foreground="#C46A1A",
            style="StatusInline.TLabel",
        )
        self.prerelease_status_label.pack(anchor="e")
        self.prerelease_status_label.pack_forget()

        self.prerelease_link_btn = ttk.Button(
            self.release_info_frame,
            text="프리릴리즈 업데이트",
            style="Secondary.TButton",
            command=self._open_prerelease_page,
        )
        self.prerelease_link_btn.pack(anchor="e", pady=(4, 0))
        self.prerelease_link_btn.pack_forget()

        # Row 1-A: ADB 연결 컨트롤 프레임
        self.adb_ctrl_frame = ttk.Frame(self.connection_frame)
        self.adb_ctrl_frame.grid(row=1, column=0, sticky=tk.W, padx=0, pady=4)

        self.ip_label = ttk.Label(self.adb_ctrl_frame, text="IP 주소:")
        self.ip_label.grid(row=0, column=0, sticky=tk.W, padx=5)
        self.ip_entry = ttk.Entry(self.adb_ctrl_frame, width=14)
        self.ip_entry.insert(0, "127.0.0.1")
        self.ip_entry.grid(row=0, column=1, padx=5)

        self.port_label = ttk.Label(self.adb_ctrl_frame, text="포트:")
        self.port_label.grid(row=0, column=2, sticky=tk.W, padx=5)
        self.port_entry = ttk.Entry(self.adb_ctrl_frame, width=7)
        self.port_entry.insert(0, "5555")
        self.port_entry.grid(row=0, column=3, padx=5)

        self.scan_btn = ttk.Button(self.adb_ctrl_frame, text="장치 검색", command=self._scan_devices)
        self.scan_btn.grid(row=0, column=4, padx=5)

        self.device_label = ttk.Label(self.adb_ctrl_frame, text="장치:")
        self.device_label.grid(row=0, column=5, sticky=tk.W, padx=5)
        self.device_combo = ttk.Combobox(self.adb_ctrl_frame, width=28, state="readonly")
        self.device_combo.grid(row=0, column=6, sticky=tk.W, padx=5)
        self.device_combo.bind("<<ComboboxSelected>>", self._on_device_selected)

        # Row 1-B: STOVE 연결 컨트롤 프레임
        self.stove_ctrl_frame = ttk.Frame(self.connection_frame)
        self.stove_ctrl_frame.grid(row=1, column=0, sticky=tk.W, padx=0, pady=4)

        self.stove_label = ttk.Label(self.stove_ctrl_frame, text="에픽세븐 창:")
        self.stove_label.grid(row=0, column=0, sticky=tk.W, padx=5)
        self.stove_combo = ttk.Combobox(self.stove_ctrl_frame, width=38, state="readonly")
        self.stove_combo.grid(row=0, column=1, sticky=tk.W, padx=5)

        self.stove_scan_btn = ttk.Button(self.stove_ctrl_frame, text="창 새로고침", command=self._scan_stove_windows)
        self.stove_scan_btn.grid(row=0, column=2, padx=5)
        self.stove_resize_btn = ttk.Button(self.stove_ctrl_frame, text="1280×720으로 맞추기", command=self._resize_stove_window)
        self.stove_resize_btn.grid(row=0, column=3, sticky=tk.W, padx=5)
        self.stove_resize_status = ttk.Label(self.stove_ctrl_frame, text="")
        self.stove_resize_status.grid(row=0, column=4, sticky=tk.W, padx=5)

        import ctypes
        is_admin_user = bool(ctypes.windll.shell32.IsUserAnAdmin()) if sys.platform == "win32" else True
        if not is_admin_user:
            self.stove_admin_btn = ttk.Button(
                self.stove_ctrl_frame,
                text="⚠️ 관리자 권한으로 재실행",
                command=self._restart_as_admin,
            )
            self.stove_admin_btn.grid(row=0, column=5, padx=8)

        # Row 2: 공통 옵션
        self.options_row_frame = ttk.Frame(self.connection_frame)
        self.options_row_frame.grid(row=2, column=0, sticky=tk.W, padx=0, pady=2)

        self.debug_mode_var = tk.BooleanVar(value=False)
        self.debug_checkbox = ttk.Checkbutton(
            self.options_row_frame,
            text="디버그 모드 (상세 로그)",
            variable=self.debug_mode_var,
        )
        self.debug_checkbox.grid(row=0, column=0, sticky=tk.W, padx=5)

        self.mumu_mode_var = tk.BooleanVar(value=False)
        self.mumu_checkbox = ttk.Checkbutton(
            self.options_row_frame,
            text=self.input_profile_label_text,
            variable=self.mumu_mode_var,
            command=self._on_input_profile_changed,
        )
        self.mumu_checkbox.grid(row=0, column=1, sticky=tk.W, padx=(15, 5))

        # 초기 실행 환경에 맞춰 컨트롤 프레임 표시
        if self.backend_type_var.get() == "stove":
            self.adb_ctrl_frame.grid_remove()
            self.stove_ctrl_frame.grid(row=1, column=0, sticky=tk.W, padx=0, pady=4)
            self.mumu_checkbox.config(state=tk.DISABLED)
            self.connection_frame.config(text="연결 설정 (STOVE PC 클라이언트)")
        else:
            self.stove_ctrl_frame.grid_remove()

        self.mode_notebook = ttk.Notebook(self.frame.options.content)
        self.mode_notebook.pack(fill=tk.BOTH, expand=False, padx=10, pady=5)
        self.shop_tab = ttk.Frame(self.mode_notebook)
        self.penguin_tab = ttk.Frame(self.mode_notebook)
        self.chaos_tab = ttk.Frame(self.mode_notebook)
        self.event_tab = ttk.Frame(self.mode_notebook)
        self.mode_notebook.add(self.shop_tab, text="비밀상점")
        self.mode_notebook.add(self.penguin_tab, text="펭귄")
        self.mode_notebook.add(self.chaos_tab, text="자동 탐사")
        self.mode_notebook.add(self.event_tab, text="이벤트")

        self._tab_tooltip_window = None
        self._tab_tooltip_label = None
        self.mode_notebook.bind('<<NotebookTabChanged>>', self._on_mode_tab_changed, add='+')
        self.mode_notebook.bind('<Motion>', self._on_mode_notebook_motion, add='+')
        self.mode_notebook.bind('<Leave>', self._on_mode_notebook_leave, add='+')
        self.mode_notebook.bind('<ButtonPress-1>', self._on_mode_notebook_leave, add='+')
        self.mode_notebook.bind('<Destroy>', self._on_mode_notebook_leave, add='+')
        for tab in (self.shop_tab, self.penguin_tab, self.chaos_tab, self.event_tab):
            tab.bind('<Configure>', self._resize_mode_tab, add='+')

        self.log_frame = self.frame.log

        log_header_frame = ttk.Frame(self.log_frame, style="CardInner.TFrame")
        log_header_frame.pack(fill=tk.X, pady=(0, 6))

        self.log_title_label = ttk.Label(log_header_frame, text="로그")
        self.log_title_label.pack(side=tk.LEFT, anchor="n")

        self.clear_log_btn = ttk.Button(log_header_frame, text="로그 클리어", command=self._clear_log)
        self.clear_log_btn.pack(side=tk.RIGHT, anchor="n")
        self.cleanup_btn = ttk.Button(log_header_frame, text=i18n.tr("누적 파일 정리"),
                                      style="Secondary.TButton", command=lambda: self.app._cleanup_logs(manual=True))
        self.cleanup_btn.pack(side=tk.RIGHT, padx=(0, 8))
        self.expand_log_btn = ttk.Button(log_header_frame, text='옵션 다시 보기' if self.frame.expanded else '로그 확대', command=self._toggle_log)
        self.expand_log_btn.pack(side=tk.RIGHT, padx=(0, 8))

        self.log_text = scrolledtext.ScrolledText(self.log_frame, state="disabled", height=8, wrap=tk.WORD)
        self.log_text.pack(fill=tk.BOTH, expand=True)

        self._sync_release_status()
        self._load_saved_session_data()
        self._restoring_session_settings = True
        try:
            if self._saved_session_data:
                self._apply_session_settings_dict(self._saved_session_data, tabs=set())
            initial_tab = self._resolve_initial_tab_id()
            self._ensure_tab_built(initial_tab)
            self._apply_language_feature_support()
            target_widget = self._mode_tab_map().get(initial_tab)
            if target_widget is not None:
                try:
                    if str(self.mode_notebook.tab(target_widget, "state")) != "disabled":
                        self.mode_notebook.select(target_widget)
                except Exception:
                    logger.exception("초기 모드 탭 선택 실패: %s", initial_tab)
        finally:
            self._restoring_session_settings = False
        self._bind_header_settings_persistence()
        self.mode_notebook.after_idle(self._resize_mode_tab)

    def _resolve_initial_tab_id(self) -> str:
        lang = i18n.get_language()
        saved_tab = self._saved_session_data.get("active_tab") if isinstance(self._saved_session_data, dict) else None
        if saved_tab in self._TAB_FEATURE_KEYS and i18n.is_feature_supported(self._TAB_FEATURE_KEYS[saved_tab], lang):
            return saved_tab
        for tab_id, feature_key in self._TAB_FEATURE_KEYS.items():
            if i18n.is_feature_supported(feature_key, lang):
                return tab_id
        return "shop"

    def _ensure_tab_built(self, tab_id: str) -> None:
        if tab_id not in self._TAB_FEATURE_KEYS or tab_id in self._built_tabs:
            return
        self._built_tabs.add(tab_id)
        if tab_id == "shop":
            self._create_shop_widgets()
        elif tab_id == "penguin":
            self._create_penguin_widgets()
        elif tab_id == "chaos":
            self._create_chaos_widgets()
        elif tab_id == "event":
            self._create_event_widgets()

        self._apply_tab_visual_style(tab_id)
        if tab_id == "shop":
            pending_remote = (
                self._pending_remote_config
                if self._pending_remote_config is not None
                else getattr(self.app, "remote_settings", None)
            )
            if pending_remote:
                self._apply_shop_remote_config(pending_remote)
        if not self._saved_session_data:
            self._load_saved_session_data()
        if self._saved_session_data:
            was_restoring = self._restoring_session_settings
            self._restoring_session_settings = True
            try:
                self._apply_session_settings_dict(self._saved_session_data, tabs={tab_id})
            finally:
                self._restoring_session_settings = was_restoring
        self._apply_tab_ui_language(tab_id)
        self._bind_tab_settings_persistence(tab_id)
        self._sync_tab_control_states(tab_id)
        if hasattr(self, "frame") and hasattr(self.frame, "options"):
            self.frame.options.bind_children()
        if self._last_saved_settings_payload is not None:
            collected_tab = self._collect_tab_settings(tab_id)
            if collected_tab is not None:
                self._last_saved_settings_payload[tab_id] = copy.deepcopy(collected_tab)

    def _on_mode_tab_changed(self, _event=None):
        tab_id = self._get_active_mode_tab_id()
        self._ensure_tab_built(tab_id)
        self._resize_mode_tab()
        self._save_session_settings()

    def _create_shop_widgets(self):
        self.settings_frame = ttk.LabelFrame(self.shop_tab, text="매크로 설정", padding=10)
        self.settings_frame.pack(fill=tk.X, padx=10, pady=5)

        self.refresh_count_label = ttk.Label(self.settings_frame, text="리프레시 횟수:")
        self.refresh_count_label.grid(row=0, column=0, sticky=tk.W, padx=5, pady=5)
        self.refresh_count_var = tk.StringVar(value="100")
        self.refresh_count_entry = ttk.Entry(
            self.settings_frame,
            width=10,
            textvariable=self.refresh_count_var,
        )
        self.refresh_count_entry.grid(row=0, column=1, sticky=tk.W, padx=5, pady=5)
        self.refresh_count_unit_label = ttk.Label(self.settings_frame, text="회")
        self.refresh_count_unit_label.grid(row=0, column=2, sticky=tk.W)

        self.sky_stone_budget_label = ttk.Label(self.settings_frame, text="사용 하늘석:")
        self.sky_stone_budget_label.grid(row=0, column=3, sticky=tk.W, padx=(20, 5), pady=5)
        self.sky_stone_budget_var = tk.StringVar(value="300")
        self.sky_stone_budget_entry = ttk.Entry(
            self.settings_frame,
            width=10,
            textvariable=self.sky_stone_budget_var,
        )
        self.sky_stone_budget_entry.grid(row=0, column=4, sticky=tk.W, padx=5, pady=5)
        self.sky_stone_budget_unit_label = ttk.Label(self.settings_frame, text="개")
        self.sky_stone_budget_unit_label.grid(row=0, column=5, sticky=tk.W)
        self.refresh_count_var.trace_add("write", self._sync_sky_stones_from_refresh_count)
        self.sky_stone_budget_var.trace_add("write", self._sync_refresh_count_from_sky_stones)

        self.natural_refresh_var = tk.BooleanVar(value=False)
        self.natural_refresh_checkbox = ttk.Checkbutton(
            self.settings_frame,
            text="자연 갱신만 구매 (하늘석 0개 / 15분 간격 / 중지까지)",
            variable=self.natural_refresh_var,
            command=self._update_natural_refresh_controls,
        )
        self.natural_refresh_checkbox.grid(row=3, column=0, columnspan=6, sticky=tk.W, padx=5, pady=5)

        self.shop_sound_var = tk.BooleanVar(value=True)
        self.shop_sound_checkbox = ttk.Checkbutton(
            self.settings_frame,
            text="완료 안내음 사용",
            variable=self.shop_sound_var,
        )
        self.shop_sound_checkbox.grid(row=4, column=0, columnspan=6, sticky=tk.W, padx=5, pady=5)

        self.buy_count_label = ttk.Label(self.settings_frame, text="구매 완료 확인 최대 횟수:")
        self.buy_count_label.grid(row=1, column=0, sticky=tk.W, padx=5, pady=5)
        self.buy_count_entry = ttk.Entry(self.settings_frame, width=10)
        self.buy_count_entry.insert(0, "3")
        self.buy_count_entry.grid(row=1, column=1, sticky=tk.W, padx=5, pady=5)
        self.buy_count_unit_label = ttk.Label(self.settings_frame, text="회")
        self.buy_count_unit_label.grid(row=1, column=2, sticky=tk.W)

        self.friendship_point_var = tk.BooleanVar(value=False)
        self.friendship_point_checkbox = ttk.Checkbutton(
            self.settings_frame,
            text="우정 포인트 구매",
            variable=self.friendship_point_var,
        )
        self.friendship_point_checkbox.grid(row=2, column=0, columnspan=3, sticky=tk.W, padx=5, pady=5)

        self.threshold_header_label = ttk.Label(
            self.settings_frame,
            text="=== 이미지 매칭 정확도 (70-99) ===",
            font=("맑은 고딕", 9, "bold"),
        )
        self.threshold_header_label.grid(row=0, column=6, columnspan=3, sticky=tk.W, padx=(30, 5), pady=(0, 5))

        self.mystic_medal_threshold_label = ttk.Label(self.settings_frame, text="신비의 메달:")
        self.mystic_medal_threshold_label.grid(row=1, column=6, sticky=tk.W, padx=(30, 5), pady=2)
        self.mystic_medal_threshold = ttk.Entry(self.settings_frame, width=8)
        self.mystic_medal_threshold.insert(0, "95")
        self.mystic_medal_threshold.grid(row=1, column=7, sticky=tk.W, padx=5, pady=2)
        ttk.Label(self.settings_frame, text="%").grid(row=1, column=8, sticky=tk.W)

        self.covenant_bookmark_threshold_label = ttk.Label(self.settings_frame, text="성약의 책갈피:")
        self.covenant_bookmark_threshold_label.grid(row=2, column=6, sticky=tk.W, padx=(30, 5), pady=2)
        self.covenant_bookmark_threshold = ttk.Entry(self.settings_frame, width=8)
        self.covenant_bookmark_threshold.insert(0, "95")
        self.covenant_bookmark_threshold.grid(row=2, column=7, sticky=tk.W, padx=5, pady=2)
        ttk.Label(self.settings_frame, text="%").grid(row=2, column=8, sticky=tk.W)

        self.friendship_point_threshold_label = ttk.Label(self.settings_frame, text="우정 포인트:")
        self.friendship_point_threshold_label.grid(row=3, column=6, sticky=tk.W, padx=(30, 5), pady=2)
        self.friendship_point_threshold = ttk.Entry(self.settings_frame, width=8)
        self.friendship_point_threshold.insert(0, "95")
        self.friendship_point_threshold.grid(row=3, column=7, sticky=tk.W, padx=5, pady=2)
        ttk.Label(self.settings_frame, text="%").grid(row=3, column=8, sticky=tk.W)

        self.purchase_button_threshold_label = ttk.Label(self.settings_frame, text="구입 버튼:")
        self.purchase_button_threshold_label.grid(row=4, column=6, sticky=tk.W, padx=(30, 5), pady=2)
        self.purchase_button_threshold = ttk.Entry(self.settings_frame, width=8)
        self.purchase_button_threshold.insert(0, "92")
        self.purchase_button_threshold.grid(row=4, column=7, sticky=tk.W, padx=5, pady=2)
        ttk.Label(self.settings_frame, text="%").grid(row=4, column=8, sticky=tk.W)

        self.buy_button_threshold_label = ttk.Label(self.settings_frame, text="구매 버튼:")
        self.buy_button_threshold_label.grid(row=5, column=6, sticky=tk.W, padx=(30, 5), pady=2)
        self.buy_button_threshold = ttk.Entry(self.settings_frame, width=8)
        self.buy_button_threshold.insert(0, "92")
        self.buy_button_threshold.grid(row=5, column=7, sticky=tk.W, padx=5, pady=2)
        ttk.Label(self.settings_frame, text="%").grid(row=5, column=8, sticky=tk.W)

        self.refresh_button_threshold_label = ttk.Label(self.settings_frame, text="갱신 버튼:")
        self.refresh_button_threshold_label.grid(row=6, column=6, sticky=tk.W, padx=(30, 5), pady=2)
        self.refresh_button_threshold = ttk.Entry(self.settings_frame, width=8)
        self.refresh_button_threshold.insert(0, "92")
        self.refresh_button_threshold.grid(row=6, column=7, sticky=tk.W, padx=5, pady=2)
        ttk.Label(self.settings_frame, text="%").grid(row=6, column=8, sticky=tk.W)

        control_frame = ttk.Frame(self.shop_tab, style="CardInner.TFrame", padding=10)
        control_frame.pack(fill=tk.X, padx=10, pady=5)

        self.macro_select_label = ttk.Label(control_frame, text="매크로:")
        self.macro_combo = ttk.Combobox(control_frame, width=22, state="readonly")
        self.refresh_macro_combo()
        self.macro_combo.bind("<<ComboboxSelected>>", self._on_macro_selected)

        self.start_btn = ttk.Button(control_frame, text="▶ 시작", command=self._start_bot, state=tk.DISABLED)
        self.start_btn.pack(side=tk.LEFT, padx=5)

        self.continue_shop_btn = ttk.Button(
            control_frame,
            text="▶ 이어하기",
            command=self._continue_shop_bot,
            state=tk.DISABLED,
        )
        self.continue_shop_btn.pack(side=tk.LEFT, padx=5)

        self.pause_btn = ttk.Button(control_frame, text="⏸ 일시정지", command=self._pause_bot, state=tk.DISABLED)
        self.pause_btn.pack(side=tk.LEFT, padx=5)

        self.resume_btn = ttk.Button(control_frame, text="▶ 재개", command=self._resume_bot, state=tk.DISABLED)
        self.resume_btn.pack(side=tk.LEFT, padx=5)

        self.stop_btn = ttk.Button(control_frame, text="■ 중지", command=self._stop_bot, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=5)

        self.test_btn = ttk.Button(control_frame, text="💡 이미지 테스트", command=self._test_image_matching, state=tk.DISABLED)
        self.test_btn.pack(side=tk.LEFT, padx=5)

        self.pause_label = ttk.Label(control_frame, text="", foreground="#FB8C00", font=("맑은 고딕", 10, "bold"))
        self.pause_label.pack(side=tk.LEFT, padx=10)

        self.stats_frame = ttk.LabelFrame(self.shop_tab, text="통계", padding=10)
        self.stats_frame.pack(fill=tk.X, padx=10, pady=5)

        stats_grid = ttk.Frame(self.stats_frame, style="CardInner.TFrame")
        stats_grid.pack(fill=tk.X)

        self.total_refresh_title_label = ttk.Label(stats_grid, text="진행 완료:")
        self.total_refresh_title_label.grid(row=0, column=0, sticky=tk.W, padx=5, pady=2)
        self.total_refresh_label = ttk.Label(stats_grid, text="0", foreground="#1E88E5", font=("맑은 고딕", 10, "bold"))
        self.total_refresh_label.grid(row=0, column=1, sticky=tk.W, padx=5, pady=2)

        self.mystic_title_label = ttk.Label(stats_grid, text="신비의 메달:")
        self.mystic_title_label.grid(row=0, column=4, sticky=tk.W, padx=5, pady=2)
        self.mystic_label = ttk.Label(stats_grid, text="0", foreground="#1E88E5", font=("맑은 고딕", 10, "bold"))
        self.mystic_label.grid(row=0, column=5, sticky=tk.W, padx=5, pady=2)

        self.bookmark_title_label = ttk.Label(stats_grid, text="성약의 책갈피:")
        self.bookmark_title_label.grid(row=0, column=2, sticky=tk.W, padx=5, pady=2)
        self.bookmark_label = ttk.Label(stats_grid, text="0", foreground="#1E88E5", font=("맑은 고딕", 10, "bold"))
        self.bookmark_label.grid(row=0, column=3, sticky=tk.W, padx=5, pady=2)

        self.elapsed_time_title_label = ttk.Label(stats_grid, text="경과 시간:")
        self.elapsed_time_title_label.grid(row=1, column=6, sticky=tk.W, padx=5, pady=2)
        self.elapsed_time_label = ttk.Label(stats_grid, text="00:00:00", foreground="#1E88E5", font=("맑은 고딕", 10, "bold"))
        self.elapsed_time_label.grid(row=1, column=7, sticky=tk.W, padx=5, pady=2)

        self.sky_stone_title_label = ttk.Label(stats_grid, text="하늘석 사용량:")
        self.sky_stone_title_label.grid(row=1, column=0, sticky=tk.W, padx=5, pady=2)
        self.sky_stone_label = ttk.Label(stats_grid, text="0", foreground="#1E88E5", font=("맑은 고딕", 10, "bold"))
        self.sky_stone_label.grid(row=1, column=1, sticky=tk.W, padx=5, pady=2)

        self.bookmark_efficiency_title_label = ttk.Label(stats_grid, text="성약 획득량/하늘석:")
        self.bookmark_efficiency_title_label.grid(row=1, column=2, sticky=tk.W, padx=5, pady=2)
        self.bookmark_efficiency_label = ttk.Label(stats_grid, text="-", foreground="#1E88E5", font=("맑은 고딕", 10, "bold"))
        self.bookmark_efficiency_label.grid(row=1, column=3, sticky=tk.W, padx=5, pady=2)

        self.mystic_efficiency_title_label = ttk.Label(stats_grid, text="신비 획득량/하늘석:")
        self.mystic_efficiency_title_label.grid(row=1, column=4, sticky=tk.W, padx=5, pady=2)
        self.mystic_efficiency_label = ttk.Label(stats_grid, text="-", foreground="#1E88E5", font=("맑은 고딕", 10, "bold"))
        self.mystic_efficiency_label.grid(row=1, column=5, sticky=tk.W, padx=5, pady=2)

        self.friendship_title_label = ttk.Label(stats_grid, text="우정 포인트:")
        self.friendship_title_label.grid(row=0, column=6, sticky=tk.W, padx=5, pady=2)
        self.friendship_label = ttk.Label(stats_grid, text="0", foreground="#1E88E5", font=("맑은 고딕", 10, "bold"))
        self.friendship_label.grid(row=0, column=7, sticky=tk.W, padx=5, pady=2)

        self.estimated_remaining_title_label = ttk.Label(stats_grid, text="예상 남은 시간:")
        self.estimated_remaining_title_label.grid(row=2, column=0, sticky=tk.W, padx=5, pady=2)
        self.estimated_remaining_label = ttk.Label(stats_grid, text="-", foreground="#1E88E5", font=("맑은 고딕", 10, "bold"))
        self.estimated_remaining_label.grid(row=2, column=1, columnspan=3, sticky=tk.W, padx=5, pady=2)

    def _toggle_log(self):
        self.frame.toggle_log()
        self.expand_log_btn.configure(text=i18n.tr('옵션 다시 보기' if self.frame.expanded else '로그 확대'))

    def _resize_mode_tab(self, _event=None):
        selected = self.mode_notebook.select()
        if selected:
            changed = selected != getattr(self, '_last_mode_tab', None)
            self._last_mode_tab = selected
            tab = self.mode_notebook.nametowidget(selected)
            height = tab.winfo_reqheight()
            if int(self.mode_notebook.cget('height')) != height:
                self.mode_notebook.configure(height=height)
            if hasattr(self, 'frame') and hasattr(self.frame, 'options'):
                self.root.after_idle(self._show_mode_top if changed else self.frame.options._resize)

    def _show_mode_top(self):
        area = self.frame.options
        if area.canvas.winfo_exists():
            area._resize()
            area.canvas.yview_moveto(0)
            area.canvas.xview_moveto(0)

    def _apply_language_feature_support(self, lang=None):
        if lang is None:
            lang = i18n.get_language()
        self._hide_disabled_tab_tooltip()
        tabs_map = [
            (self.shop_tab, "secret_shop"),
            (self.penguin_tab, "penguin"),
            (self.chaos_tab, "dimensional_exploration"),
            (self.event_tab, "event"),
        ]
        first_enabled_tab = None
        selected_tab_id = self.mode_notebook.select()
        selected_still_enabled = True

        for tab_widget, feature_key in tabs_map:
            supported = i18n.is_feature_supported(feature_key, lang)
            target_state = "normal" if supported else "disabled"
            if supported and first_enabled_tab is None:
                first_enabled_tab = tab_widget
            if str(tab_widget) == str(selected_tab_id) and not supported:
                selected_still_enabled = False
            try:
                self.mode_notebook.tab(tab_widget, state=target_state)
            except Exception:
                logger.exception("모드 탭 상태 변경 실패: %s", feature_key)

        if not selected_still_enabled and first_enabled_tab is not None:
            try:
                self.mode_notebook.select(first_enabled_tab)
            except Exception:
                logger.exception("활성 모드 탭 전환 실패")

    def _get_mode_tab_index_at(self, x: int, y: int):
        try:
            raw_index = self.mode_notebook.tk.call(self.mode_notebook._w, "index", f"@{x},{y}")
            if raw_index == "" or raw_index is None:
                return None
            return int(raw_index)
        except Exception:
            return None

    def _on_mode_notebook_motion(self, event):
        tab_index = self._get_mode_tab_index_at(event.x, event.y)
        if tab_index is not None:
            feature_keys = ("secret_shop", "penguin", "dimensional_exploration", "event")
            feature_key = feature_keys[tab_index] if 0 <= tab_index < len(feature_keys) else None
            try:
                state = str(self.mode_notebook.tab(tab_index, "state"))
            except Exception:
                state = "normal"
            tooltip_text = i18n.get_mode_tab_tooltip(feature_key, is_disabled=(state == "disabled"))
            if tooltip_text:
                self._show_disabled_tab_tooltip(
                    event.x_root,
                    event.y_root,
                    tooltip_text,
                )
                return
        self._hide_disabled_tab_tooltip()

    def _on_mode_notebook_leave(self, _event=None):
        self._hide_disabled_tab_tooltip()

    def _show_disabled_tab_tooltip(self, x_root: int, y_root: int, text: str):
        tw = getattr(self, "_tab_tooltip_window", None)
        lbl = getattr(self, "_tab_tooltip_label", None)
        if tw is None or not tw.winfo_exists():
            tw = tk.Toplevel(self.root)
            tw.wm_overrideredirect(True)
            try:
                tw.wm_attributes("-topmost", True)
            except Exception:
                pass
            lbl = tk.Label(
                tw,
                text=text,
                background="#35302c",
                foreground="#ffffff",
                relief="solid",
                borderwidth=1,
                padx=10,
                pady=5,
                font=("맑은 고딕", 9),
            )
            lbl.pack()
            self._tab_tooltip_window = tw
            self._tab_tooltip_label = lbl
        else:
            if lbl is not None and lbl.cget("text") != text:
                lbl.configure(text=text)
        tw.wm_geometry(f"+{x_root + 12}+{y_root + 16}")

    def _hide_disabled_tab_tooltip(self):
        tw = getattr(self, "_tab_tooltip_window", None)
        self._tab_tooltip_window = None
        self._tab_tooltip_label = None
        if tw is not None:
            try:
                if tw.winfo_exists():
                    tw.destroy()
            except Exception:
                pass

    def _apply_session_visual_style(self):
        self.frame.configure(style="App.TFrame")
        self.frame.options.content.configure(style="App.TFrame")
        self.connection_frame.configure(style="Card.TLabelframe")
        self.log_frame.configure(style="Card.TFrame")
        self.scan_btn.configure(style="Accent.TButton")
        self.connect_btn.configure(style="Accent.TButton")
        self.disconnect_btn.configure(style="Secondary.TButton")
        self.clear_log_btn.configure(style="Secondary.TButton")
        self.log_text.configure(
            background="#201a17",
            foreground="#f7f1e8",
            insertbackground="#e0c7a6",
            selectbackground="#87684c",
            selectforeground="#fffaf3",
            borderwidth=0,
            relief=tk.FLAT,
            font=("Consolas", 10),
            padx=12,
            pady=12,
        )
        for tab_id in list(self._built_tabs):
            self._apply_tab_visual_style(tab_id)

    def _apply_tab_visual_style(self, tab_id: str) -> None:
        if tab_id == "shop":
            self.settings_frame.configure(style="Card.TLabelframe")
            self.stats_frame.configure(style="Card.TLabelframe")
            for btn in (self.start_btn, self.resume_btn, self.test_btn):
                btn.configure(style="Accent.TButton")
            for btn in (self.pause_btn, self.stop_btn):
                btn.configure(style="Secondary.TButton")
            for widget in (
                self.total_refresh_label,
                self.mystic_label,
                self.bookmark_label,
                self.elapsed_time_label,
                self.sky_stone_label,
                self.bookmark_efficiency_label,
                self.mystic_efficiency_label,
            ):
                widget.configure(style="StatValue.TLabel")
            self.pause_label.configure(style="StatusMuted.TLabel")
        elif tab_id == "penguin":
            self.penguin_settings_frame.configure(style="Card.TLabelframe")
            self.penguin_stats_frame.configure(style="Card.TLabelframe")
            self.penguin_start_btn.configure(style="Accent.TButton")
            self.penguin_stop_btn.configure(style="Secondary.TButton")
            for widget in (
                self.penguin_cycle_label,
                self.penguin_attempt_label,
                self.penguin_purchase_label,
            ):
                widget.configure(style="StatValue.TLabel")
        elif tab_id == "chaos":
            self.chaos_start_btn.configure(style="Accent.TButton")
            self.chaos_resume_btn.configure(style="Accent.TButton")
            self.chaos_stop_btn.configure(style="Secondary.TButton")
            self.chaos_pause_btn.configure(style="Secondary.TButton")
        elif tab_id == "event":
            self.event_settings_frame.configure(style="Card.TLabelframe")
            self.event_stats_frame.configure(style="Card.TLabelframe")
            self.event_start_btn.configure(style="Accent.TButton")
            self.event_stop_btn.configure(style="Secondary.TButton")
            for widget in (
                self.event_bag_check_label,
                self.event_bag_clear_label,
                self.event_fever_label,
                self.event_rest_skip_label,
                self.event_upgrade_label,
                self.event_challenge_label,
                self.event_next_bag_label,
            ):
                widget.configure(style="StatValue.TLabel")

    def _sync_release_status(self):
        release = getattr(self.app, "release_info", None)
        prerelease = getattr(self.app, "prerelease_info", None)
        failed = self.app.release_check_complete and (
            self.app.release_check_failed or self.app.prerelease_check_failed
        )
        self.release_check_btn.configure(
            text=i18n.tr("다시 확인") if failed else i18n.tr("업데이트 확인"),
            state="disabled" if self.app.release_check_running else "normal",
        )
        if not self.app.release_check_complete:
            self.release_status_label.configure(text=i18n.tr("릴리즈 확인 중..."))
            self.release_link_btn.pack_forget()
            self.prerelease_status_label.pack_forget()
            self.prerelease_link_btn.pack_forget()
            return

        if not release:
            if self.app.release_check_failed:
                status = i18n.tr("업데이트 확인 실패\n현재 버전은 계속 사용할 수 있습니다.")
            elif self.app.prerelease_check_failed:
                status = i18n.tr("정식 버전 최신")
            else:
                status = i18n.tr("최신 버전  v{version}", version=APP_VERSION)
            self.release_status_label.configure(text=status)
            if self.app.release_check_failed:
                self.release_link_btn.configure(text=i18n.tr("최신 버전 다운로드"))
                self.release_link_btn.pack(anchor="e", pady=(8, 0))
            else:
                self.release_link_btn.pack_forget()
        else:
            self.release_status_label.configure(text=i18n.tr("새 버전 {version}", version=release.version))
            self.release_link_btn.configure(text=i18n.tr("업데이트 후 재시작"))
            self.release_link_btn.pack(anchor="e", pady=(8, 0))

        if self.app.prerelease_check_failed and not self.app.release_check_failed:
            self.prerelease_status_label.configure(text=i18n.tr("프리릴리즈 확인 실패"))
            self.prerelease_status_label.pack(anchor="e", pady=(6, 0))
            self.prerelease_link_btn.pack_forget()
        elif prerelease:
            self.prerelease_status_label.configure(
                text=i18n.tr("프리릴리즈 {version}", version=prerelease.version)
            )
            self.prerelease_status_label.pack(anchor="e", pady=(6, 0))
            self.prerelease_link_btn.configure(text=i18n.tr("프리릴리즈 업데이트"))
            self.prerelease_link_btn.pack(anchor="e", pady=(4, 0))
        else:
            self.prerelease_status_label.pack_forget()
            self.prerelease_link_btn.pack_forget()

    def _set_connection_status(self, raw_text: str, foreground: str = None):
        self._conn_status_raw = raw_text
        kwargs = {"text": i18n.tr(raw_text)}
        if foreground is not None:
            kwargs["foreground"] = foreground
        self.connection_status.config(**kwargs)

    def _refresh_stove_combo_labels(self):
        if not hasattr(self, "stove_combo"):
            return
        if not self.scanned_stove_windows:
            vals = self.stove_combo.cget("values")
            if vals:
                self.stove_combo.config(values=[i18n.tr("감지된 에픽세븐 창 없음 (게임을 먼저 실행하세요)")])
                self.stove_combo.current(0)
        else:
            selected = self.stove_combo.current()
            is_en = i18n.get_language() == i18n.LANG_EN
            game_label = "Epic Seven" if is_en else "에픽세븐"
            min_label = " [Minimized]" if is_en else " [최소화됨]"
            options = [
                f"{game_label}{min_label if w.is_minimized else ''} (HWND: 0x{w.hwnd:X}, {w.client_size[0]}x{w.client_size[1]})"
                for w in self.scanned_stove_windows
            ]
            self.stove_combo.config(values=options)
            if 0 <= selected < len(options):
                self.stove_combo.current(selected)
            elif options:
                self.stove_combo.current(0)

    def apply_ui_language(self, _lang=None):
        is_stove = self.backend_type_var.get() == "stove"
        self.connection_frame.config(
            text=i18n.tr("연결 설정 (STOVE PC 클라이언트)" if is_stove else "연결 설정 (ADB)")
        )
        self.backend_label.config(text=i18n.tr("실행 환경:"))
        self.backend_adb_radio.config(text=i18n.tr("앱플레이어 (ADB)"))
        self.backend_stove_radio.config(text=i18n.tr("STOVE PC 클라이언트"))
        self.connect_btn.config(text=i18n.tr("연결"))
        self.disconnect_btn.config(text=i18n.tr("연결 해제"))
        self.connection_status.config(text=i18n.tr(getattr(self, "_conn_status_raw", "● 연결 안됨")))
        self._sync_release_status()

        self.ip_label.config(text=i18n.tr("IP 주소:"))
        self.port_label.config(text=i18n.tr("포트:"))
        self.scan_btn.config(text=i18n.tr("장치 검색"))
        self.device_label.config(text=i18n.tr("장치:"))

        self.stove_label.config(text=i18n.tr("에픽세븐 창:"))
        self.stove_scan_btn.config(text=i18n.tr("창 새로고침"))
        self.stove_resize_btn.config(text=i18n.tr("1280×720으로 맞추기"))
        if "stove_admin_btn" in self.__dict__:
            self.stove_admin_btn.config(text=i18n.tr("⚠️ 관리자 권한으로 재실행"))
        self._refresh_stove_combo_labels()

        self.debug_checkbox.config(text=i18n.tr("디버그 모드 (상세 로그)"))
        self.mumu_checkbox.config(text=i18n.tr(self.input_profile_label_text))

        try:
            self.mode_notebook.tab(self.shop_tab, text=i18n.tr("비밀상점"))
            self.mode_notebook.tab(self.penguin_tab, text=i18n.tr("펭귄"))
            self.mode_notebook.tab(self.chaos_tab, text=i18n.tr("자동 탐사"))
            self.mode_notebook.tab(self.event_tab, text=i18n.tr("이벤트"))
        except Exception:
            pass

        for tab_id in list(self._built_tabs):
            self._apply_tab_ui_language(tab_id)

        self.log_title_label.config(text=i18n.tr("로그"))
        self.clear_log_btn.config(text=i18n.tr("로그 클리어"))
        self.cleanup_btn.config(text=i18n.tr("누적 파일 정리"))
        self.expand_log_btn.config(text=i18n.tr('옵션 다시 보기' if self.frame.expanded else '로그 확대'))

    def _apply_tab_ui_language(self, tab_id: str) -> None:
        if tab_id == "shop":
            self.settings_frame.config(text=i18n.tr("매크로 설정"))
            self.refresh_count_label.config(text=i18n.tr("리프레시 횟수:"))
            self.refresh_count_unit_label.config(text=i18n.tr("회"))
            self.sky_stone_budget_label.config(text=i18n.tr("사용 하늘석:"))
            self.sky_stone_budget_unit_label.config(text=i18n.tr("개"))
            self.natural_refresh_checkbox.config(
                text=i18n.tr("자연 갱신만 구매 (하늘석 0개 / 15분 간격 / 중지까지)")
            )
            self.friendship_point_checkbox.config(text=i18n.tr("우정 포인트 구매"))
            self.shop_sound_checkbox.config(text=i18n.tr("완료 안내음 사용"))
            self.threshold_header_label.config(text=i18n.tr("=== 이미지 매칭 정확도 (70-99) ==="))
            self.mystic_medal_threshold_label.config(text=i18n.tr("신비의 메달:"))
            self.covenant_bookmark_threshold_label.config(text=i18n.tr("성약의 책갈피:"))
            self.friendship_point_threshold_label.config(text=i18n.tr("우정 포인트:"))
            self.purchase_button_threshold_label.config(text=i18n.tr("구입 버튼:"))
            self.buy_button_threshold_label.config(text=i18n.tr("구매 버튼:"))
            self.refresh_button_threshold_label.config(text=i18n.tr("갱신 버튼:"))

            self.macro_select_label.config(text=i18n.tr("매크로:"))
            self.refresh_macro_combo()
            self._update_macro_dependent_controls()
            self.start_btn.config(text=i18n.tr("▶ 시작"))
            self._update_continue_shop_button()
            self.pause_btn.config(text=i18n.tr("⏸ 일시정지"))
            self.resume_btn.config(text=i18n.tr("▶ 재개"))
            self.stop_btn.config(text=i18n.tr("■ 중지"))
            self.test_btn.config(text=i18n.tr("💡 이미지 테스트"))
            if self.pause_label.cget("text"):
                self.pause_label.config(text=i18n.tr("⏸️  일시정지 중"))

            self.stats_frame.config(text=i18n.tr("통계"))
            self.total_refresh_title_label.config(text=i18n.tr("진행 완료:"))
            self.mystic_title_label.config(text=i18n.tr("신비의 메달:"))
            self.bookmark_title_label.config(text=i18n.tr("성약의 책갈피:"))
            self.friendship_title_label.config(text=i18n.tr("우정 포인트:"))
            self.elapsed_time_title_label.config(text=i18n.tr("경과 시간:"))
            self.sky_stone_title_label.config(text=i18n.tr("하늘석 사용량:"))
            self.bookmark_efficiency_title_label.config(text=i18n.tr("성약 획득량/하늘석:"))
            self.mystic_efficiency_title_label.config(text=i18n.tr("신비 획득량/하늘석:"))
            self.estimated_remaining_title_label.config(text=i18n.tr("예상 남은 시간:"))
            if self._last_stats is not None:
                self._update_stats(self._last_stats)
        elif tab_id == "penguin":
            self.penguin_settings_frame.config(text=i18n.tr("펭귄 구매 설정"))
            self.penguin_cycle_title_label.config(text=i18n.tr("구매 사이클 횟수:"))
            self.penguin_cycle_unit_label.config(text=i18n.tr("회"))
            self.penguin_sound_checkbox.config(text=i18n.tr("완료 안내음 사용"))
            self.penguin_start_btn.config(text=i18n.tr("펭귄런 시작"))
            self.penguin_stop_btn.config(text=i18n.tr("펭귄런 중지"))
            self.penguin_stats_frame.config(text=i18n.tr("펭귄 통계"))
            self.penguin_completed_title_label.config(text=i18n.tr("완료 사이클:"))
            self.penguin_attempt_title_label.config(text=i18n.tr("구매 시도:"))
            self.penguin_purchase_title_label.config(text=i18n.tr("구매 완료:"))
        elif tab_id == "chaos":
            self._apply_chaos_ui_language()
        elif tab_id == "event":
            self.event_settings_frame.config(text=i18n.tr("이벤트 설정 (아르티나 키우기)"))
            self.event_interval_title_label.config(text=i18n.tr("가방 확인 주기:"))
            self.event_interval_unit_label.config(text=i18n.tr("분"))
            self.event_auto_fever_checkbox.config(text=i18n.tr("피버 버튼 자동 사용 (휴식 중 자동 대기)"))
            self.event_auto_upgrade_checkbox.config(text=i18n.tr("자동 업그레이드 (가능 시 왼쪽부터 진행)"))
            self.event_upgrade_retry_title_label.config(text=i18n.tr("업그레이드 재시도 판매 횟수:"))
            self.event_upgrade_retry_unit_label.config(text=i18n.tr("회 (0 입력 시 재시도 안 함)"))
            self.event_auto_challenge_checkbox.config(text=i18n.tr("자동 도전하기 (초록불 4개 시 진입)"))
            self.event_challenge_retry_title_label.config(text=i18n.tr("도전 재시도 업그레이드 사이클:"))
            self.event_challenge_retry_unit_label.config(text=i18n.tr("사이클 (0 입력 시 재도전 안 함)"))
            self.event_guide_label.config(
                text=i18n.tr("가방 가득 참이 감지되면 주기 전이라도 즉시 판매하며, 업그레이드 중단 후 지정한 일괄 판매 횟수만큼 판매하면 다시 확인합니다. (0회 설정 시 재시도 안 함)")
            )
            self.event_sound_checkbox.config(text=i18n.tr("완료 안내음 사용"))
            self.event_start_btn.config(text=i18n.tr("이벤트 시작"))
            self.event_stop_btn.config(text=i18n.tr("이벤트 중지"))
            self.event_status_label.config(text=i18n.tr(getattr(self, "_event_status_raw", "대기 중")))
            self.event_stats_frame.config(text=i18n.tr("이벤트 통계"))
            self.event_bag_check_title_label.config(text=i18n.tr("가방 확인:"))
            self.event_bag_clear_title_label.config(text=i18n.tr("일괄 판매:"))
            self.event_fever_title_label.config(text=i18n.tr("피버 발동:"))
            self.event_rest_skip_title_label.config(text=i18n.tr("휴식 대기:"))
            self.event_upgrade_title_label.config(text=i18n.tr("업그레이드:"))
            self.event_challenge_title_label.config(text=i18n.tr("도전하기:"))
            self.event_next_bag_title_label.config(text=i18n.tr("다음 가방 확인:"))

    def _open_release_page(self):
        if self.app.release_check_failed:
            try:
                if webbrowser.open(DEFAULT_RELEASES_PAGE_URL):
                    return
            except Exception as exc:
                logger.warning("GitHub 페이지를 열지 못했습니다: %s", exc)
            messagebox.showerror(i18n.tr("GitHub 페이지 열기 실패"), DEFAULT_RELEASES_PAGE_URL)
            return
        self.app._request_app_update(getattr(self.app, "release_info", None))

    def _open_prerelease_page(self):
        self.app._request_app_update(getattr(self.app, "prerelease_info", None))

    def add_log_handler(self):
        if self._log_handler_attached:
            return
        text_handler = TextHandler(self.log_text, self.name)
        text_handler.addFilter(SessionContextFilter())
        text_handler.setFormatter(logging.Formatter("%(asctime)s - [%(session_name)s] - %(levelname)s - %(message)s"))
        logging.getLogger().addHandler(text_handler)
        self._log_handler_attached = True

    def _clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state="disabled")


    def _create_penguin_widgets(self):
        self.penguin_settings_frame = ttk.LabelFrame(self.penguin_tab, text="펭귄 구매 설정", padding=10)
        self.penguin_settings_frame.pack(fill=tk.X, padx=10, pady=5)

        self.penguin_cycle_title_label = ttk.Label(self.penguin_settings_frame, text="구매 사이클 횟수:")
        self.penguin_cycle_title_label.grid(row=0, column=0, sticky=tk.W, padx=5, pady=5)
        penguin_cycle_frame = ttk.Frame(self.penguin_settings_frame, style="CardInner.TFrame")
        penguin_cycle_frame.grid(row=0, column=1, sticky=tk.W, padx=5, pady=5)
        self.penguin_cycle_entry = ttk.Entry(penguin_cycle_frame, width=10)
        self.penguin_cycle_entry.insert(0, "10")
        self.penguin_cycle_entry.pack(side=tk.LEFT)
        self.penguin_cycle_unit_label = ttk.Label(penguin_cycle_frame, text="회")
        self.penguin_cycle_unit_label.pack(side=tk.LEFT, padx=(4, 0))

        self.penguin_sound_var = tk.BooleanVar(value=True)
        self.penguin_sound_checkbox = ttk.Checkbutton(
            self.penguin_settings_frame,
            text="완료 안내음 사용",
            variable=self.penguin_sound_var,
        )
        self.penguin_sound_checkbox.grid(row=1, column=0, columnspan=2, sticky=tk.W, padx=5, pady=4)

        penguin_control_frame = ttk.Frame(self.penguin_tab, style="CardInner.TFrame", padding=10)
        penguin_control_frame.pack(fill=tk.X, padx=10, pady=5)
        self.penguin_start_btn = ttk.Button(
            penguin_control_frame,
            text="펭귄런 시작",
            command=self._start_penguin_bot,
            state=tk.DISABLED,
        )
        self.penguin_start_btn.pack(side=tk.LEFT, padx=5)
        self.penguin_stop_btn = ttk.Button(
            penguin_control_frame,
            text="펭귄런 중지",
            command=self._stop_bot,
            state=tk.DISABLED,
        )
        self.penguin_stop_btn.pack(side=tk.LEFT, padx=5)

        self.penguin_stats_frame = ttk.LabelFrame(self.penguin_tab, text="펭귄 통계", padding=10)
        self.penguin_stats_frame.pack(fill=tk.X, padx=10, pady=5)
        stats_grid = ttk.Frame(self.penguin_stats_frame, style="CardInner.TFrame")
        stats_grid.pack(fill=tk.X)

        self.penguin_completed_title_label = ttk.Label(stats_grid, text="완료 사이클:")
        self.penguin_completed_title_label.grid(row=0, column=0, sticky=tk.W, padx=5, pady=2)
        self.penguin_cycle_label = ttk.Label(stats_grid, text="0", foreground="#1E88E5", font=("맑은 고딕", 10, "bold"))
        self.penguin_cycle_label.grid(row=0, column=1, sticky=tk.W, padx=5, pady=2)

        self.penguin_attempt_title_label = ttk.Label(stats_grid, text="구매 시도:")
        self.penguin_attempt_title_label.grid(row=0, column=2, sticky=tk.W, padx=5, pady=2)
        self.penguin_attempt_label = ttk.Label(stats_grid, text="0", foreground="#1E88E5", font=("맑은 고딕", 10, "bold"))
        self.penguin_attempt_label.grid(row=0, column=3, sticky=tk.W, padx=5, pady=2)

        self.penguin_purchase_title_label = ttk.Label(stats_grid, text="구매 완료:")
        self.penguin_purchase_title_label.grid(row=0, column=4, sticky=tk.W, padx=5, pady=2)
        self.penguin_purchase_label = ttk.Label(stats_grid, text="0", foreground="#1E88E5", font=("맑은 고딕", 10, "bold"))
        self.penguin_purchase_label.grid(row=0, column=5, sticky=tk.W, padx=5, pady=2)

    def _check_chaos_hero_cost_warning(self):
        if not hasattr(self, "chaos_cost_warning_label") or not hasattr(self, "chaos_hero_combos"):
            return
        high_cost_selected = []
        catalog = getattr(self, "chaos_layout", None) or RecruitmentObserver.load_config(get_resource_root())
        for class_id, combo in self.chaos_hero_combos.items():
            idx = combo.current()
            if idx >= 0 and idx < len(self.chaos_hero_choices[class_id]):
                hero_id = self.chaos_hero_choices[class_id][idx]
                hero_info = catalog.get("heroes", {}).get(hero_id, {})
                if hero_info.get("cost") == "high" or hero_id in ("lisette", "rhianna_luciella"):
                    high_cost_selected.append(i18n.tr(hero_info.get("name", hero_id)))
        if high_cost_selected:
            names = ", ".join(high_cost_selected)
            self.chaos_cost_warning_label.config(
                text=i18n.tr("⚠️ 고코스트 영웅 선택됨 ({names}): 스킬트리가 부족하면 코스트 초과로 대체 영웅이 영입될 수 있습니다.", names=names)
            )
        else:
            self.chaos_cost_warning_label.config(text="")

    def _on_chaos_rank_priority_changed(self, changed_class_id):
        if not hasattr(self, "chaos_rank_priority_combos"):
            return
        combo = self.chaos_rank_priority_combos.get(changed_class_id)
        if not combo:
            return
        new_val = selected_priority(combo)
        if new_val == 1:
            existing_first = None
            for class_id, p_combo in self.chaos_rank_priority_combos.items():
                if class_id != changed_class_id and selected_priority(p_combo) == 1:
                    existing_first = class_id
                    break

            if existing_first:
                taken = {
                    selected_priority(p_combo)
                    for class_id, p_combo in self.chaos_rank_priority_combos.items()
                    if class_id != existing_first
                }
                for candidate in (1, 2, 3, 4):
                    if candidate not in taken:
                        self.chaos_rank_priority_combos[existing_first].current(priority_index(candidate))
                        break

    def _create_chaos_widgets(self):
        self.chaos_i18n_widgets = []

        def localized(factory, parent, text, **options):
            widget = factory(parent, text=i18n.tr(text), **options)
            self.chaos_i18n_widgets.append((widget, text))
            return widget

        settings = localized(ttk.LabelFrame, self.chaos_tab, "영웅 영입", style="Card.TLabelframe", padding=12)
        settings.pack(fill=tk.X, padx=10, pady=5)
        catalog = RecruitmentObserver.load_config(get_resource_root())
        self.chaos_layout = catalog
        self.chaos_hero_combos = {}
        self.chaos_hero_choices = {}
        self.chaos_rank_priority_combos = {}
        for index, class_id in enumerate(catalog["class_order"]):
            row, col_idx = divmod(index, 2)
            base_col = col_idx * 4
            role = catalog["classes"][class_id]
            choices = [(key, hero) for key, hero in catalog["heroes"].items() if hero["class"] == class_id]
            self.chaos_hero_choices[class_id] = [key for key, hero in choices]
            localized(ttk.Label, settings, role["label"] + ":").grid(row=row, column=base_col, sticky=tk.W, padx=(10 if col_idx > 0 else 5, 2), pady=5)
            combo = ttk.Combobox(settings, values=[self._chaos_hero_label(hero) for key, hero in choices], state="readonly", width=18)
            default_hero = "savior_adin" if class_id == "thief" and "savior_adin" in self.chaos_hero_choices[class_id] else role["default_hero"]
            combo.current(self.chaos_hero_choices[class_id].index(default_hero))
            combo.grid(row=row, column=base_col + 1, sticky=tk.W, padx=2, pady=5)
            self.chaos_hero_combos[class_id] = combo

            localized(ttk.Label, settings, "랭크업:").grid(row=row, column=base_col + 2, sticky=tk.W, padx=(6, 2), pady=5)
            p_combo = ttk.Combobox(settings, values=self._chaos_priority_labels(), state="readonly", width=6)
            p_combo.current(priority_index(DEFAULT_PRIORITIES.get(class_id)))
            p_combo.grid(row=row, column=base_col + 3, sticky=tk.W, padx=(2, 5), pady=5)
            self.chaos_rank_priority_combos[class_id] = p_combo

        options_row = ttk.Frame(settings, style="CardInner.TFrame")
        options_row.grid(row=2, column=0, columnspan=8, sticky=tk.W, padx=5, pady=(4, 2))
        self.chaos_cost_fallback = tk.BooleanVar(value=True)
        localized(ttk.Checkbutton, options_row, "코스트 초과 시 대체 영웅 자동 영입", variable=self.chaos_cost_fallback,
                        command=self._save_chaos_preset).pack(side=tk.LEFT)
        self.chaos_cost_warning_label = ttk.Label(options_row, text="", wraplength=480, foreground="#d97706", font=("맑은 고딕", 9))
        self.chaos_cost_warning_label.pack(side=tk.LEFT, padx=10)

        for combo in self.chaos_hero_combos.values():
            combo.bind("<<ComboboxSelected>>", lambda e: self._check_chaos_hero_cost_warning())
        self._check_chaos_hero_cost_warning()

        for class_id, p_combo in self.chaos_rank_priority_combos.items():
            p_combo.bind("<<ComboboxSelected>>", lambda e, cid=class_id: self._on_chaos_rank_priority_changed(cid))

        localized(ttk.Label,
            settings,
            "탐사 초기 화면 또는 노드 지도에서 시작하세요.\n"
                 "현재 설정된 난이도를 사용합니다.",
            justify=tk.LEFT,
        ).grid(row=3, column=0, columnspan=8, sticky=tk.W, padx=5, pady=(4, 10))
        self.chaos_sound_var = tk.BooleanVar(value=True)
        localized(
            ttk.Checkbutton,
            settings,
            "완료 안내음 사용",
            variable=self.chaos_sound_var,
        ).grid(row=4, column=0, columnspan=8, sticky=tk.W, padx=5, pady=(0, 4))
        event_settings = localized(ttk.LabelFrame, self.chaos_tab, "미등록 이벤트 처리", padding=10)
        event_settings.pack(fill=tk.X,padx=10,pady=5)
        self.chaos_event_mode = tk.StringVar(value="random")
        self.chaos_save_unknown = tk.BooleanVar(value=False)
        self.chaos_buy_future_investment = tk.BooleanVar(value=True)
        self.chaos_event_controls = [
            localized(ttk.Radiobutton, event_settings, "무작위 선택 (선택지 내용 미판독)",variable=self.chaos_event_mode,value="random"),
            localized(ttk.Checkbutton, event_settings, "미확인 이벤트 저장(제보용)",variable=self.chaos_save_unknown),
        ]
        for control in self.chaos_event_controls:
            control.pack(anchor=tk.W)
        shop_settings = localized(ttk.LabelFrame, self.chaos_tab, "상점", padding=10)
        shop_settings.pack(fill=tk.X,padx=10,pady=5)
        shop_buy = localized(ttk.Checkbutton, shop_settings, "미래 투자만 구매 (상점마다 1회)", variable=self.chaos_buy_future_investment)
        shop_buy.pack(anchor=tk.W)
        self.chaos_event_controls.append(shop_buy)
        localized(ttk.Label, event_settings, "등록된 이벤트는 기존 규칙 우선. 저장은 기본 꺼짐이며 자동 전송하지 않습니다.").pack(anchor=tk.W)
        controls = ttk.Frame(self.chaos_tab, style="CardInner.TFrame", padding=10)
        controls.pack(fill=tk.X, padx=10, pady=5)
        self.chaos_start_btn = localized(ttk.Button, controls, "자동 탐사 시작", command=self._start_chaos_bot, state=tk.DISABLED)
        self.chaos_start_btn.pack(side=tk.LEFT, padx=5)
        self.chaos_stop_btn = localized(ttk.Button, controls, "중지", command=self._stop_bot, state=tk.DISABLED)
        self.chaos_stop_btn.pack(side=tk.LEFT, padx=5)
        localized(ttk.Label, controls, "목표 완주:").pack(side=tk.LEFT, padx=(15, 2))
        self.chaos_target_clears_entry = ttk.Entry(controls, width=5)
        self.chaos_target_clears_entry.insert(0, "1")
        self.chaos_target_clears_entry.pack(side=tk.LEFT, padx=2)
        localized(ttk.Label, controls, "회").pack(side=tk.LEFT, padx=(2, 10))
        self.chaos_status_label = ttk.Label(controls, text=i18n.tr("대기 중"), wraplength=520)
        self.chaos_status_label.pack(side=tk.LEFT, padx=5)
        pause_controls = ttk.Frame(self.chaos_tab, style="CardInner.TFrame", padding=10)
        pause_controls.pack(fill=tk.X, padx=10, pady=(0, 5))
        self.chaos_pause_btn = localized(ttk.Button, pause_controls, "⏸ 일시정지", command=self._pause_bot, state=tk.DISABLED)
        self.chaos_pause_btn.pack(side=tk.LEFT, padx=5)
        self.chaos_resume_btn = localized(ttk.Button, pause_controls, "▶ 재개", command=self._resume_bot, state=tk.DISABLED)
        self.chaos_resume_btn.pack(side=tk.LEFT, padx=5)
        localized(ttk.Label, pause_controls, "일시 정지 완료를 확인한 뒤 다른 작업을 하세요. 탐사 화면으로 돌아온 뒤 재개하세요.", wraplength=620).pack(side=tk.LEFT, padx=8)
        self._restore_chaos_preset()
        self._apply_chaos_ui_language()
        for combo in (*self.chaos_hero_combos.values(), *self.chaos_rank_priority_combos.values()):
            combo.bind('<<ComboboxSelected>>', lambda event: self._save_chaos_preset(), add='+')

    @staticmethod
    def _chaos_priority_labels():
        return [i18n.tr("제외") if value is None else i18n.tr("{rank}순위", rank=value)
                for value in RANK_PRIORITIES]

    @staticmethod
    def _chaos_hero_label(hero):
        elements = {"dark": "암속성", "light": "광속성", "forest": "자연속성", "fire": "화염속성", "ice": "냉기속성"}
        return i18n.tr(hero['name']) + " · " + i18n.tr(elements[hero['element']])

    def _apply_chaos_ui_language(self):
        if not hasattr(self, 'chaos_i18n_widgets'):
            return
        for widget, key in self.chaos_i18n_widgets:
            widget.config(text=i18n.tr(key))
        english = i18n.get_language() == i18n.LANG_EN
        for role, combo in self.chaos_hero_combos.items():
            index = combo.current()
            combo.config(values=[self._chaos_hero_label(self.chaos_layout['heroes'][hero_id])
                                 for hero_id in self.chaos_hero_choices[role]], width=32 if english else 18)
            if index >= 0:
                combo.current(index)
        for combo in self.chaos_rank_priority_combos.values():
            index = combo.current()
            combo.config(values=self._chaos_priority_labels(), width=10 if english else 6)
            if index >= 0:
                combo.current(index)
        self._check_chaos_hero_cost_warning()
        if getattr(self, '_last_chaos_stats', None) is not None:
            self._update_chaos_stats(self._last_chaos_stats)
        else:
            self.chaos_status_label.config(text=i18n.tr(getattr(self, '_chaos_status_raw', '대기 중')))

    @staticmethod
    def _chaos_preset_path():
        base = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData/Local')
        return base / 'SecretShopBot-E7' / 'exploration-presets.json'

    def _restore_chaos_preset(self):
        try:
            path = self._chaos_preset_path()
            if not path.exists():
                return
            saved = json.loads(path.read_text(encoding='utf-8'))['sessions'].get(self.session_id, {})
            for role, combo in self.chaos_hero_combos.items():
                hero = saved.get('heroes', {}).get(role)
                choices = self.chaos_hero_choices[role]
                if hero in choices:
                    combo.current(choices.index(hero))
            for role, combo in self.chaos_rank_priority_combos.items():
                priorities = saved.get('rank_priorities', {})
                if role in priorities:
                    try:
                        combo.current(priority_index(priorities[role]))
                    except ValueError:
                        pass
            fallback = saved.get('auto_fallback')
            if isinstance(fallback, bool):
                self.chaos_cost_fallback.set(fallback)
            self._check_chaos_hero_cost_warning()
        except Exception:
            logger.exception('탐사 영웅 프리셋 복원 실패 — 기본 설정을 사용합니다.')

    def _save_chaos_preset(self):
        temporary = None
        try:
            path = self._chaos_preset_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
                if not isinstance(data, dict) or not isinstance(data.get('sessions'), dict):
                    data = {'sessions': {}}
            except (FileNotFoundError, ValueError):
                data = {'sessions': {}}
            data['sessions'][self.session_id] = {
                'heroes': {role: self.chaos_hero_choices[role][combo.current()]
                           for role, combo in self.chaos_hero_combos.items()
                           if 0 <= combo.current() < len(self.chaos_hero_choices[role])},
                'rank_priorities': {role: selected_priority(combo) for role, combo in self.chaos_rank_priority_combos.items()},
                'auto_fallback': self.chaos_cost_fallback.get(),
            }
            fd, temporary = tempfile.mkstemp(dir=path.parent, suffix='.tmp')
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
            os.replace(temporary, path)
        except Exception:
            logger.exception('탐사 영웅 프리셋 저장 실패')
        finally:
            if temporary and Path(temporary).exists():
                try:
                    Path(temporary).unlink()
                except OSError:
                    logger.warning('탐사 프리셋 임시 파일 정리 실패: %s', temporary)

    def _create_event_widgets(self):
        self.event_settings_frame = ttk.LabelFrame(self.event_tab, text="이벤트 설정 (아르티나 키우기)", padding=10)
        self.event_settings_frame.pack(fill=tk.X, padx=10, pady=5)

        self.event_interval_title_label = ttk.Label(self.event_settings_frame, text="가방 확인 주기:")
        self.event_interval_title_label.grid(row=0, column=0, sticky=tk.W, padx=5, pady=5)
        interval_frame = ttk.Frame(self.event_settings_frame, style="CardInner.TFrame")
        interval_frame.grid(row=0, column=1, sticky=tk.W, padx=5, pady=5)
        self.event_bag_interval_entry = ttk.Entry(interval_frame, width=6)
        self.event_bag_interval_entry.insert(0, "5")
        self.event_bag_interval_entry.pack(side=tk.LEFT)
        self.event_interval_unit_label = ttk.Label(interval_frame, text="분")
        self.event_interval_unit_label.pack(side=tk.LEFT, padx=(4, 0))

        self.event_auto_fever_var = tk.BooleanVar(value=True)
        self.event_auto_fever_checkbox = ttk.Checkbutton(
            self.event_settings_frame,
            text="피버 버튼 자동 사용 (휴식 중 자동 대기)",
            variable=self.event_auto_fever_var,
        )
        self.event_auto_fever_checkbox.grid(row=1, column=0, columnspan=2, sticky=tk.W, padx=5, pady=4)

        self.event_auto_upgrade_var = tk.BooleanVar(value=True)
        self.event_auto_upgrade_checkbox = ttk.Checkbutton(
            self.event_settings_frame,
            text="자동 업그레이드 (가능 시 왼쪽부터 진행)",
            variable=self.event_auto_upgrade_var,
            command=self._update_event_upgrade_controls,
        )
        self.event_auto_upgrade_checkbox.grid(row=2, column=0, columnspan=2, sticky=tk.W, padx=5, pady=4)

        self.event_upgrade_retry_title_label = ttk.Label(self.event_settings_frame, text="업그레이드 재시도 판매 횟수:")
        self.event_upgrade_retry_title_label.grid(row=3, column=0, sticky=tk.W, padx=5, pady=5)
        retry_frame = ttk.Frame(self.event_settings_frame, style="CardInner.TFrame")
        retry_frame.grid(row=3, column=1, sticky=tk.W, padx=5, pady=5)
        self.event_upgrade_retry_entry = ttk.Entry(retry_frame, width=6)
        self.event_upgrade_retry_entry.insert(0, "3")
        self.event_upgrade_retry_entry.pack(side=tk.LEFT)
        self.event_upgrade_retry_unit_label = ttk.Label(retry_frame, text="회 (0 입력 시 재시도 안 함)")
        self.event_upgrade_retry_unit_label.pack(side=tk.LEFT, padx=(4, 0))

        self.event_auto_challenge_var = tk.BooleanVar(value=True)
        self.event_auto_challenge_checkbox = ttk.Checkbutton(
            self.event_settings_frame,
            text="자동 도전하기 (초록불 4개 시 진입)",
            variable=self.event_auto_challenge_var,
            command=self._update_event_challenge_controls,
        )
        self.event_auto_challenge_checkbox.grid(row=4, column=0, columnspan=2, sticky=tk.W, padx=5, pady=4)

        self.event_challenge_retry_title_label = ttk.Label(self.event_settings_frame, text="도전 재시도 업그레이드 사이클:")
        self.event_challenge_retry_title_label.grid(row=5, column=0, sticky=tk.W, padx=5, pady=5)
        challenge_retry_frame = ttk.Frame(self.event_settings_frame, style="CardInner.TFrame")
        challenge_retry_frame.grid(row=5, column=1, sticky=tk.W, padx=5, pady=5)
        self.event_challenge_retry_entry = ttk.Entry(challenge_retry_frame, width=6)
        self.event_challenge_retry_entry.insert(0, "1")
        self.event_challenge_retry_entry.pack(side=tk.LEFT)
        self.event_challenge_retry_unit_label = ttk.Label(challenge_retry_frame, text="사이클 (0 입력 시 재도전 안 함)")
        self.event_challenge_retry_unit_label.pack(side=tk.LEFT, padx=(4, 0))

        self.event_guide_label = ttk.Label(
            self.event_settings_frame,
            text="가방 가득 참이 감지되면 주기 전이라도 즉시 판매하며, 업그레이드 중단 후 지정한 일괄 판매 횟수만큼 판매하면 다시 확인합니다. (0회 설정 시 재시도 안 함)",
            wraplength=540,
        )
        self.event_guide_label.grid(row=6, column=0, columnspan=2, sticky=tk.W, padx=5, pady=(4, 2))
        self.event_sound_var = tk.BooleanVar(value=True)
        self.event_sound_checkbox = ttk.Checkbutton(
            self.event_settings_frame,
            text="완료 안내음 사용",
            variable=self.event_sound_var,
        )
        self.event_sound_checkbox.grid(row=7, column=0, columnspan=2, sticky=tk.W, padx=5, pady=4)
        self._update_event_upgrade_controls()
        self._update_event_challenge_controls()

        event_control_frame = ttk.Frame(self.event_tab, style="CardInner.TFrame", padding=10)
        event_control_frame.pack(fill=tk.X, padx=10, pady=5)
        self.event_start_btn = ttk.Button(
            event_control_frame,
            text="이벤트 시작",
            command=self._start_event_bot,
            state=tk.DISABLED,
        )
        self.event_start_btn.pack(side=tk.LEFT, padx=5)
        self.event_stop_btn = ttk.Button(
            event_control_frame,
            text="이벤트 중지",
            command=self._stop_bot,
            state=tk.DISABLED,
        )
        self.event_stop_btn.pack(side=tk.LEFT, padx=5)
        self._event_status_raw = "대기 중"
        self.event_status_label = ttk.Label(event_control_frame, text=i18n.tr(self._event_status_raw), wraplength=420)
        self.event_status_label.pack(side=tk.LEFT, padx=10)

        self.event_stats_frame = ttk.LabelFrame(self.event_tab, text="이벤트 통계", padding=10)
        self.event_stats_frame.pack(fill=tk.X, padx=10, pady=5)
        stats_grid = ttk.Frame(self.event_stats_frame, style="CardInner.TFrame")
        stats_grid.pack(fill=tk.X)

        self.event_bag_check_title_label = ttk.Label(stats_grid, text="가방 확인:")
        self.event_bag_check_title_label.grid(row=0, column=0, sticky=tk.W, padx=5, pady=2)
        self.event_bag_check_label = ttk.Label(stats_grid, text="0", font=("맑은 고딕", 10, "bold"))
        self.event_bag_check_label.grid(row=0, column=1, sticky=tk.W, padx=5, pady=2)

        self.event_bag_clear_title_label = ttk.Label(stats_grid, text="일괄 판매:")
        self.event_bag_clear_title_label.grid(row=0, column=2, sticky=tk.W, padx=5, pady=2)
        self.event_bag_clear_label = ttk.Label(stats_grid, text="0", font=("맑은 고딕", 10, "bold"))
        self.event_bag_clear_label.grid(row=0, column=3, sticky=tk.W, padx=5, pady=2)

        self.event_fever_title_label = ttk.Label(stats_grid, text="피버 발동:")
        self.event_fever_title_label.grid(row=0, column=4, sticky=tk.W, padx=5, pady=2)
        self.event_fever_label = ttk.Label(stats_grid, text="0", font=("맑은 고딕", 10, "bold"))
        self.event_fever_label.grid(row=0, column=5, sticky=tk.W, padx=5, pady=2)

        self.event_rest_skip_title_label = ttk.Label(stats_grid, text="휴식 대기:")
        self.event_rest_skip_title_label.grid(row=1, column=0, sticky=tk.W, padx=5, pady=2)
        self.event_rest_skip_label = ttk.Label(stats_grid, text="0", font=("맑은 고딕", 10, "bold"))
        self.event_rest_skip_label.grid(row=1, column=1, sticky=tk.W, padx=5, pady=2)

        self.event_upgrade_title_label = ttk.Label(stats_grid, text="업그레이드:")
        self.event_upgrade_title_label.grid(row=1, column=2, sticky=tk.W, padx=5, pady=2)
        self.event_upgrade_label = ttk.Label(stats_grid, text="0", font=("맑은 고딕", 10, "bold"))
        self.event_upgrade_label.grid(row=1, column=3, sticky=tk.W, padx=5, pady=2)

        self.event_next_bag_title_label = ttk.Label(stats_grid, text="다음 가방 확인:")
        self.event_next_bag_title_label.grid(row=1, column=4, sticky=tk.W, padx=5, pady=2)
        self.event_next_bag_label = ttk.Label(stats_grid, text="-", font=("맑은 고딕", 10, "bold"))
        self.event_next_bag_label.grid(row=1, column=5, sticky=tk.W, padx=5, pady=2)

        self.event_challenge_title_label = ttk.Label(stats_grid, text="도전하기:")
        self.event_challenge_title_label.grid(row=2, column=0, sticky=tk.W, padx=5, pady=2)
        self.event_challenge_label = ttk.Label(stats_grid, text="0", font=("맑은 고딕", 10, "bold"))
        self.event_challenge_label.grid(row=2, column=1, sticky=tk.W, padx=5, pady=2)


    def refresh_macro_combo(self):
        labels = [i18n.tr(macro.get("name", macro.get("id", "macro"))) for macro in self.app.macro_definitions]
        self.macro_combo["values"] = labels
        selected_index = 0
        for index, macro in enumerate(self.app.macro_definitions):
            if macro.get("id") == self.selected_macro_id:
                selected_index = index
                break
        if labels:
            self.macro_combo.current(selected_index)
        self._update_macro_dependent_controls()

    def apply_settings_update(self, config):
        self._pending_remote_config = config
        if not getattr(self, "_ui_initialized", False):
            return
        self.apply_remote_gui(config.get("gui", {}))
        if "shop" in getattr(self, "_built_tabs", ()):
            self._apply_shop_remote_config(config)

    def _apply_shop_remote_config(self, config):
        self.refresh_macro_combo()
        if self.is_running:
            return

        defaults = config.get("defaults", {})
        thresholds = config.get("thresholds", {})
        if "refresh_count" in defaults:
            self._replace_entry(self.refresh_count_entry, defaults["refresh_count"])
        if "purchase_verification_count" in defaults:
            self._replace_entry(self.buy_count_entry, defaults["purchase_verification_count"])

        threshold_entries = {
            "mystic_medal": self.mystic_medal_threshold,
            "covenant_bookmark": self.covenant_bookmark_threshold,
            "friendship_point": self.friendship_point_threshold,
            "purchase_button": self.purchase_button_threshold,
            "buy_button": self.buy_button_threshold,
            "refresh_button": self.refresh_button_threshold,
        }
        for key, entry in threshold_entries.items():
            if key in thresholds:
                self._replace_entry(entry, thresholds[key])
        if hasattr(self, "_restore_session_settings"):
            self._restore_session_settings(shop_only=True)

    def apply_remote_gui(self, gui_config):
        if not isinstance(gui_config, dict) or not getattr(self, "_ui_initialized", False):
            return

        sections = gui_config.get("sections", {})
        if "connection" in sections:
            self.connection_frame.config(text=sections["connection"])
        if "log" in sections:
            self.log_title_label.config(text=sections["log"])

        labels = gui_config.get("labels", {})
        header_label_widgets = {
            "ip": self.ip_label,
            "port": self.port_label,
            "device": self.device_label,
        }
        for key, widget in header_label_widgets.items():
            if key in labels:
                widget.config(text=labels[key])
        if "debug_mode" in labels:
            self.debug_checkbox.config(text=labels["debug_mode"])
        if "mumu_compatibility" in labels:
            self.input_profile_label_text = labels["mumu_compatibility"]
            self.mumu_checkbox.config(text=self.input_profile_label_text)

        buttons = gui_config.get("buttons", {})
        header_button_widgets = {
            "scan": self.scan_btn,
            "connect": self.connect_btn,
            "disconnect": self.disconnect_btn,
        }
        for key, widget in header_button_widgets.items():
            if key in buttons:
                widget.config(text=buttons[key])

        if "shop" in self._built_tabs:
            for key, widget in {"settings": self.settings_frame, "stats": self.stats_frame}.items():
                if key in sections:
                    widget.config(text=sections[key])

            shop_label_widgets = {
                "macro": self.macro_select_label,
                "refresh_count": self.refresh_count_label,
                "refresh_count_unit": self.refresh_count_unit_label,
                "sky_stone_budget": self.sky_stone_budget_label,
                "sky_stone_budget_unit": self.sky_stone_budget_unit_label,
                "purchase_verification_count": self.buy_count_label,
                "purchase_verification_count_unit": self.buy_count_unit_label,
                "threshold_header": self.threshold_header_label,
                "mystic_medal": self.mystic_medal_threshold_label,
                "covenant_bookmark": self.covenant_bookmark_threshold_label,
                "friendship_point": self.friendship_point_threshold_label,
                "purchase_button": self.purchase_button_threshold_label,
                "buy_button": self.buy_button_threshold_label,
                "refresh_button": self.refresh_button_threshold_label,
            }
            for key, widget in shop_label_widgets.items():
                if key in labels:
                    text = labels[key]
                    if key == "purchase_verification_count" and text == "구매 완료 검증 횟수:":
                        text = "구매 완료 확인 최대 횟수:"
                    widget.config(text=text)
            if "buy_friendship_point" in labels:
                self.friendship_point_checkbox.config(text=labels["buy_friendship_point"])
            self.buy_count_default_label_text = self.buy_count_label.cget("text")
            self.buy_count_default_unit_text = self.buy_count_unit_label.cget("text")
            self._update_macro_dependent_controls()

            shop_button_widgets = {
                "start": self.start_btn,
                "pause": self.pause_btn,
                "resume": self.resume_btn,
                "stop": self.stop_btn,
                "image_test": self.test_btn,
            }
            for key, widget in shop_button_widgets.items():
                if key in buttons:
                    widget.config(text=buttons[key])

            stats = gui_config.get("stats", {})
            stat_widgets = {
                "total_refreshes": self.total_refresh_title_label,
                "mystic_medal": self.mystic_title_label,
                "covenant_bookmark": self.bookmark_title_label,
                "friendship_point": self.friendship_title_label,
                "elapsed_time": self.elapsed_time_title_label,
                "sky_stone_usage": self.sky_stone_title_label,
                "covenant_per_sky_stone": self.bookmark_efficiency_title_label,
                "mystic_per_sky_stone": self.mystic_efficiency_title_label,
            }
            for key, widget in stat_widgets.items():
                if key in stats:
                    widget.config(text=stats[key])

        if i18n.get_language() != i18n.LANG_KO:
            self.apply_ui_language()

    @classmethod
    def _refresh_count_to_sky_stones(cls, refresh_count):
        return int(refresh_count) * cls.SKY_STONES_PER_REFRESH

    @classmethod
    def _sky_stones_to_refresh_count(cls, sky_stones):
        return int(sky_stones) // cls.SKY_STONES_PER_REFRESH

    def _sync_sky_stones_from_refresh_count(self, *_args):
        if getattr(self, "_shop_input_syncing", False):
            return
        try:
            refresh_count = int(self.refresh_count_var.get().strip())
        except ValueError:
            return
        if refresh_count < 0:
            return
        self._shop_input_syncing = True
        try:
            self.sky_stone_budget_var.set(
                str(self._refresh_count_to_sky_stones(refresh_count))
            )
        finally:
            self._shop_input_syncing = False

    def _sync_refresh_count_from_sky_stones(self, *_args):
        if getattr(self, "_shop_input_syncing", False):
            return
        try:
            sky_stones = int(self.sky_stone_budget_var.get().strip())
        except ValueError:
            return
        if sky_stones < 0:
            return
        self._shop_input_syncing = True
        try:
            self.refresh_count_var.set(
                str(self._sky_stones_to_refresh_count(sky_stones))
            )
        finally:
            self._shop_input_syncing = False

    def _replace_entry(self, entry, value):
        entry.delete(0, tk.END)
        entry.insert(0, str(value))

    def _on_macro_selected(self, event):
        self._update_macro_dependent_controls()

    def _get_selected_runner(self):
        selected_index = self.macro_combo.current()
        if selected_index < 0 or selected_index >= len(self.app.macro_definitions):
            return "secret_shop"
        return self.app.macro_definitions[selected_index].get("runner", "secret_shop")

    def _build_shop_automation_settings(self):
        automation_settings = copy.deepcopy(self.app.remote_settings)
        macro_settings = automation_settings.setdefault("macro", {})
        enabled_items = ["mystic_medal", "covenant_bookmark"]
        if self.friendship_point_var.get():
            enabled_items.append("friendship_point")
        macro_settings["enabled_items"] = enabled_items
        return automation_settings

    def _update_macro_dependent_controls(self):
        runner = self._get_selected_runner()
        if getattr(self, "natural_refresh_var", None) is not None and self.natural_refresh_var.get():
            runner = "secret_shop"
        base_label = i18n.tr(self.buy_count_default_label_text)
        base_unit = i18n.tr(self.buy_count_default_unit_text)
        if runner == "steps":
            unused_suffix = i18n.tr("(steps 매크로 미사용)")
            self.buy_count_label.config(text=f"{base_label} {unused_suffix}")
            self.buy_count_unit_label.config(text=getattr(self, "buy_count_steps_unit_text", base_unit))
            if not self.is_running:
                self.buy_count_entry.config(state=tk.DISABLED)
            return

        self.buy_count_label.config(text=base_label)
        self.buy_count_unit_label.config(text=base_unit)
        if not self.is_running:
            self.buy_count_entry.config(state=tk.NORMAL)

    def _scan_devices(self):
        with log_session(self.name):
            try:
                temp_adb = ADBController()
                devices = temp_adb.get_devices()
                if not devices:
                    logger.warning("⚠️ 연결된 장치가 없습니다. 앱플레이어의 ADB 브릿지/ADB 디버깅 옵션이 활성화되어 있는지 확인하세요.")
                    self.scanned_devices = {}
                    self.selected_device_info = None
                    self.device_combo["values"] = []
                    return

                unavailable_devices = [d for d in devices if d.get("status") != "device"]
                if unavailable_devices:
                    logger.warning(
                        "⚠️ ADB 장치가 정상 상태가 아닙니다: %s. 앱플레이어의 ADB 브릿지/ADB 디버깅 옵션을 확인하세요.",
                        unavailable_devices,
                    )

                self.scanned_devices = {
                    f"{device['id']} ({device['status']})": device
                    for device in devices
                }
                device_list = list(self.scanned_devices.keys())
                self.device_combo["values"] = device_list
                if device_list:
                    self.device_combo.current(0)
                    self._on_device_selected(None)
                logger.info("🔍 장치 %s개 발견: %s", len(devices), [d["id"] for d in devices])
            except Exception as e:
                logger.error("장치 검색 중 오류: %s", e)

    def _on_device_selected(self, event):
        if self.device_combo.get():
            self.selected_device_info = self.scanned_devices.get(self.device_combo.get())
            device_id = self.device_combo.get().split(" (")[0]
            if ":" in device_id:
                ip, port = device_id.split(":", 1)
                self._replace_entry(self.ip_entry, ip)
                self._replace_entry(self.port_entry, port)
        self._save_session_settings()

    @staticmethod
    def _session_settings_path() -> Path:
        return get_session_settings_path()

    @staticmethod
    def _set_entry_value(entry, value) -> None:
        if entry is None:
            return
        state = str(entry.cget("state"))
        if state == "disabled":
            entry.configure(state=tk.NORMAL)
        entry.delete(0, tk.END)
        entry.insert(0, str(value))
        if state == "disabled":
            entry.configure(state=tk.DISABLED)

    def _mode_tab_map(self) -> dict:
        return {
            "shop": self.shop_tab,
            "penguin": self.penguin_tab,
            "chaos": self.chaos_tab,
            "event": self.event_tab,
        }

    def _get_active_mode_tab_id(self) -> str:
        if not hasattr(self, "mode_notebook"):
            return "shop"
        selected = str(self.mode_notebook.select())
        for tab_id, tab_widget in self._mode_tab_map().items():
            if str(tab_widget) == selected:
                return tab_id
        return "shop"

    def _apply_backend_ui_visibility(self) -> None:
        if not hasattr(self, "backend_type_var"):
            return
        backend_type = self.backend_type_var.get()
        if backend_type == "stove":
            self.adb_ctrl_frame.grid_remove()
            self.stove_ctrl_frame.grid(row=1, column=0, sticky=tk.W, padx=0, pady=4)
            self.mumu_checkbox.config(state=tk.DISABLED)
            self.connection_frame.config(text=i18n.tr("연결 설정 (STOVE PC 클라이언트)"))
        else:
            self.stove_ctrl_frame.grid_remove()
            self.adb_ctrl_frame.grid(row=1, column=0, sticky=tk.W, padx=0, pady=4)
            self.mumu_checkbox.config(state=tk.NORMAL)
            self.connection_frame.config(text=i18n.tr("연결 설정 (ADB)"))
        if hasattr(self, "frame") and hasattr(self.frame, "options"):
            self.root.after_idle(self.frame.options._resize)

    def _load_saved_session_data(self) -> dict:
        try:
            data = load_session_settings_store(self._session_settings_path())
            saved = data.get("sessions", {}).get(self.session_id)
            self._saved_session_data = copy.deepcopy(saved) if isinstance(saved, dict) else {}
        except Exception:
            logger.exception("세션 설정 복원 실패 — 기본 설정을 사용합니다.")
            self._saved_session_data = {}
        return self._saved_session_data

    def _collect_tab_settings(self, tab_id: str):
        if tab_id == "shop" and "shop" in self._built_tabs:
            return {
                "refresh_count": self.refresh_count_var.get(),
                "sky_stone_budget": self.sky_stone_budget_var.get(),
                "natural_refresh": bool(self.natural_refresh_var.get()),
                "buy_count": self.buy_count_entry.get(),
                "friendship_point": bool(self.friendship_point_var.get()),
                "play_sound": bool(self.shop_sound_var.get()),
                "selected_macro_id": getattr(self, "selected_macro_id", "secret_shop"),
                "thresholds": {
                    "mystic_medal": self.mystic_medal_threshold.get(),
                    "covenant_bookmark": self.covenant_bookmark_threshold.get(),
                    "friendship_point": self.friendship_point_threshold.get(),
                    "purchase_button": self.purchase_button_threshold.get(),
                    "buy_button": self.buy_button_threshold.get(),
                    "refresh_button": self.refresh_button_threshold.get(),
                },
            }
        if tab_id == "penguin" and "penguin" in self._built_tabs:
            return {
                "cycle_count": self.penguin_cycle_entry.get(),
                "play_sound": bool(self.penguin_sound_var.get()),
            }
        if tab_id == "chaos" and "chaos" in self._built_tabs:
            return {
                "target_clears": self.chaos_target_clears_entry.get(),
                "event_mode": self.chaos_event_mode.get(),
                "save_unknown": bool(self.chaos_save_unknown.get()),
                "buy_future_investment": bool(self.chaos_buy_future_investment.get()),
                "play_sound": bool(self.chaos_sound_var.get()),
            }
        if tab_id == "event" and "event" in self._built_tabs:
            return {
                "bag_interval": self.event_bag_interval_entry.get(),
                "auto_fever": bool(self.event_auto_fever_var.get()),
                "auto_upgrade": bool(self.event_auto_upgrade_var.get()),
                "upgrade_retry_sell_count": self.event_upgrade_retry_entry.get(),
                "auto_challenge": bool(self.event_auto_challenge_var.get()),
                "challenge_retry_upgrade_count": self.event_challenge_retry_entry.get(),
                "play_sound": bool(self.event_sound_var.get()),
            }
        return None

    def _collect_session_settings(self) -> dict:
        payload = copy.deepcopy(self._saved_session_data) if isinstance(self._saved_session_data, dict) else {}
        payload["active_tab"] = self._get_active_mode_tab_id()
        payload["connection"] = {
            "backend_type": self.backend_type_var.get(),
            "ip": self.ip_entry.get(),
            "port": self.port_entry.get(),
            "debug_mode": bool(self.debug_mode_var.get()),
            "mumu_mode": bool(self.mumu_mode_var.get()),
        }
        for tab_id in ("shop", "penguin", "chaos", "event"):
            section = self._collect_tab_settings(tab_id)
            if section is not None:
                payload[tab_id] = section
        return payload

    def _apply_session_settings_dict(self, saved: dict, *, shop_only: bool = False, tabs=None) -> None:
        if not isinstance(saved, dict):
            return
        self._restoring_session_settings = True
        try:
            target_tabs = set(self._built_tabs) if tabs is None else set(tabs)
            if "shop" in target_tabs and "shop" in self._built_tabs:
                shop = saved.get("shop")
                if isinstance(shop, dict):
                    self._shop_input_syncing = True
                    try:
                        if "refresh_count" in shop:
                            self.refresh_count_var.set(str(shop["refresh_count"]))
                        if "sky_stone_budget" in shop:
                            self.sky_stone_budget_var.set(str(shop["sky_stone_budget"]))
                    finally:
                        self._shop_input_syncing = False
                    if isinstance(shop.get("natural_refresh"), bool):
                        self.natural_refresh_var.set(shop["natural_refresh"])
                    if "buy_count" in shop:
                        self._set_entry_value(self.buy_count_entry, shop["buy_count"])
                    if isinstance(shop.get("friendship_point"), bool):
                        self.friendship_point_var.set(shop["friendship_point"])
                    if isinstance(shop.get("play_sound"), bool):
                        self.shop_sound_var.set(shop["play_sound"])
                    thresholds = shop.get("thresholds")
                    if isinstance(thresholds, dict):
                        threshold_widgets = {
                            "mystic_medal": self.mystic_medal_threshold,
                            "covenant_bookmark": self.covenant_bookmark_threshold,
                            "friendship_point": self.friendship_point_threshold,
                            "purchase_button": self.purchase_button_threshold,
                            "buy_button": self.buy_button_threshold,
                            "refresh_button": self.refresh_button_threshold,
                        }
                        for key, widget in threshold_widgets.items():
                            if key in thresholds:
                                self._set_entry_value(widget, thresholds[key])
                    macro_id = shop.get("selected_macro_id")
                    if isinstance(macro_id, str) and hasattr(self, "app") and hasattr(self.app, "macro_definitions"):
                        for index, macro in enumerate(self.app.macro_definitions):
                            if macro.get("id") == macro_id:
                                self.macro_combo.current(index)
                                self.selected_macro_id = macro_id
                                break
                    self._update_natural_refresh_controls()

            if shop_only:
                return

            if tabs is None or "connection" in tabs or len(target_tabs) == 0:
                connection = saved.get("connection")
                if isinstance(connection, dict):
                    backend_type = connection.get("backend_type")
                    if backend_type in ("adb", "stove"):
                        self.backend_type_var.set(backend_type)
                        self._apply_backend_ui_visibility()
                    if "ip" in connection:
                        self._set_entry_value(self.ip_entry, connection["ip"])
                    if "port" in connection:
                        self._set_entry_value(self.port_entry, connection["port"])
                    if isinstance(connection.get("debug_mode"), bool):
                        self.debug_mode_var.set(connection["debug_mode"])
                    if isinstance(connection.get("mumu_mode"), bool):
                        self.mumu_mode_var.set(connection["mumu_mode"])

            if "penguin" in target_tabs and "penguin" in self._built_tabs:
                penguin = saved.get("penguin")
                if isinstance(penguin, dict):
                    if "cycle_count" in penguin:
                        self._set_entry_value(self.penguin_cycle_entry, penguin["cycle_count"])
                    if isinstance(penguin.get("play_sound"), bool):
                        self.penguin_sound_var.set(penguin["play_sound"])

            if "chaos" in target_tabs and "chaos" in self._built_tabs:
                chaos = saved.get("chaos")
                if isinstance(chaos, dict):
                    if "target_clears" in chaos:
                        self._set_entry_value(self.chaos_target_clears_entry, chaos["target_clears"])
                    event_mode = chaos.get("event_mode")
                    if isinstance(event_mode, str) and event_mode:
                        self.chaos_event_mode.set(event_mode)
                    if isinstance(chaos.get("save_unknown"), bool):
                        self.chaos_save_unknown.set(chaos["save_unknown"])
                    if isinstance(chaos.get("buy_future_investment"), bool):
                        self.chaos_buy_future_investment.set(chaos["buy_future_investment"])
                    if isinstance(chaos.get("play_sound"), bool):
                        self.chaos_sound_var.set(chaos["play_sound"])

            if "event" in target_tabs and "event" in self._built_tabs:
                event = saved.get("event")
                if isinstance(event, dict):
                    if "bag_interval" in event:
                        self._set_entry_value(self.event_bag_interval_entry, event["bag_interval"])
                    if isinstance(event.get("auto_fever"), bool):
                        self.event_auto_fever_var.set(event["auto_fever"])
                    if isinstance(event.get("auto_upgrade"), bool):
                        self.event_auto_upgrade_var.set(event["auto_upgrade"])
                    if "upgrade_retry_sell_count" in event:
                        self._set_entry_value(self.event_upgrade_retry_entry, event["upgrade_retry_sell_count"])
                    if isinstance(event.get("auto_challenge"), bool):
                        self.event_auto_challenge_var.set(event["auto_challenge"])
                    if "challenge_retry_upgrade_count" in event:
                        self._set_entry_value(self.event_challenge_retry_entry, event["challenge_retry_upgrade_count"])
                    if isinstance(event.get("play_sound"), bool):
                        self.event_sound_var.set(event["play_sound"])
                    self._update_event_upgrade_controls()
                    self._update_event_challenge_controls()

            if tabs is None:
                active_tab = saved.get("active_tab")
                tab_widget = self._mode_tab_map().get(active_tab)
                if tab_widget is not None and hasattr(self, "mode_notebook"):
                    try:
                        if str(self.mode_notebook.tab(tab_widget, "state")) != "disabled":
                            self._ensure_tab_built(active_tab)
                            self.mode_notebook.select(tab_widget)
                    except Exception:
                        logger.exception("마지막 사용 탭 복원 실패: %s", active_tab)
        finally:
            self._restoring_session_settings = False

    def _restore_session_settings(self, *, shop_only: bool = False) -> bool:
        try:
            if not getattr(self, "_ui_initialized", False) or not hasattr(self, "mode_notebook"):
                return False
            data = load_session_settings_store(self._session_settings_path())
            saved = data.get("sessions", {}).get(self.session_id)
            if not isinstance(saved, dict) or not saved:
                return False
            self._saved_session_data = copy.deepcopy(saved)
            self._apply_session_settings_dict(saved, shop_only=shop_only)
            return True
        except Exception:
            logger.exception("세션 설정 복원 실패 — 기본 설정을 사용합니다.")
            return False

    def _cancel_pending_session_settings_save(self) -> None:
        after_id = getattr(self, "_session_settings_save_after_id", None)
        if after_id is not None and hasattr(self, "root") and hasattr(self.root, "after_cancel"):
            try:
                self.root.after_cancel(after_id)
            except Exception:
                pass
        self._session_settings_save_after_id = None

    def _save_session_settings(self, *, force: bool = False) -> None:
        if getattr(self, "_restoring_session_settings", False) or not getattr(self, "_ui_initialized", False):
            return
        self._cancel_pending_session_settings_save()
        if not hasattr(self, "mode_notebook"):
            return
        try:
            payload = self._collect_session_settings()
            if not force and payload == self._last_saved_settings_payload:
                return
            update_session_settings(
                self._session_settings_path(),
                self.session_id,
                payload,
            )
            self._last_saved_settings_payload = copy.deepcopy(payload)
            self._saved_session_data = copy.deepcopy(payload)
        except Exception:
            logger.exception("세션 설정 저장 실패")

    def _schedule_session_settings_save(self, _event=None) -> None:
        if getattr(self, "_restoring_session_settings", False) or not getattr(self, "_ui_initialized", False):
            return
        self._cancel_pending_session_settings_save()
        if hasattr(self, "root") and hasattr(self.root, "after"):
            self._session_settings_save_after_id = self.root.after(250, self._save_session_settings)
        else:
            self._save_session_settings()

    def _bind_header_settings_persistence(self) -> None:
        for var in (
            self.backend_type_var,
            self.debug_mode_var,
            self.mumu_mode_var,
        ):
            var.trace_add("write", lambda *_args: self._save_session_settings())

        for entry in (self.ip_entry, self.port_entry):
            entry.bind("<FocusOut>", self._schedule_session_settings_save, add="+")
            entry.bind("<KeyRelease>", self._schedule_session_settings_save, add="+")

    def _bind_tab_settings_persistence(self, tab_id: str) -> None:
        vars_to_bind = ()
        entries_to_bind = ()
        if tab_id == "shop":
            vars_to_bind = (self.natural_refresh_var, self.friendship_point_var)
            entries_to_bind = (
                self.refresh_count_entry,
                self.sky_stone_budget_entry,
                self.buy_count_entry,
                self.mystic_medal_threshold,
                self.covenant_bookmark_threshold,
                self.friendship_point_threshold,
                self.purchase_button_threshold,
                self.buy_button_threshold,
                self.refresh_button_threshold,
            )
            self.macro_combo.bind("<<ComboboxSelected>>", lambda _e: self._save_session_settings(), add="+")
        elif tab_id == "penguin":
            entries_to_bind = (self.penguin_cycle_entry,)
        elif tab_id == "chaos":
            vars_to_bind = (
                self.chaos_event_mode,
                self.chaos_save_unknown,
                self.chaos_buy_future_investment,
            )
            entries_to_bind = (self.chaos_target_clears_entry,)
        elif tab_id == "event":
            vars_to_bind = (
                self.event_auto_fever_var,
                self.event_auto_upgrade_var,
                self.event_auto_challenge_var,
            )
            entries_to_bind = (
                self.event_bag_interval_entry,
                self.event_upgrade_retry_entry,
                self.event_challenge_retry_entry,
            )

        for var in vars_to_bind:
            var.trace_add("write", lambda *_args: self._save_session_settings())
        for entry in entries_to_bind:
            entry.bind("<FocusOut>", self._schedule_session_settings_save, add="+")
            entry.bind("<KeyRelease>", self._schedule_session_settings_save, add="+")

    def _bind_session_settings_persistence(self) -> None:
        self._bind_header_settings_persistence()
        for tab_id in list(self._built_tabs):
            self._bind_tab_settings_persistence(tab_id)

    def _on_backend_type_changed(self):
        self._apply_backend_ui_visibility()
        if self.backend_type_var.get() == "stove":
            found = self._scan_stove_windows()
            if found:
                self._connect_stove()
        self._save_session_settings()

    def _scan_stove_windows(self) -> bool:
        with log_session(self.name):
            try:
                my_pid = os.getpid()
                raw_wins = WindowFinder.find_all_windows(
                    title_keywords=["에픽세븐", "EpicSeven", "Epic Seven"],
                    process_names=["epicseven.exe", "EpicSeven.exe"],
                    visible_only=False
                )
                logger.info("STOVE raw_wins: %d개 발견 (%s)", len(raw_wins), [f"{hex(w.hwnd)}:{w.class_name}:{w.client_size}" for w in raw_wins[:5]])
                filtered = []
                for w in raw_wins:
                    if w.pid == my_pid:
                        continue
                    proc = w.process_name.lower()
                    if proc in ("chrome.exe", "python.exe", "secretshopbot-e7.exe"):
                        continue
                    if w.class_name in ("NVOpenGLPbuffer", "MSCTFIME UI", "IME"):
                        continue
                    if "_thread_" in w.title or "message" in w.title.lower() or "gdi+" in w.title.lower():
                        continue
                    if (w.client_size[0] < 320 or w.client_size[1] < 180) and not w.is_minimized:
                        continue
                    if proc == "epicseven.exe" or w.class_name == "GLFW30" or w.is_minimized:
                        filtered.append(w)

                # Prioritize: GLFW30 class, non-minimized, and closest to 1280x720
                filtered.sort(key=lambda x: (
                    x.class_name != "GLFW30",
                    x.process_name.lower() != "epicseven.exe",
                    x.is_minimized,
                    abs(x.client_size[0] - 1280) + abs(x.client_size[1] - 720)
                ))
                logger.info("STOVE filtered: %d개 발견", len(filtered))
                self.scanned_stove_windows = filtered
            except Exception as e:
                logger.error("STOVE 창 검색 중 오류: %s", e)
                self.scanned_stove_windows = []

            self._refresh_stove_combo_labels()
            if not self.scanned_stove_windows:
                logger.info("STOVE 에픽세븐 창을 찾을 수 없습니다. 게임이 실행 중인지 확인하세요.")
                return False
            else:
                options = self.stove_combo.cget("values")
                logger.info("STOVE 창 감지 완료: %s", options[0] if options else "")
                return True

    def _resize_stove_window(self):
        if getattr(self, '_stove_resize_pending', False):
            return
        try:
            if self.backend_type_var.get() != 'stove':
                return
            if self.is_running or (self.bot_thread and self.bot_thread.is_alive()):
                raise ValueError(i18n.tr('봇을 중지한 뒤 크기를 조정하세요.'))
            index = self.stove_combo.current()
            if not 0 <= index < len(self.scanned_stove_windows):
                raise ValueError(i18n.tr('창 새로고침 후 에픽세븐 창을 선택하세요.'))
            hwnd = self.scanned_stove_windows[index].hwnd
            info = WindowFinder.get_window_info(hwnd)
            if not info or info.class_name != 'GLFW30' or info.process_name.lower() not in ('epicseven.exe', 'epic7.exe'):
                raise ValueError(i18n.tr('선택한 게임 창을 확인할 수 없습니다. 창을 다시 검색하세요.'))
            for session in self.app.sessions:
                device = session.adb_controller
                backend = getattr(device, 'capture_backend', None)
                if getattr(backend, 'hwnd', None) == hwnd:
                    if session.is_running or (session.bot_thread and session.bot_thread.is_alive()):
                        raise ValueError(i18n.tr('이 게임 창을 사용하는 봇을 중지한 뒤 크기를 조정하세요.'))
            resizer = WindowResizer()
            resizer.request(hwnd)
        except (OSError, ValueError) as exc:
            self.stove_resize_status.config(text=i18n.tr(str(exc)))
            logger.warning('STOVE 창 크기 조정 실패: %s', exc)
            return
        self._stove_resize_pending = True
        self._stove_resize_sessions = [self]
        for session in self.app.sessions:
            backend = getattr(session.adb_controller, 'capture_backend', None)
            if session is not self and getattr(backend, 'hwnd', None) == hwnd:
                session._stove_resize_pending = True
                self._stove_resize_sessions.append(session)
        self.stove_resize_btn.config(state=tk.DISABLED)
        self.stove_resize_status.config(text=i18n.tr('게임 화면 크기 확인 중…'))
        self.root.after(250, lambda: self._verify_stove_size(resizer, hwnd, 0))

    def _verify_stove_size(self, resizer, hwnd, attempt):
        try:
            size = resizer.client_size(hwnd)
            if size != resizer.TARGET_SIZE and attempt < 7:
                self.root.after(250, lambda: self._verify_stove_size(resizer, hwnd, attempt + 1))
                return
            if size == resizer.TARGET_SIZE:
                text = i18n.tr('게임 화면 1280×720 확인')
            else:
                text = i18n.tr('현재 {w}×{h} — 크기 조정이 적용되지 않았습니다.', w=size[0], h=size[1])
            if size == resizer.TARGET_SIZE:
                for window in self.scanned_stove_windows:
                    if window.hwnd == hwnd:
                        window.client_size = size
                self._refresh_stove_combo_labels()
            self.stove_resize_status.config(text=text)
            logger.info('STOVE 창 크기 조정: %s', text)
        except (OSError, ValueError) as exc:
            self.stove_resize_status.config(text=i18n.tr(str(exc)))
            logger.warning('STOVE 창 크기 확인 실패: %s', exc)
        for session in self._stove_resize_sessions:
            session._stove_resize_pending = False
        self.stove_resize_btn.config(state=tk.NORMAL)

    def _restart_as_admin(self):
        import ctypes
        logger.info("관리자 권한(UAC) 재실행을 요청합니다...")
        script_path = Path(sys.argv[0]).resolve()
        ret = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", sys.executable, f'"{script_path}"', None, 1
        )
        if int(ret) > 32:
            self.root.quit()

    def _connect_device(self):
        if self.backend_type_var.get() == "stove":
            self._connect_stove()
        else:
            self._connect_adb()

    def _connect_stove(self):
        with log_session(self.name):
            logger.info("STOVE PC 클라이언트 연결 시도 중...")
            import ctypes
            is_admin_user = bool(ctypes.windll.shell32.IsUserAnAdmin()) if sys.platform == "win32" else True
            if not is_admin_user:
                logger.warning("경고: 관리자 권한으로 실행되지 않았습니다. STOVE 제어(PostMessage)가 차단될 수 있습니다.")

            selected_hwnd = None
            if hasattr(self, "stove_combo") and self.stove_combo.current() >= 0:
                idx = self.stove_combo.current()
                if idx < len(self.scanned_stove_windows):
                    selected_hwnd = self.scanned_stove_windows[idx].hwnd

            dev = BackendFactory.create_win32_device(hwnd=selected_hwnd)
            if not dev:
                self._set_connection_status("● 창 없음", "#E53935")
                logger.error("❌ 에픽세븐 클라이언트 창을 찾을 수 없습니다. 게임이 실행 중인지 확인하세요.")
                return

            # If window is minimized or not visible, restore and show it
            hwnd = dev.capture_backend.hwnd
            if ctypes.windll.user32.IsIconic(hwnd) or not ctypes.windll.user32.IsWindowVisible(hwnd):
                logger.info("에픽세븐 창을 화면에 복원/표시합니다.")
                ctypes.windll.user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                ctypes.windll.user32.ShowWindow(hwnd, 5)  # SW_SHOW
                import time
                time.sleep(0.5)

            connected, msg = dev.test_connection()
            if not connected:
                self._set_connection_status("● 통신 실패", "#E53935")
                logger.error("❌ STOVE 연결 실패: %s", msg)
                return

            self.adb_controller = dev
            self._set_connection_status("● 연결됨 (STOVE)", "#43A047")
            self._sync_connected_controls(connected=True)
            logger.info("✅ STOVE 에픽세븐 클라이언트 연결 및 테스트 통신 성공: HWND 0x%X", dev.capture_backend.hwnd)

    def _connect_adb(self):
        with log_session(self.name):
            selected_entry = self.scanned_devices.get(self.device_combo.get())
            if selected_entry:
                device_id = selected_entry["id"]
                is_network_device = ADBController._is_network_device_id(device_id)
            else:
                ip = self.ip_entry.get().strip()
                port = self.port_entry.get().strip()
                if not ip or not port:
                    messagebox.showerror(i18n.tr("오류"), i18n.tr("IP 주소와 포트를 입력하세요."))
                    return
                try:
                    port = int(port)
                except ValueError:
                    messagebox.showerror(i18n.tr("오류"), i18n.tr("포트는 숫자여야 합니다."))
                    return
                device_id = f"{ip}:{port}"
                is_network_device = True

            if self.app.is_device_in_use(device_id, self):
                self._set_connection_status("● 사용 중", "#E53935")
                logger.error("❌ %s 장치는 다른 세션에서 이미 사용 중입니다.", device_id)
                return

            self.adb_controller = ADBController()
            self._apply_input_profile()
            if is_network_device:
                ip, port_text = device_id.rsplit(":", 1)
                connected = self.adb_controller.connect(ip, int(port_text))
            else:
                connected = self.adb_controller.connect_device(device_id)

            if connected:
                logger.info("ADB 테스트 통신 확인 중...")
                test_ok, test_message = self.adb_controller.test_connection()
                if test_ok:
                    self._set_connection_status("● 연결됨", "#43A047")
                    self._sync_connected_controls(connected=True)
                    logger.info("✅ ADB 연결 및 테스트 통신 성공: %s", device_id)
                else:
                    self._set_connection_status("● 통신 실패", "#E53935")
                    logger.error("❌ ADB 테스트 통신 실패: %s", test_message)
                    logger.error("앱플레이어의 ADB 브릿지/ADB 디버깅 옵션이 활성화되어 있는지 확인한 뒤 다시 연결하세요.")
                    self.adb_controller.disconnect()
                    self.adb_controller = None
            else:
                self._set_connection_status("● 연결 실패", "#E53935")
                logger.error("❌ ADB 연결 실패: %s - 앱플레이어 실행 상태와 ADB 브릿지/ADB 디버깅 옵션을 확인하세요", device_id)
                self.adb_controller = None

    def _on_input_profile_changed(self):
        self._apply_input_profile()

    def _apply_input_profile(self):
        if not self.adb_controller:
            return
        profile = "mumu" if self.mumu_mode_var.get() else "default"
        self.adb_controller.set_input_profile(profile)

    def _update_natural_refresh_controls(self):
        state = tk.DISABLED if self.is_running or self.natural_refresh_var.get() else tk.NORMAL
        self.refresh_count_entry.config(state=state)
        self.sky_stone_budget_entry.config(state=state)
        self._update_macro_dependent_controls()

    def _update_event_upgrade_controls(self):
        if not hasattr(self, "event_upgrade_retry_entry"):
            return
        state = tk.NORMAL if (not self.is_running and self.event_auto_upgrade_var.get()) else tk.DISABLED
        self.event_upgrade_retry_entry.config(state=state)

    def _update_event_challenge_controls(self):
        if not hasattr(self, "event_challenge_retry_entry"):
            return
        state = tk.NORMAL if (not self.is_running and self.event_auto_challenge_var.get()) else tk.DISABLED
        self.event_challenge_retry_entry.config(state=state)

    def _manual_cleanup_busy(self):
        if getattr(self, "app", None) and self.app.__dict__.get("gear_active") is not None:
            self.app.notebook.select(self.app.gear_tab.panel)
            return True
        if getattr(self, '_clearing_records', False):
            messagebox.showinfo(i18n.tr("누적 파일 정리"), i18n.tr("진행 중인 작업이 끝난 뒤 다시 시도하세요."))
            return True
        return False

    def _record_shop_resume_state(self, refresh_count, buy_count, natural_refresh, final_stats):
        if natural_refresh or not isinstance(final_stats, dict):
            self._shop_resume_info = None
            return
        completed = int(final_stats.get("completed_runs", final_stats.get("total_refreshes", 0)) or 0)
        remaining = max(0, int(refresh_count) - completed)
        interrupted = final_stats.get("status") == "failed" or self.was_stopped_by_user
        if interrupted and remaining > 0:
            self._shop_resume_info = {
                "remaining_refreshes": remaining,
                "buy_count": int(buy_count),
            }
            logger.info(
                "💡 비상런 이어하기 준비됨: 남은 리프레시 %d회 (하늘석 %s개)",
                remaining,
                f"{remaining * self.SKY_STONES_PER_REFRESH:,}",
            )
        else:
            self._shop_resume_info = None

    def _update_continue_shop_button(self, running=None):
        btn = getattr(self, "continue_shop_btn", None)
        if btn is None:
            return
        if running is None:
            running = self.is_running
        info = getattr(self, "_shop_resume_info", None)
        if info and info.get("remaining_refreshes", 0) > 0:
            n = info["remaining_refreshes"]
            btn.config(text=i18n.tr("▶ 이어하기 ({count}회)", count=n))
            can_resume = (not running) and bool(self.adb_controller) and not (
                getattr(self, "natural_refresh_var", None) is not None and self.natural_refresh_var.get()
            )
            btn.config(state=tk.NORMAL if can_resume else tk.DISABLED)
        else:
            btn.config(text=i18n.tr("▶ 이어하기"), state=tk.DISABLED)

    def _continue_shop_bot(self):
        info = getattr(self, "_shop_resume_info", None)
        if not info or info.get("remaining_refreshes", 0) <= 0:
            return
        remaining = int(info["remaining_refreshes"])
        buy_count = int(info["buy_count"])
        if getattr(self, "natural_refresh_var", None) is not None and self.natural_refresh_var.get():
            self.natural_refresh_var.set(False)
            self._update_natural_refresh_controls()
        self._shop_input_syncing = True
        try:
            self.refresh_count_entry.delete(0, tk.END)
            self.refresh_count_entry.insert(0, str(remaining))
            self.sky_stone_budget_entry.delete(0, tk.END)
            self.sky_stone_budget_entry.insert(0, str(remaining * self.SKY_STONES_PER_REFRESH))
            self.buy_count_entry.delete(0, tk.END)
            self.buy_count_entry.insert(0, str(buy_count))
        finally:
            self._shop_input_syncing = False
        self.log(
            i18n.tr(
                "▶️ 비상런 이어하기 시작 - 남은 리프레시: {count}회 (하늘석 {stones}개)",
                count=remaining,
                stones=f"{remaining * self.SKY_STONES_PER_REFRESH:,}",
            )
        )
        self._start_bot()

    def _module_dir(self, mode):
        return self.log_root / MODULES[mode] / self.session_id if hasattr(self, 'log_root') else Path(self.runtime_dir)

    def _start_bot(self):
        if self._manual_cleanup_busy():
            return
        with log_session(self.name, "shop"):
            if self.is_running or getattr(self, '_stove_resize_pending', False):
                return
            if not self.adb_controller:
                messagebox.showerror(i18n.tr("오류"), i18n.tr("장치(ADB/STOVE)가 연결되지 않았습니다."))
                return
            if not self._ensure_stove_window_on_screen():
                return

            try:
                natural_refresh = self.natural_refresh_var.get()
                refresh_count = 0 if natural_refresh else int(self.refresh_count_entry.get())
                sky_stone_budget = 0 if natural_refresh else int(self.sky_stone_budget_entry.get())
                buy_count = int(self.buy_count_entry.get())
                thresholds = {
                    key: int(value) / 100.0
                    for key, value in self.app.remote_settings.get("thresholds", {}).items()
                }
                thresholds.update({
                    "mystic_medal": int(self.mystic_medal_threshold.get()) / 100.0,
                    "covenant_bookmark": int(self.covenant_bookmark_threshold.get()) / 100.0,
                    "friendship_point": int(self.friendship_point_threshold.get()) / 100.0,
                    "purchase_button": int(self.purchase_button_threshold.get()) / 100.0,
                    "buy_button": int(self.buy_button_threshold.get()) / 100.0,
                    "refresh_button": int(self.refresh_button_threshold.get()) / 100.0,
                })
                if (
                    (not natural_refresh and (
                        refresh_count <= 0
                        or sky_stone_budget < self.SKY_STONES_PER_REFRESH
                        or refresh_count != self._sky_stones_to_refresh_count(sky_stone_budget)
                    ))
                    or buy_count <= 0
                ):
                    raise ValueError()
                for key, val in thresholds.items():
                    if not 0.7 <= val <= 0.99:
                        raise ValueError(i18n.tr("{key} 임계값은 70~99 사이여야 합니다.", key=key))
            except ValueError as e:
                messagebox.showerror(
                    i18n.tr("오류"),
                    i18n.tr(
                        "설정값이 올바르지 않습니다.\n{error}\n리프레시 횟수와 사용할 하늘석, 구매 횟수는 양수여야 하며,\n매칭 정확도는 70~99 사이여야 합니다.",
                        error=str(e),
                    ),
                )
                return

            selected_macro = self._get_selected_macro()
            self._save_session_settings()
            runner = selected_macro.get("runner", "secret_shop")
            use_steps = runner == "steps" and not natural_refresh
            if not use_steps and not self._confirm_shop_resolution():
                return

            self.was_stopped_by_user = False
            debug_mode = self.debug_mode_var.get()
            self._module_dir("shop").mkdir(parents=True, exist_ok=True)
            automation_settings = self._build_shop_automation_settings()

            if use_steps:
                self.bot = JsonMacroEngine(
                    self.adb_controller,
                    macro_definition=selected_macro,
                    thresholds=thresholds,
                    debug_mode=debug_mode,
                    automation_settings=automation_settings,
                    runtime_dir=self._module_dir("shop"),
                )
            else:
                self.bot = SecretShopBot(
                    self.adb_controller,
                    thresholds=thresholds,
                    debug_mode=debug_mode,
                    automation_settings=automation_settings,
                    runtime_dir=self._module_dir("shop"),
                )

            self.is_running = True
            self.current_mode = "shop"
            self._set_running_ui(True)
            self._update_stats({
                "total_refreshes": 0,
                "completed_runs": 0,
                "successful_refreshes": 0,
                "mystic_medal_bought": 0,
                "covenant_bookmark_bought": 0,
                "friendship_point_bought": 0,
            })
            self.bot_thread = threading.Thread(target=self._run_bot, args=(refresh_count, buy_count, natural_refresh), daemon=True)
            self.bot_thread.start()

    def _ensure_stove_window_on_screen(self):
        device = self.adb_controller
        capture_backend = getattr(device, "capture_backend", None)
        hwnd = getattr(capture_backend, "hwnd", None) if capture_backend is not None else None
        if not hwnd:
            return True
        try:
            result = WindowResizer().ensure_on_screen(hwnd)
        except (OSError, ValueError) as exc:
            logger.warning("STOVE 창 화면 영역 확인 실패: %s", exc)
            return True
        if result.get("restored"):
            logger.info("최소화된 게임 창을 복원했습니다. (최소화 상태에서는 화면을 캡처할 수 없습니다.)")
        if result.get("repositioned"):
            logger.warning("⚠️ 게임 창 일부가 모니터 화면 밖으로 벗어나 있어 작업 영역 안으로 자동 이동했습니다.")
        if result.get("minimized") or result.get("still_clipped"):
            messagebox.showwarning(
                i18n.tr("게임 창 위치 확인"),
                i18n.tr(
                    "게임 창이 최소화되어 있거나 모니터 화면 밖으로 벗어나 있어 정상 동작하지 않을 수 있습니다.\n"
                    "최소화를 해제하고 게임 창 전체가 모니터 화면 안에 들어오도록 배치해 주세요."
                ),
            )
            return False
        return True

    def _confirm_shop_resolution(self):
        device = self.adb_controller
        capture_backend = getattr(device, "capture_backend", None)
        if capture_backend is None:
            size = device.get_capture_size()
        else:
            # STOVE matches against a normalized frame. Check the source window size.
            size = capture_backend.get_raw_size()
        if not size or min(size) <= 0:
            logger.warning("비밀상점 시작 전 화면 해상도를 확인할 수 없습니다.")
            return True
        if size == WindowResizer.TARGET_SIZE:
            return True
        return ShopResolutionDialog(self.root.winfo_toplevel(), size).result is True


    def _start_event_bot(self):
        if self._manual_cleanup_busy():
            return
        with log_session(self.name, "event"):
            if self.is_running or getattr(self, "_stove_resize_pending", False):
                return
            if not self.adb_controller:
                messagebox.showerror(i18n.tr("오류"), i18n.tr("장치(ADB/STOVE)가 연결되지 않았습니다."))
                return
            if not self._ensure_stove_window_on_screen():
                return

            try:
                interval_minutes = float(self.event_bag_interval_entry.get().strip())
                if interval_minutes <= 0:
                    raise ValueError()
            except ValueError:
                messagebox.showerror(i18n.tr("오류"), i18n.tr("가방 확인 주기는 0보다 큰 숫자(분)여야 합니다."))
                return

            base_cfg = load_event_config()
            auto_upgrade = bool(self.event_auto_upgrade_var.get())
            auto_challenge = bool(self.event_auto_challenge_var.get())
            try:
                upgrade_retry_sell_count = int(self.event_upgrade_retry_entry.get().strip())
                if upgrade_retry_sell_count < 0:
                    raise ValueError()
            except ValueError:
                if auto_upgrade:
                    messagebox.showerror(i18n.tr("오류"), i18n.tr("업그레이드 재시도 판매 횟수는 0 이상의 정수여야 합니다."))
                    return
                upgrade_retry_sell_count = base_cfg.upgrade_retry_sell_count
            try:
                challenge_retry_upgrade_count = int(self.event_challenge_retry_entry.get().strip())
                if challenge_retry_upgrade_count < 0:
                    raise ValueError()
            except ValueError:
                if auto_challenge:
                    messagebox.showerror(i18n.tr("오류"), i18n.tr("도전 재시도 업그레이드 사이클은 0 이상의 정수여야 합니다."))
                    return
                challenge_retry_upgrade_count = base_cfg.challenge_retry_upgrade_count

            self.was_stopped_by_user = False
            self._save_session_settings()
            self._module_dir("event").mkdir(parents=True, exist_ok=True)
            config = MinigameEventConfig(
                event_id=base_cfg.event_id,
                enabled=base_cfg.enabled,
                auto_fever=bool(self.event_auto_fever_var.get()),
                auto_upgrade=auto_upgrade,
                auto_challenge=auto_challenge,
                bag_check_interval_sec=interval_minutes * 60.0,
                poll_interval_sec=base_cfg.poll_interval_sec,
                fever_rest_backoff_sec=base_cfg.fever_rest_backoff_sec,
                fever_verify_timeout_sec=base_cfg.fever_verify_timeout_sec,
                bag_transition_timeout_sec=base_cfg.bag_transition_timeout_sec,
                upgrade_backoff_sec=base_cfg.upgrade_backoff_sec,
                upgrade_retry_sell_count=upgrade_retry_sell_count,
                upgrade_effect_timeout_sec=base_cfg.upgrade_effect_timeout_sec,
                max_upgrades_per_visit=base_cfg.max_upgrades_per_visit,
                challenge_backoff_sec=base_cfg.challenge_backoff_sec,
                challenge_start_timeout_sec=base_cfg.challenge_start_timeout_sec,
                challenge_retry_upgrade_count=challenge_retry_upgrade_count,
                mission_tap_count=base_cfg.mission_tap_count,
                mission_tap_interval_sec=base_cfg.mission_tap_interval_sec,
                max_consecutive_unknown=base_cfg.max_consecutive_unknown,
                end_time=base_cfg.end_time,
            )
            self.bot = MinigameEventBot(
                self.adb_controller,
                config=config,
                resource_dir=get_resource_root(),
                runtime_dir=self._module_dir("event"),
                debug_mode=self.debug_mode_var.get(),
            )
            self.is_running = True
            self.current_mode = "event"
            self._event_status_raw = "실행 중"
            self.event_status_label.config(text=i18n.tr(self._event_status_raw))
            self._set_running_ui(True)
            self._update_event_stats({
                "bag_checks": 0,
                "bag_clears": 0,
                "fever_activations": 0,
                "fever_rest_skips": 0,
                "upgrades_completed": 0,
                "challenges_started": 0,
                "next_bag_check_sec": int(round(config.bag_check_interval_sec)),
            })
            self.bot_thread = threading.Thread(target=self._run_event_bot, daemon=True)
            self.bot_thread.start()

    def _start_penguin_bot(self):
        if self._manual_cleanup_busy():
            return
        with log_session(self.name, "penguin"):
            if self.is_running or getattr(self, '_stove_resize_pending', False):
                return
            if not self.adb_controller:
                messagebox.showerror(i18n.tr("오류"), i18n.tr("장치(ADB/STOVE)가 연결되지 않았습니다."))
                return
            if not self._ensure_stove_window_on_screen():
                return

            self.was_stopped_by_user = False
            self._save_session_settings()

            try:
                cycle_count = int(self.penguin_cycle_entry.get())
                if cycle_count <= 0:
                    raise ValueError()
            except ValueError:
                messagebox.showerror(i18n.tr("오류"), i18n.tr("구매 사이클 횟수는 1 이상의 정수여야 합니다."))
                return

            self._module_dir("penguin").mkdir(parents=True, exist_ok=True)
            self.bot = PenguinBot(
                self.adb_controller,
                cycle_count=cycle_count,
                debug_mode=self.debug_mode_var.get(),
                runtime_dir=self._module_dir("penguin"),
            )
            self.is_running = True
            self.current_mode = "penguin"
            self._set_running_ui(True)
            self._update_penguin_stats({
                "cycles_completed": 0,
                "purchase_attempts": 0,
                "penguins_bought": 0,
            })
            self.bot_thread = threading.Thread(target=self._run_penguin_bot, daemon=True)
            self.bot_thread.start()

    def _start_chaos_bot(self):
        if self._manual_cleanup_busy():
            return
        with log_session(self.name, "chaos"):
            if self.is_running or getattr(self, '_stove_resize_pending', False) or (self.bot_thread and self.bot_thread.is_alive()):
                return
            if not self.adb_controller:
                messagebox.showerror(i18n.tr("오류"), i18n.tr("장치(ADB/STOVE)가 연결되지 않았습니다."))
                return
            if not self._ensure_stove_window_on_screen():
                return
            try:
                hero_ids = []
                ranked_heroes = []
                for class_id, combo in self.chaos_hero_combos.items():
                    index = combo.current()
                    if index < 0:
                        raise ValueError(i18n.tr("각 직업의 영웅을 선택해 주세요."))
                    hero_id = self.chaos_hero_choices[class_id][index]
                    hero_ids.append(hero_id)
                    p_combo = getattr(self, "chaos_rank_priority_combos", {}).get(class_id)
                    p_val = selected_priority(p_combo) if p_combo else None
                    if p_val is not None:
                        ranked_heroes.append((p_val, hero_id))
                ranked_heroes.sort(key=lambda x: x[0])
                rank_priority = [h[1] for h in ranked_heroes]
                if not rank_priority:
                    rank_priority = list(hero_ids)
                try:
                    target_clears = int(self.chaos_target_clears_entry.get().strip()) if hasattr(self, "chaos_target_clears_entry") else 1
                    if target_clears <= 0:
                        raise ValueError()
                except Exception:
                    messagebox.showerror(i18n.tr("자동 탐사"), i18n.tr("목표 완주 횟수는 1 이상의 정수여야 합니다."))
                    return
                auto_fb = self.chaos_cost_fallback.get() if hasattr(self, "chaos_cost_fallback") else True
                self.bot = ExplorationBot(self.adb_controller, get_resource_root(), self._module_dir("chaos"), hero_ids=hero_ids,
                                          debug_mode=self.debug_mode_var.get(),
                                          rank_priority=rank_priority, target_clears=target_clears,
                                          event_mode="random",save_unknown_events=self.chaos_save_unknown.get(),
                                          auto_fallback=auto_fb,
                                          buy_future_investment=self.chaos_buy_future_investment.get() if hasattr(self, 'chaos_buy_future_investment') else False)
            except Exception as exc:
                messagebox.showerror(i18n.tr("자동 탐사 준비 실패"), i18n.tr(str(exc)))
                return
            self._save_session_settings()
            self.was_stopped_by_user = False
            self.is_running = True
            self.current_mode = "chaos"
            self._last_chaos_stats = None
            self._chaos_status_raw = "시작 화면 확인 중"
            self.chaos_status_label.config(text=i18n.tr(self._chaos_status_raw))
            self._set_running_ui(True)
            self.bot_thread = threading.Thread(target=self._run_chaos_bot, daemon=True)
            self.bot_thread.start()

    def _run_chaos_bot(self):
        with log_session(self.name, "chaos"):
            self.root.after(500, self._update_running_state)
            try:
                result = self.bot.run()
            except Exception as exc:
                logger.exception("자동 탐사 실행 오류")
                result = {"status": "failed", "phase": "실행 오류", "reason": str(exc)}
            if (result.get('status') == 'failed' or
                    (result.get('status') == 'stopped' and result.get('reason') not in
                     ('사용자 중지', '패배 결과 처리 후 중지'))):
                self._save_failure_report(result)
            if not self.app.is_closing:
                self.root.after(0, lambda stats=result: self._finish_chaos_run(stats))
            else:
                self.is_running = False

    def _update_chaos_stats(self, stats):
        self._last_chaos_stats = dict(stats)
        text = i18n.tr(stats.get("phase", "준비"))
        attempt = stats.get("attempt", 1)
        cleared = stats.get("cleared_rounds", 0)
        target = stats.get("target_clears", 1)
        failed = stats.get("failed_rounds", 0)
        header = i18n.tr("{attempt}회차 [완주 {cleared}/{target}회", attempt=attempt, cleared=cleared, target=target)
        if failed:
            header += i18n.tr(", 패배 {failed}회", failed=failed)
        header += "] · "
        text = header + text
        if stats.get("reason"):
            text += " — " + stats["reason"]
        self.chaos_status_label.config(text=text)

    def _finish_chaos_run(self, stats):
        self.is_running = False
        self.bot = None  # Release the shared frame history after any report has been written.
        self._update_chaos_stats(stats)
        self._set_running_ui(False)
        if stats.get("status") == "completed":
            self._play_complete_sound("chaos")
        else:
            self._play_stopped_sound("chaos")


    def _get_selected_macro(self):
        selected_index = self.macro_combo.current()
        if selected_index < 0 or selected_index >= len(self.app.macro_definitions):
            selected_index = 0
        macro = self.app.macro_definitions[selected_index]
        self.selected_macro_id = macro.get("id", "secret_shop")
        return macro

    def _save_failure_report(self, result):
        if getattr(self, 'was_stopped_by_user', False):
            return
        try:
            return save_failure_report(
                getattr(self, 'log_root', Path(self.runtime_dir).parent), self._module_dir(self.current_mode) / 'bot.log',
                result, self.bot, self.name, self.current_mode, self.adb_controller)
        except Exception:
            logger.exception('비정상 종료 보고서 준비 실패')

    def _run_bot(self, refresh_count, buy_count, natural_refresh=False):
        with log_session(self.name, "shop"):
            has_error = False
            try:
                self.root.after(500, self._update_running_state)
                if natural_refresh:
                    final_stats = self.bot.run_natural_refresh(buy_count)
                else:
                    final_stats = self.bot.run(refresh_count, buy_count)
                if final_stats.get('status') == 'failed':
                    has_error = True
                    self._save_failure_report(final_stats)
                self._record_shop_resume_state(refresh_count, buy_count, natural_refresh, final_stats)
                self.root.after(0, lambda: self._update_stats(final_stats))
                self.log(self._format_stats_summary("자동화 중지" if has_error else "✅ 자동화 완료", final_stats))
            except Exception as e:
                has_error = True
                logger.error("봇 실행 중 오류: %s", e, exc_info=True)
                self._save_failure_report({'status': 'failed', 'reason': str(e)})
                if not self.app.is_closing:
                    self.root.after(0, lambda error=str(e): messagebox.showerror(
                        i18n.tr("오류"), i18n.tr("{name} 실행 중 오류 발생:\n{error}", name=i18n.tr(self.name), error=error)))
            finally:
                self.is_running = False
                if not self.app.is_closing:
                    self.root.after(0, lambda: self._set_running_ui(False))
                    if self.was_stopped_by_user or has_error:
                        self.root.after(0, lambda: self._play_stopped_sound("shop"))
                    else:
                        self.root.after(0, lambda: self._play_complete_sound("shop"))


    def _run_penguin_bot(self):
        with log_session(self.name, "penguin"):
            has_error = False
            try:
                self.root.after(500, self._update_running_state)
                final_stats = self.bot.run()
                self.root.after(0, lambda: self._update_penguin_stats(final_stats))
                if final_stats.get('status') == 'failed':
                    has_error = True
                    self._save_failure_report(final_stats)
                self.log(self._format_penguin_summary("펭귄 구매 중지" if has_error else "펭귄 구매 완료", final_stats))
            except Exception as e:
                has_error = True
                logger.error("펭귄 구매 실행 중 오류: %s", e, exc_info=True)
                self._save_failure_report({'status': 'failed', 'reason': str(e)})
                if not self.app.is_closing:
                    self.root.after(0, lambda error=str(e): messagebox.showerror(
                        i18n.tr("오류"), i18n.tr("{name} 펭귄 구매 중 오류 발생:\n{error}", name=i18n.tr(self.name), error=error)))
            finally:
                self.is_running = False
                if not self.app.is_closing:
                    self.root.after(0, lambda: self._set_running_ui(False))
                    if self.was_stopped_by_user or has_error:
                        self.root.after(0, lambda: self._play_stopped_sound("penguin"))
                    else:
                        self.root.after(0, lambda: self._play_complete_sound("penguin"))


    def _run_event_bot(self):
        with log_session(self.name, "event"):
            has_error = False
            try:
                self.root.after(500, self._update_running_state)
                final_stats = self.bot.run()
                self.root.after(0, lambda: self._update_event_stats(final_stats))
                if final_stats.get("status") == "failed":
                    has_error = True
                    self._save_failure_report(final_stats)
                    self._event_status_raw = "실행 오류"
                else:
                    self._event_status_raw = "대기 중"
                if not self.app.is_closing:
                    self.root.after(0, lambda: self.event_status_label.config(text=i18n.tr(self._event_status_raw)))
                self.log(self._format_event_summary("이벤트 자동화 중지" if has_error else "이벤트 자동화 종료", final_stats))
            except Exception as e:
                has_error = True
                logger.error("이벤트 실행 중 오류: %s", e, exc_info=True)
                self._save_failure_report({"status": "failed", "reason": str(e)})
                self._event_status_raw = "실행 오류"
                if not self.app.is_closing:
                    self.root.after(0, lambda: self.event_status_label.config(text=i18n.tr(self._event_status_raw)))
                    self.root.after(0, lambda error=str(e): messagebox.showerror(
                        i18n.tr("오류"), i18n.tr("{name} 이벤트 실행 중 오류 발생:\n{error}", name=i18n.tr(self.name), error=error)))
            finally:
                self.is_running = False
                if not self.app.is_closing:
                    self.root.after(0, lambda: self._set_running_ui(False))
                    if self.was_stopped_by_user or has_error:
                        self.root.after(0, lambda: self._play_stopped_sound("event"))
                    else:
                        self.root.after(0, lambda: self._play_complete_sound("event"))

    def _update_running_state(self):
        if self.is_running and self.bot:
            stats = self.bot.get_stats()
            if self.current_mode == "penguin":
                self._update_penguin_stats(stats)
            elif self.current_mode == "chaos":
                self._update_chaos_stats(stats)
                self._update_chaos_pause_controls()
            elif self.current_mode == "event":
                self._update_event_stats(stats)
            else:
                self._update_stats(stats)

            if "shop" in self._built_tabs:
                if self.current_mode == "shop" and self.bot.paused:
                    self.pause_label.config(text=i18n.tr("⏸️  일시정지 중"))
                    self.pause_btn.config(state=tk.DISABLED)
                    self.resume_btn.config(state=tk.NORMAL)
                else:
                    self.pause_label.config(text="")
                    self.pause_btn.config(state=tk.NORMAL if self.current_mode == "shop" else tk.DISABLED)
                    self.resume_btn.config(state=tk.DISABLED)
            self.root.after(500, self._update_running_state)

    def _pause_bot(self):
        with log_session(self.name, getattr(self, "current_mode", None)):
            if self.bot:
                self.bot.set_user_action("pause")
                if self.current_mode == 'chaos':
                    self._update_chaos_pause_controls()
                    return
                self.log("⏸️ 일시정지 요청됨")
                self.pause_label.config(text=i18n.tr("⏸️  일시정지 중"))
                self.pause_btn.config(state=tk.DISABLED)
                self.resume_btn.config(state=tk.NORMAL)

    def _resume_bot(self):
        with log_session(self.name, getattr(self, "current_mode", None)):
            if self.bot:
                if self.current_mode == 'chaos':
                    if not self.bot.paused:
                        return
                    self.bot.set_user_action('resume')
                    self._update_chaos_pause_controls()
                    return
                self.bot.set_user_action("resume")
                self.log("▶️ 재개 요청됨")
                self.pause_label.config(text="")
                self.pause_btn.config(state=tk.NORMAL)
                self.resume_btn.config(state=tk.DISABLED)

    def _stop_bot(self):
        with log_session(self.name, getattr(self, "current_mode", None)):
            if not self.is_running:
                return
            self.was_stopped_by_user = True
            if self.bot:
                self.bot.set_user_action("stop")
            if self.current_mode == "chaos":
                self._last_chaos_stats = None
                self._chaos_status_raw = "중지 처리 중…"
                self.chaos_status_label.config(text=i18n.tr(self._chaos_status_raw))
                self.chaos_stop_btn.config(state=tk.DISABLED)
                for name in ('chaos_pause_btn', 'chaos_resume_btn'):
                    button = getattr(self, name, None)
                    if button is not None:
                        button.config(state=tk.DISABLED)
                self.log("자동 탐사 중지 요청")
                return
            self.is_running = False
            if self.bot:
                stats = self.bot.get_stats()
                if self.current_mode == "penguin":
                    self.log(self._format_penguin_summary("펭귄 구매 중지", stats))
                elif self.current_mode == "event":
                    self._event_status_raw = "대기 중"
                    self.event_status_label.config(text=i18n.tr(self._event_status_raw))
                    self.log(self._format_event_summary("이벤트 자동화 중지", stats))
                elif stats.get("total_refreshes", 0) > 0:
                    self.log(self._format_stats_summary("⛔ 자동화 중지", stats))
                else:
                    self.log("⛔ 봇이 중지되었습니다.")

    def _is_tab_sound_enabled(self, tab_id=None) -> bool:
        target = tab_id or getattr(self, "current_mode", None) or "shop"
        var_name = {
            "shop": "shop_sound_var",
            "penguin": "penguin_sound_var",
            "chaos": "chaos_sound_var",
            "event": "event_sound_var",
        }.get(target)
        if not var_name:
            return True
        if var_name in self.__dict__:
            return bool(self.__dict__[var_name].get())
        saved = getattr(self, "_saved_session_data", None)
        if isinstance(saved, dict) and isinstance(saved.get(target), dict):
            if isinstance(saved[target].get("play_sound"), bool):
                return saved[target]["play_sound"]
        return True

    def _play_complete_sound(self, tab_id=None):
        if not self._is_tab_sound_enabled(tab_id):
            return
        played = False
        if winsound:
            try:
                winsound.Beep(2000, 300)
                winsound.Beep(2500, 400)
                played = True
            except Exception:
                pass
        if not played:
            self.root.bell()

    def _play_stopped_sound(self, tab_id=None):
        if not self._is_tab_sound_enabled(tab_id):
            return
        played = False
        if winsound:
            try:
                winsound.Beep(1200, 400)
                played = True
            except Exception:
                pass
        if not played:
            self.root.bell()

    def request_stop_for_close(self):
        with log_session(self.name):
            self.was_stopped_by_user = True
            if self.bot:
                self.bot.set_user_action("stop")
            self.is_running = False

    def cleanup_on_close(self):
        if getattr(self, "_ui_initialized", False) and hasattr(self, "_save_session_settings"):
            self._save_session_settings()
        with log_session(self.name):
            if self.adb_controller:
                self.adb_controller.disconnect()
                self.adb_controller = None
                logger.info("앱 종료 - 이 세션의 ADB 장치 연결을 해제했습니다.")

    def _disconnect_device(self):
        if self.backend_type_var.get() == "stove":
            self._disconnect_stove()
        else:
            self._disconnect_adb()

    def _disconnect_stove(self):
        with log_session(self.name):
            if self.is_running:
                messagebox.showwarning(i18n.tr("경고"), i18n.tr("봇이 실행 중일 때는 연결을 해제할 수 없습니다."))
                return
            if self.adb_controller:
                try:
                    self.adb_controller.close()
                except Exception:
                    pass
                self.adb_controller = None
            self.current_mode = None
            self._set_connection_status("● 연결 안됨", "#E53935")
            self._sync_connected_controls(connected=False)
            self.log("✅ STOVE 연결이 해제되었습니다.")

    def _disconnect_adb(self):
        with log_session(self.name):
            if self.is_running:
                messagebox.showwarning(i18n.tr("경고"), i18n.tr("봇이 실행 중일 때는 연결을 해제할 수 없습니다."))
                return
            if self.adb_controller:
                self.adb_controller.disconnect()
                self.adb_controller = None
            self.current_mode = None
            self._set_connection_status("● 연결 안됨", "#E53935")
            self._sync_connected_controls(connected=False)
            self.log("✅ ADB 연결이 해제되었습니다.")

    def _sync_connected_controls(self, connected: bool) -> None:
        if not self._ui_initialized:
            return
        self.connect_btn.config(state=tk.DISABLED if connected else tk.NORMAL)
        self.disconnect_btn.config(state=tk.NORMAL if connected else tk.DISABLED)
        for tab_id in list(self._built_tabs):
            self._sync_tab_control_states(tab_id, running=False)

    def _sync_tab_control_states(self, tab_id: str, running=None) -> None:
        if not self._ui_initialized or tab_id not in self._built_tabs:
            return
        if running is None:
            running = self.is_running
        state = tk.DISABLED if running else tk.NORMAL
        ready_state = tk.DISABLED if running else (tk.NORMAL if self.adb_controller else tk.DISABLED)

        if tab_id == "shop":
            self.start_btn.config(state=ready_state)
            self._update_continue_shop_button(running=running)
            self.test_btn.config(state=ready_state)
            is_shop_mode = self.current_mode == "shop"
            self.pause_btn.config(state=tk.NORMAL if running and is_shop_mode else tk.DISABLED)
            self.resume_btn.config(state=tk.DISABLED)
            self.stop_btn.config(state=tk.NORMAL if running else tk.DISABLED)
            self.macro_combo.config(state=tk.DISABLED if running else "readonly")
            self.pause_label.config(text="")
            for entry in (
                self.refresh_count_entry,
                self.sky_stone_budget_entry,
                self.mystic_medal_threshold,
                self.covenant_bookmark_threshold,
                self.friendship_point_threshold,
                self.purchase_button_threshold,
                self.buy_button_threshold,
                self.refresh_button_threshold,
            ):
                entry.config(state=state)
            if running:
                self.buy_count_entry.config(state=tk.DISABLED)
            else:
                self._update_macro_dependent_controls()
            self.friendship_point_checkbox.config(state=state)
            self.natural_refresh_checkbox.config(state=state)
            self._update_natural_refresh_controls()
        elif tab_id == "penguin":
            self.penguin_start_btn.config(state=ready_state)
            self.penguin_stop_btn.config(state=tk.NORMAL if running else tk.DISABLED)
            self.penguin_cycle_entry.config(state=state)
        elif tab_id == "chaos":
            self.chaos_start_btn.config(state=ready_state)
            self.chaos_stop_btn.config(state=tk.NORMAL if running and self.current_mode == "chaos" else tk.DISABLED)
            self._update_chaos_pause_controls(running)
            for combo in self.chaos_hero_combos.values():
                combo.config(state=tk.DISABLED if running else "readonly")
            for control in self.chaos_event_controls:
                control.config(state=state)
        elif tab_id == "event":
            self.event_start_btn.config(state=ready_state)
            self.event_stop_btn.config(state=tk.NORMAL if running and self.current_mode == "event" else tk.DISABLED)
            self.event_bag_interval_entry.config(state=state)
            self.event_auto_fever_checkbox.config(state=state)
            self.event_auto_upgrade_checkbox.config(state=state)
            self.event_auto_challenge_checkbox.config(state=state)
            self._update_event_upgrade_controls()
            self._update_event_challenge_controls()

    def _update_chaos_pause_controls(self, running=None):
        if not hasattr(self, 'chaos_pause_btn'):
            return
        running = (self.is_running if running is None else running) and self.current_mode == 'chaos' and self.bot is not None
        running = running and not getattr(self, 'was_stopped_by_user', False)
        paused = running and self.bot.paused
        requested = running and self.bot.pause_requested
        self.chaos_pause_btn.config(state=tk.NORMAL if running and not requested and not paused else tk.DISABLED)
        self.chaos_resume_btn.config(state=tk.NORMAL if paused else tk.DISABLED)

    def _set_running_ui(self, running):
        if not getattr(self, "_ui_initialized", False):
            if not running:
                self.current_mode = None
            return
        self.connect_btn.config(state=tk.DISABLED if running or self.adb_controller else tk.NORMAL)
        self.disconnect_btn.config(state=tk.DISABLED if running else (tk.NORMAL if self.adb_controller else tk.DISABLED))
        state = tk.DISABLED if running else tk.NORMAL
        self.debug_checkbox.config(state=state)
        self.mumu_checkbox.config(state=state if self.backend_type_var.get() != "stove" else tk.DISABLED)
        for tab_id in list(getattr(self, "_built_tabs", ())):
            self._sync_tab_control_states(tab_id, running=running)
        if not running:
            self.current_mode = None

    def _update_stats(self, stats):
        self._last_stats = stats
        completed_runs = stats.get("completed_runs", stats.get("total_refreshes", 0))
        sky_stone_usage = self._calculate_sky_stone_usage(stats)
        mystic_draws = self._calculate_draw_count(stats, "mystic_medal_bought")
        bookmark_draws = self._calculate_draw_count(stats, "covenant_bookmark_bought")
        self.total_refresh_label.config(text=str(completed_runs))
        self.mystic_label.config(text=str(stats.get("mystic_medal_bought", 0)))
        self.bookmark_label.config(text=str(stats.get("covenant_bookmark_bought", 0)))
        self.friendship_label.config(text=str(stats.get("friendship_point_bought", 0)))
        self.sky_stone_label.config(text=str(sky_stone_usage))
        self.bookmark_efficiency_label.config(text=self._format_draw_efficiency(bookmark_draws, sky_stone_usage))
        self.mystic_efficiency_label.config(text=self._format_draw_efficiency(mystic_draws, sky_stone_usage))

        if stats.get("start_time"):
            if stats.get("end_time"):
                elapsed = int(stats["end_time"] - stats["start_time"])
            else:
                elapsed = int(time.time() - stats["start_time"])
            hours = elapsed // 3600
            minutes = (elapsed % 3600) // 60
            seconds = elapsed % 60
            self.elapsed_time_label.config(text=f"{hours:02d}:{minutes:02d}:{seconds:02d}")
        else:
            self.elapsed_time_label.config(text="00:00:00")

        est_sec = stats.get("estimated_remaining_seconds")
        est_finish = stats.get("estimated_finish_time")
        if est_sec is not None and est_sec > 0 and not stats.get("end_time"):
            est_text = self._format_estimated_remaining(est_sec, est_finish)
            self.estimated_remaining_label.config(text=est_text)
        else:
            self.estimated_remaining_label.config(text="-")

    @staticmethod
    def _format_estimated_remaining(seconds: int, finish_ts=None) -> str:
        seconds = max(0, int(seconds))
        hours, rem = divmod(seconds, 3600)
        minutes, secs = divmod(rem, 60)
        if i18n.get_language() == "en":
            if hours > 0:
                dur = f"~{hours}h {minutes}m" if minutes else f"~{hours}h"
            elif minutes > 0:
                dur = f"~{minutes}m"
            else:
                dur = f"~{secs}s"
        else:
            if hours > 0:
                dur = f"약 {hours}시간 {minutes}분" if minutes else f"약 {hours}시간"
            elif minutes > 0:
                dur = f"약 {minutes}분"
            else:
                dur = f"약 {secs}초"
        if finish_ts:
            return f"{dur} ({time.strftime('%H:%M', time.localtime(finish_ts))})"
        return dur


    def _update_penguin_stats(self, stats):
        self.penguin_cycle_label.config(text=str(stats.get("cycles_completed", 0)))
        self.penguin_attempt_label.config(text=str(stats.get("purchase_attempts", 0)))
        self.penguin_purchase_label.config(text=str(stats.get("penguins_bought", 0)))

    def _update_event_stats(self, stats):
        self.event_bag_check_label.config(text=str(stats.get("bag_checks", 0)))
        self.event_bag_clear_label.config(text=str(stats.get("bag_clears", 0)))
        self.event_fever_label.config(text=str(stats.get("fever_activations", 0)))
        self.event_rest_skip_label.config(text=str(stats.get("fever_rest_skips", 0)))
        self.event_upgrade_label.config(text=str(stats.get("upgrades_completed", 0)))
        self.event_challenge_label.config(text=str(stats.get("challenges_started", 0)))
        next_sec = stats.get("next_bag_check_sec")
        if next_sec is None or not self.is_running:
            self.event_next_bag_label.config(text="-")
        else:
            minutes, seconds = divmod(max(0, int(next_sec)), 60)
            self.event_next_bag_label.config(text=f"{minutes:02d}:{seconds:02d}")


    def _format_stats_summary(self, title, stats):
        completed_runs = stats.get("completed_runs", stats.get("total_refreshes", 0))
        successful_refreshes = stats.get("successful_refreshes", max(completed_runs - 1, 0))
        mystic_count = stats.get("mystic_medal_bought", 0)
        bookmark_count = stats.get("covenant_bookmark_bought", 0)
        friendship_count = stats.get("friendship_point_bought", 0)
        sky_stone_usage = self._calculate_sky_stone_usage(stats)
        mystic_draws = self._calculate_draw_count(stats, "mystic_medal_bought")
        bookmark_draws = self._calculate_draw_count(stats, "covenant_bookmark_bought")
        elapsed = self._format_elapsed_seconds(stats.get("elapsed_time", 0))
        return (
            f"\n{'=' * 42}\n"
            f"{title}\n"
            f"- 진행 완료: {completed_runs}회\n"
            f"- 갱신 성공: {successful_refreshes}회\n"
            f"- 신비의 메달 구매: {mystic_count}개\n"
            f"- 성약의 책갈피 구매: {bookmark_count}개\n"
            f"- 우정 포인트 구매: {friendship_count}개\n"
            f"- 하늘석 사용량: {sky_stone_usage}개\n"
            f"- 신비의 메달 체감 효율: {self._format_draw_efficiency(mystic_draws, sky_stone_usage)}\n"
            f"- 성약의 책갈피 체감 효율: {self._format_draw_efficiency(bookmark_draws, sky_stone_usage)}\n"
            f"- 소요 시간: {elapsed}\n"
            f"{'=' * 42}"
        )

    def _calculate_sky_stone_usage(self, stats):
        reroll_count = stats.get("successful_refreshes")
        if reroll_count is None:
            completed_runs = stats.get("completed_runs", stats.get("total_refreshes", 0))
            reroll_count = max(completed_runs - 1, 0)
        try:
            reroll_count = int(reroll_count)
        except (TypeError, ValueError):
            reroll_count = 0
        return max(reroll_count, 0) * self.SKY_STONES_PER_REFRESH

    def _calculate_draw_count(self, stats, stat_key):
        try:
            purchase_count = int(stats.get(stat_key, 0))
        except (TypeError, ValueError):
            purchase_count = 0
        return max(purchase_count, 0)

    def _format_draw_efficiency(self, draw_count, sky_stone_usage):
        if sky_stone_usage <= 0 or draw_count <= 0:
            return "-"
        sky_stone_per_draw = sky_stone_usage / draw_count
        formatted_value = f"{sky_stone_per_draw:.2f}".rstrip("0").rstrip(".")
        return i18n.tr("1뽑당 {value}개", value=formatted_value)

    def _format_elapsed_seconds(self, seconds):
        try:
            seconds = int(seconds)
        except (TypeError, ValueError):
            seconds = 0
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        remaining_seconds = seconds % 60
        if hours:
            return f"{hours}시간 {minutes}분 {remaining_seconds}초"
        if minutes:
            return f"{minutes}분 {remaining_seconds}초"
        return f"{remaining_seconds}초"


    def _format_penguin_summary(self, title, stats):
        elapsed = self._format_elapsed_seconds(stats.get("elapsed_time", 0))
        return (
            f"\n{'=' * 42}\n"
            f"{title}\n"
            f"- 완료 사이클: {stats.get('cycles_completed', 0)}회\n"
            f"- 구매 시도: {stats.get('purchase_attempts', 0)}회\n"
            f"- 구매 완료: {stats.get('penguins_bought', 0)}회\n"
            f"- 소요 시간: {elapsed}\n"
            f"{'=' * 42}"
        )

    def _format_event_summary(self, title, stats):
        elapsed = self._format_elapsed_seconds(stats.get("elapsed_time", 0))
        return (
            f"\n{'=' * 42}\n"
            f"{title}\n"
            f"- 가방 확인: {stats.get('bag_checks', 0)}회\n"
            f"- 일괄 판매: {stats.get('bag_clears', 0)}회\n"
            f"- 피버 발동: {stats.get('fever_activations', 0)}회\n"
            f"- 휴식 대기: {stats.get('fever_rest_skips', 0)}회\n"
            f"- 업그레이드: {stats.get('upgrades_completed', 0)}회\n"
            f"- 도전하기: {stats.get('challenges_started', 0)}회\n"
            f"- 미션 수령: {stats.get('mission_claims', 0)}회\n"
            f"- 소요 시간: {elapsed}\n"
            f"{'=' * 42}"
        )


    def _test_image_matching(self):
        with log_session(self.name, "image_test"):
            if not self.adb_controller:
                messagebox.showerror(i18n.tr("오류"), i18n.tr("장치(ADB/STOVE)가 연결되지 않았습니다."))
                return
            if not self._ensure_stove_window_on_screen():
                return
            if self.is_running:
                messagebox.showwarning(i18n.tr("경고"), i18n.tr("봇이 실행 중일 때는 테스트할 수 없습니다."))
                return

            from tkinter import filedialog

            initial_dir = Path(__file__).parent.parent / "images"
            file_path = filedialog.askopenfilename(
                title=i18n.tr("테스트할 이미지 선택"),
                initialdir=str(initial_dir),
                filetypes=[
                    (i18n.tr("이미지 파일"), "*.png *.PNG *.jpg *.jpeg"),
                    (i18n.tr("모든 파일"), "*.*"),
                ],
            )
            if not file_path:
                return

            if self.app._cleanup_running or (getattr(self, 'image_test_thread', None) and self.image_test_thread.is_alive()):
                messagebox.showinfo(i18n.tr("누적 파일 정리"), i18n.tr("진행 중인 작업이 끝난 뒤 다시 시도하세요."))
                return
            self.image_test_thread = threading.Thread(target=self._run_image_test, args=(file_path,), daemon=True)
            self.image_test_thread.start()

    def _run_image_test(self, image_path):
        with log_session(self.name, "image_test"):
            import cv2

            try:
                logger.info("=" * 60)
                logger.info("🔍 이미지 매칭 테스트 시작")
                logger.info("📄 테스트 이미지: %s", Path(image_path).name)
                logger.info("=" * 60)

                self.runtime_dir.mkdir(parents=True, exist_ok=True)
                diagnostic_dir = Path(tempfile.mkdtemp(
                    prefix=time.strftime("image_test_%Y%m%d_%H%M%S_"),
                    dir=str(self.runtime_dir),
                ))
                screenshot_path = diagnostic_dir / "screenshot.png"
                if not self.adb_controller.screenshot(str(screenshot_path)):
                    logger.error("❌ 스크린샷 캡처에 실패하여 이미지 매칭 테스트를 중단합니다.")
                    return
                logger.info("📸 스크린샷 저장: %s", screenshot_path)

                screenshot = read_image(str(screenshot_path))
                if screenshot is None:
                    logger.error("❌ 스크린샷을 로드할 수 없습니다.")
                    return

                template_path = diagnostic_dir / ("template" + Path(image_path).suffix)
                shutil.copy2(image_path, template_path)
                matcher = ImageMatcher()
                template = matcher.load_template(image_path)
                if template is None:
                    logger.error("❌ 테스트 이미지를 로드할 수 없습니다: %s", image_path)
                    return

                if template.shape[2] == 4:
                    cv2.imencode('.png', template)[1].tofile(str(diagnostic_dir / 'masked_template.png'))
                    logger.info("문자 제외 마스크를 적용합니다. masked_template.png에서 비교 영역을 확인하세요.")

                logger.info("✅ 스크린샷 크기: %s", screenshot.shape)
                logger.info("✅ 템플릿 크기: %s", template.shape)
                logger.info("📁 진단 파일 보관: %s (원본 화면 및 사용한 템플릿)", diagnostic_dir)
                if (template.shape[0] > screenshot.shape[0]
                        or template.shape[1] > screenshot.shape[1]):
                    logger.error("❌ 템플릿이 스크린샷보다 큽니다. 해상도와 템플릿 크기를 확인하세요.")
                    return
                image_filename = Path(image_path).stem.lower()
                current_threshold = 0.8
                threshold_name = "기본"
                if "mystic_medal" in image_filename:
                    current_threshold = float(self.mystic_medal_threshold.get()) / 100.0
                    threshold_name = "신비의 메달"
                elif "covenant_bookmark" in image_filename:
                    current_threshold = float(self.covenant_bookmark_threshold.get()) / 100.0
                    threshold_name = "성약의 책갈피"
                elif "friendship_point" in image_filename:
                    current_threshold = float(self.friendship_point_threshold.get()) / 100.0
                    threshold_name = "우정 포인트"
                elif "purchase_button" in image_filename and "disabled" not in image_filename:
                    current_threshold = float(self.purchase_button_threshold.get()) / 100.0
                    threshold_name = "구입 버튼"
                elif "buy_button" in image_filename:
                    current_threshold = float(self.buy_button_threshold.get()) / 100.0
                    threshold_name = "구매 버튼"
                elif "refresh_button" in image_filename or "confirm_button" in image_filename:
                    current_threshold = float(self.refresh_button_threshold.get()) / 100.0
                    threshold_name = "갱신 버튼"

                logger.info("📊 현재 임계값 (%s): %s%%", threshold_name, int(current_threshold * 100))
                quantity_button = image_filename.startswith('purchase_button')
                if quantity_button:
                    logger.info("구입 버튼은 색상 대신 모양 점수를 표시합니다. 실제 구매 가능·완료 판정에는 수량과 같은 상품 확인을 함께 사용합니다.")
                result = matcher.match_template(screenshot, template, shape_only=quantity_button)
                _, max_val, _, max_loc = cv2.minMaxLoc(result)
                logger.info("🔍 다양한 임계값 테스트 결과:")
                for threshold in [0.99, 0.95, 0.92, 0.90, 0.85, 0.80, 0.75, 0.70]:
                    if max_val >= threshold:
                        logger.info("  ✅ 임계값 %s%%: 매칭 성공! (신뢰도: %.4f, 위치: %s)", int(threshold * 100), max_val, max_loc)
                    else:
                        logger.info("  ❌ 임계값 %s%%: 매칭 실패 (최대 신뢰도: %.4f)", int(threshold * 100), max_val)
                logger.info("📈 최대 매칭 신뢰도: %.4f (%s%%)", max_val, int(max_val * 100))
                if max_val >= current_threshold:
                    logger.info("✅ 현재 임계값(%s%%)으로 매칭 성공!", int(current_threshold * 100))
                    logger.info("📍 매칭 위치: %s", max_loc)
                else:
                    logger.warning("❌ 현재 임계값(%s%%)으로 매칭 실패", int(current_threshold * 100))
                    logger.warning("💡 %s", matching_failure_guidance(max_val))
                logger.info("=" * 60)
            except Exception as e:
                logger.error("테스트 중 오류 발생: %s", e, exc_info=True)
            finally:
                trim_records(self.runtime_dir, 'image_test')

    def log(self, message):
        logger.info(message)


class SecretShopGUI:
    """에픽세븐 비밀상점 봇 GUI"""

    def __init__(self, root):
        self.root = root
        self.window_title = APP_WINDOW_TITLE
        self.root.title(self.window_title)
        width = min(1180, max(320, self.root.winfo_screenwidth() - 60))
        height = min(920, max(240, self.root.winfo_screenheight() - 100))
        self.root.geometry(f"{width}x{height}")
        self.root.resizable(True, True)
        self.root.protocol("WM_DELETE_WINDOW", self._on_closing)
        self.is_closing = False
        self._cleanup_running = False
        self.update_in_progress = False
        self.update_plan = None
        self.remote_settings = {}
        self.macro_definitions = [self._default_macro_definition()]
        self.release_info = None
        self.prerelease_info = None
        self.release_check_running = False
        self.release_check_failed = False
        self.prerelease_check_failed = False
        self.release_check_complete = False
        self._active_update_release = None
        self.window_icon_image = None

        self._apply_modern_style()
        self._apply_window_icon()
        self.root_container = ttk.Frame(self.root, style="Root.TFrame", padding=(12, 12, 12, 12))
        self.root_container.pack(fill=tk.BOTH, expand=True)

        self.notebook = ttk.Notebook(self.root_container)
        self.notebook.pack(fill=tk.BOTH, expand=True)

        self.header_actions = ttk.Frame(self.root_container, style="Root.TFrame")
        self.gear_active = None
        self._create_language_selector()

        self.github_icon_image = create_github_icon_image(16)
        github_kwargs = {
            "text": "GitHub",
            "command": self._open_github_page,
            "style": "GitHub.TButton",
            "cursor": "hand2",
        }
        if self.github_icon_image is not None:
            github_kwargs["image"] = self.github_icon_image
            github_kwargs["compound"] = tk.LEFT
        self.github_button = ttk.Button(self.header_actions, **github_kwargs)
        self.github_button.pack(side=tk.LEFT, padx=(0, 6))

        self.support_button = ttk.Button(
            self.header_actions,
            text=i18n.tr("제작자 후원 · Buy Me a Coffee"),
            command=self._open_support_page,
            style="Support.TButton",
            cursor="hand2",
        )
        self.support_button.pack(side=tk.LEFT)
        self.header_actions.place(relx=1.0, y=8, anchor="ne")
        self.header_actions.lift()
        self.notebook.bind("<<NotebookTabChanged>>", self._on_main_tab_changed, add="+")

        self._logging_initialized = False
        self._last_saved_active_session = None
        saved_store = load_session_settings_store(SessionView._session_settings_path())
        saved_active = saved_store.get("active_session")
        initial_active_session = saved_active if saved_active in ("session_1", "session_2") else "session_1"

        self._restoring_session_tabs = True
        self.sessions = [
            SessionView(self, 1, self.notebook, defer_ui=(initial_active_session != "session_1")),
            SessionView(self, 2, self.notebook, defer_ui=(initial_active_session != "session_2")),
        ]
        for session in self.sessions:
            self.notebook.add(session.frame, text=i18n.tr(session.name))
        if ENABLE_GEAR_TAB:
            from .gear_export import GearTab
            self.gear_tab = GearTab(self)
        self._restore_active_session_tab()
        self._last_saved_active_session = initial_active_session
        self._restoring_session_tabs = False

        i18n.add_language_listener(self._on_language_changed)
        self.root.bind("<Destroy>", self._on_root_destroy, add="+")

        self._setup_logging()
        self._restore_update_settings()
        self._start_settings_update()
        self._start_release_check()

    def _on_root_destroy(self, event=None):
        if event is None or getattr(event, "widget", None) is self.root:
            i18n.remove_language_listener(self._on_language_changed)

    def _create_language_selector(self):
        self.language_var = tk.StringVar(master=self.root, value=i18n.get_language())
        self.lang_button = ttk.Menubutton(
            self.header_actions,
            text=i18n.get_language_button_text(),
            style="Language.TMenubutton",
            cursor="hand2",
        )
        self.language_menu = tk.Menu(self.lang_button, tearoff=False)
        for lang in i18n.SUPPORTED_LANGUAGES:
            self.language_menu.add_radiobutton(
                label=i18n.LANGUAGE_LABELS[lang], value=lang, variable=self.language_var,
                command=lambda code=lang: self._select_language(code),
            )
        self.lang_button.configure(menu=self.language_menu)
        self.lang_button.pack(side=tk.LEFT, padx=(0, 6))

    def _on_language_changed(self, lang: str):
        if hasattr(self, "gear_tab"):
            self.gear_tab.translate()
        if hasattr(self, "language_var"):
            self.language_var.set(lang)
        if hasattr(self, "lang_button"):
            self.lang_button.config(text=i18n.get_language_button_text(lang))
        if hasattr(self, "support_button"):
            self.support_button.config(text=i18n.tr("제작자 후원 · Buy Me a Coffee"))
        for session in getattr(self, "sessions", []):
            if hasattr(self, "notebook"):
                try:
                    self.notebook.tab(session.frame, text=i18n.tr(session.name))
                except Exception:
                    pass
            if getattr(session, "_ui_initialized", True):
                if hasattr(session, "_apply_language_feature_support"):
                    session._apply_language_feature_support(lang)
                if hasattr(session, "apply_ui_language"):
                    session.apply_ui_language(lang)

    def _select_language(self, lang: str):
        if lang not in i18n.SUPPORTED_LANGUAGES or lang == i18n.get_language():
            return
        i18n.set_language(lang)
        logger.info("언어가 변경되었습니다: %s", lang)

    def _restore_active_session_tab(self):
        try:
            store = load_session_settings_store(SessionView._session_settings_path())
            active_session = store.get("active_session")
            for session in self.sessions:
                if session.session_id == active_session:
                    self.notebook.select(session.frame)
                    break
        except Exception:
            logger.exception("마지막 선택 세션 복원 실패")

    def _save_active_session_tab(self, *, force: bool = False):
        if getattr(self, "_restoring_session_tabs", False) or not hasattr(self, "sessions"):
            return
        try:
            selected = str(self.notebook.select())
            for session in self.sessions:
                if str(session.frame) == selected:
                    if not force and session.session_id == getattr(self, "_last_saved_active_session", None):
                        break
                    update_active_session(SessionView._session_settings_path(), session.session_id)
                    self._last_saved_active_session = session.session_id
                    break
        except Exception:
            logger.exception("마지막 선택 세션 저장 실패")

    def _on_main_tab_changed(self, _event=None):
        if hasattr(self, "header_actions"):
            self.header_actions.lift()
        self.support_button.lift()
        if hasattr(self, "lang_button"):
            self.lang_button.lift()
        for session in getattr(self, "sessions", []):
            if hasattr(session, "_hide_disabled_tab_tooltip"):
                session._hide_disabled_tab_tooltip()
        selected = self.notebook.select()
        if selected:
            tab_widget = self.notebook.nametowidget(selected)
            for session in getattr(self, "sessions", []):
                if session.frame == tab_widget:
                    if hasattr(session, "ensure_ui_built"):
                        session.ensure_ui_built()
                    self.root.after_idle(session._resize_mode_tab)
                    break
        self._save_active_session_tab()

    def _apply_window_icon(self):
        resource_root = get_resource_root()
        taskbar_icon_path = resource_root / "assets" / "icons" / "app_icon_multi_size.ico"

        if taskbar_icon_path.exists():
            try:
                self.root.iconbitmap(default=str(taskbar_icon_path))
            except Exception as exc:
                logger.warning("기본 창 아이콘을 적용하지 못했습니다: %s", exc)

        self.window_icon_image = load_window_icon_image(taskbar_icon_path)
        if self.window_icon_image is None:
            return
        try:
            self.root.iconphoto(True, self.window_icon_image)
        except Exception as exc:
            logger.warning("창 아이콘을 적용하지 못했습니다: %s", exc)

    def _apply_modern_style(self):
        style = ttk.Style(self.root)
        if "clam" in style.theme_names():
            style.theme_use("clam")

        colors = {
            "bg": "#efe7dc",
            "surface": "#fbf6ee",
            "surface_alt": "#f6efe6",
            "ink": "#2f261f",
            "muted": "#776554",
            "line": "#d8c7b3",
            "accent": "#7a5c3e",
            "accent_hover": "#8c6b4a",
            "accent_soft": "#e8dbc8",
            "success": "#4f6f52",
            "warning": "#b77932",
        }
        self.palette = colors

        font_main = ("맑은 고딕", 10)
        font_bold = ("맑은 고딕", 10, "bold")
        style.configure(".", font=font_main, background=colors["bg"], foreground=colors["ink"])
        self.root.configure(background=colors["bg"])
        self.root.option_add("*Font", font_main)

        style.configure("Root.TFrame", background=colors["bg"])
        style.configure("Root.TLabel", background=colors["bg"], foreground=colors["ink"])
        style.configure("App.TFrame", background=colors["bg"])
        style.configure("CardInner.TFrame", background=colors["surface"])

        style.configure("Badge.TLabel", background=colors["accent_soft"], foreground=colors["accent"], font=font_bold, padding=(12, 5))
        style.configure("StatusMuted.TLabel", background=colors["surface"], foreground=colors["muted"], font=font_main)
        style.configure("StatusInline.TLabel", background=colors["surface"], foreground=colors["muted"], font=("맑은 고딕", 9))
        style.configure("StatValue.TLabel", background=colors["surface"], foreground=colors["accent"], font=("Georgia", 12, "bold"))

        style.configure("TLabel", background=colors["surface"], foreground=colors["ink"])
        style.configure("TFrame", background=colors["bg"])
        style.configure(
            "Card.TFrame",
            background=colors["surface"],
            bordercolor=colors["line"],
            borderwidth=1,
            relief="solid",
        )
        style.configure(
            "Card.TLabelframe",
            background=colors["surface"],
            bordercolor=colors["line"],
            borderwidth=1,
            relief="solid",
        )
        style.configure(
            "Card.TLabelframe.Label",
            background=colors["surface"],
            foreground=colors["accent"],
            font=("맑은 고딕", 10, "bold"),
        )
        style.configure("TLabelframe", background=colors["surface"], bordercolor=colors["line"], borderwidth=1, relief="solid")
        style.configure("TLabelframe.Label", background=colors["surface"], foreground=colors["accent"], font=("맑은 고딕", 10, "bold"))

        style.configure("TNotebook", background=colors["bg"], borderwidth=0, tabmargins=(0, 0, 0, 0))
        style.configure(
            "TNotebook.Tab",
            background=colors["surface_alt"],
            foreground=colors["muted"],
            padding=(14, 6),
            borderwidth=0,
        )
        style.map(
            "TNotebook.Tab",
            background=[
                ("disabled", colors["bg"]),
                ("selected", colors["surface"]),
                ("active", colors["accent_soft"]),
            ],
            foreground=[
                ("disabled", "#b8aa9b"),
                ("selected", colors["accent"]),
                ("active", colors["ink"]),
            ],
            padding=[("selected", (20, 10)), ("!selected", (14, 6))],
            font=[("selected", ("맑은 고딕", 10, "bold")), ("!selected", ("맑은 고딕", 9))],
        )

        style.configure(
            "TButton",
            background=colors["surface_alt"],
            foreground=colors["ink"],
            bordercolor=colors["line"],
            borderwidth=1,
            focusthickness=0,
            padding=(11, 6),
        )
        style.map(
            "TButton",
            background=[("active", colors["surface"]), ("disabled", colors["surface_alt"])],
            foreground=[("disabled", "#a79888")],
            bordercolor=[("active", colors["accent_soft"])],
        )
        support_bg = "#45382d"
        support_hover = "#59493b"
        style.configure(
            "Support.TButton",
            background=support_bg,
            foreground="#ffffff",
            bordercolor=support_bg,
            lightcolor=support_bg,
            darkcolor=support_bg,
            borderwidth=1,
            focusthickness=0,
            font=("맑은 고딕", 9, "bold"),
            padding=(10, 4),
        )
        style.map(
            "Support.TButton",
            background=[("active", support_hover), ("disabled", colors["surface_alt"])],
            foreground=[("disabled", "#a79888"), ("active", "#ffffff")],
            bordercolor=[("active", support_hover), ("disabled", colors["line"])],
            lightcolor=[("active", support_hover)],
            darkcolor=[("active", support_hover)],
        )
        github_bg = "#24292f"
        github_hover = "#32383f"
        style.configure(
            "GitHub.TButton",
            background=github_bg,
            foreground="#ffffff",
            bordercolor=github_bg,
            lightcolor=github_bg,
            darkcolor=github_bg,
            borderwidth=1,
            focusthickness=0,
            font=("맑은 고딕", 9, "bold"),
            padding=(10, 4),
        )
        style.map(
            "GitHub.TButton",
            background=[("active", github_hover), ("disabled", colors["surface_alt"])],
            foreground=[("disabled", "#a79888"), ("active", "#ffffff")],
            bordercolor=[("active", github_hover), ("disabled", colors["line"])],
            lightcolor=[("active", github_hover)],
            darkcolor=[("active", github_hover)],
        )
        lang_bg = "#35302c"
        lang_hover = "#4a443e"
        style.configure(
            "Language.TMenubutton",
            background=lang_bg,
            foreground="#ffffff",
            arrowcolor="#ffffff",
            bordercolor=lang_bg,
            lightcolor=lang_bg,
            darkcolor=lang_bg,
            borderwidth=1,
            focusthickness=0,
            font=("맑은 고딕", 9, "bold"),
            padding=(10, 4),
        )
        style.map(
            "Language.TMenubutton",
            background=[("active", lang_hover), ("disabled", colors["surface_alt"])],
            foreground=[("disabled", "#a79888"), ("active", "#ffffff")],
            bordercolor=[("active", lang_hover), ("disabled", colors["line"])],
            lightcolor=[("active", lang_hover)],
            darkcolor=[("active", lang_hover)],
        )
        style.configure(
            "Accent.TButton",
            background=colors["accent"],
            foreground="#fffaf3",
            bordercolor=colors["accent"],
            padding=(13, 7),
        )
        style.map(
            "Accent.TButton",
            background=[("active", colors["accent_hover"]), ("disabled", "#b8aa9b")],
            foreground=[("disabled", "#f7f1e8")],
            bordercolor=[("active", colors["accent_hover"])],
        )
        style.configure(
            "Secondary.TButton",
            background=colors["surface_alt"],
            foreground=colors["ink"],
            bordercolor=colors["line"],
            padding=(11, 7),
        )
        style.map(
            "Secondary.TButton",
            background=[("active", colors["accent_soft"]), ("disabled", colors["surface_alt"])],
            foreground=[("disabled", "#a79888")],
        )

        style.configure(
            "TEntry",
            fieldbackground="#fffdf9",
            background="#fffdf9",
            foreground=colors["ink"],
            insertcolor=colors["ink"],
            bordercolor=colors["line"],
            lightcolor=colors["line"],
            darkcolor=colors["line"],
            padding=6,
        )
        style.configure(
            "TCombobox",
            fieldbackground="#fffdf9",
            background="#fffdf9",
            foreground=colors["ink"],
            bordercolor=colors["line"],
            lightcolor=colors["line"],
            darkcolor=colors["line"],
            padding=6,
            arrowsize=14,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", "#fffdf9"), ("disabled", colors["surface_alt"])],
            background=[("readonly", "#fffdf9"), ("disabled", colors["surface_alt"])],
            foreground=[("disabled", "#a79888")],
        )

        # Checkbutton 커스텀 인디케이터 (체크 시 clam 기본 'X' 대신 꽉찬 검정 네모 적용)
        self._checkbox_images = self._create_checkbox_indicators(colors)
        try:
            style.element_create(
                "SquareCheck.indicator",
                "image",
                self._checkbox_images["off"],
                ("disabled selected", self._checkbox_images["on_disabled"]),
                ("disabled", self._checkbox_images["off_disabled"]),
                ("active selected", self._checkbox_images["on_active"]),
                ("active !selected", self._checkbox_images["off_active"]),
                ("selected", self._checkbox_images["on"]),
                padding=(0, 0, 5, 0),
            )
            style.layout(
                "TCheckbutton",
                [
                    (
                        "Checkbutton.padding",
                        {
                            "sticky": "nswe",
                            "children": [
                                ("SquareCheck.indicator", {"side": "left", "sticky": ""}),
                                (
                                    "Checkbutton.focus",
                                    {
                                        "side": "left",
                                        "sticky": "w",
                                        "children": [("Checkbutton.label", {"sticky": "nswe"})],
                                    },
                                ),
                            ],
                        },
                    )
                ],
            )
        except Exception as exc:
            logger.warning("체크박스 인디케이터 스타일 적용 실패: %s", exc)

        style.configure("TCheckbutton", background=colors["surface"], foreground=colors["ink"])

    def _create_checkbox_indicators(self, colors):
        def _make_square(fill_color, outline_color, size=13, is_checked=False, inner_color=None):
            im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            d = ImageDraw.Draw(im)
            d.rectangle([0, 0, size - 1, size - 1], fill=fill_color, outline=outline_color, width=1)
            if is_checked:
                # 테두리 안쪽에 1px 여백을 두고 내부 네모를 채워 체크된 느낌 연출
                margin = 2
                inner_fill = inner_color or outline_color
                d.rectangle([margin, margin, size - 1 - margin, size - 1 - margin], fill=inner_fill)
            return ImageTk.PhotoImage(im)

        return {
            "off": _make_square(colors.get("surface", "#ffffff"), colors.get("muted", "#776554")),
            "on": _make_square(colors.get("surface", "#ffffff"), colors.get("ink", "#2f261f"), is_checked=True, inner_color="#1a1a1a"),
            "off_active": _make_square("#fdfbf7", colors.get("ink", "#2f261f")),
            "on_active": _make_square("#fdfbf7", colors.get("ink", "#2f261f"), is_checked=True, inner_color="#000000"),
            "off_disabled": _make_square(colors.get("surface_alt", "#f6efe6"), colors.get("line", "#c4b5a5")),
            "on_disabled": _make_square(colors.get("surface_alt", "#f6efe6"), colors.get("line", "#c4b5a5"), is_checked=True, inner_color=colors.get("muted", "#8c7b6c")),
        }

    def _cleanup_logs(self, manual=False):
        title = i18n.tr("누적 파일 정리")
        if self._cleanup_running:
            if manual:
                messagebox.showinfo(title, i18n.tr("진행 중인 작업이 끝난 뒤 다시 시도하세요."))
            return
        if manual:
            if self.__dict__.get("gear_active") is not None:
                messagebox.showinfo(title, i18n.tr("진행 중인 작업이 끝난 뒤 다시 시도하세요."))
                return
            for session in self.sessions:
                threads = (session.bot_thread, getattr(session, 'image_test_thread', None))
                if session.is_running or any(t and t.is_alive() for t in threads) or self.update_in_progress:
                    messagebox.showinfo(title, i18n.tr("진행 중인 작업이 끝난 뒤 다시 시도하세요."))
                    return
            if not messagebox.askyesno(title, i18n.tr(
                    "모든 세션의 탐사 기록, 미확인 이벤트, 오류 보고서, 이미지 테스트, 장비 진단 파일 및 이전 로그 파일을 삭제할까요? 현재 로그와 설정, 장비 추출 결과는 유지됩니다."),
                    default=messagebox.NO):
                return
        self._cleanup_running = True
        for session in self.sessions:
            session._clearing_records = manual
        root = log_root()

        def finish(result):
            self._cleanup_running = False
            for session in self.sessions:
                session._clearing_records = False
            if manual and not self.is_closing:
                messagebox.showinfo(title, i18n.tr(
                    "파일 {count}개 정리 · {size:.1f} MB 확보 · 건너뛴 항목 {skipped}개",
                    count=result.files, size=result.bytes_removed / 1024**2, skipped=result.skipped))

        def worker():
            try:
                result = cleanup_logs(root, clear=manual)
            except Exception:
                logger.exception("누적 파일 정리 실패")
                result = CleanupResult(skipped=1)
            logger.info("누적 파일 정리 완료: %d개, %.1f MiB, 건너뜀 %d개",
                        result.files, result.bytes_removed / 1024**2, result.skipped)
            if not self.is_closing:
                self.root.after(0, finish, result)

        threading.Thread(target=worker, daemon=True).start()

    def _setup_logging(self):
        self._logging_initialized = True
        root_logger = logging.getLogger()
        root_logger.setLevel(logging.INFO)
        for handler in root_logger.handlers[:]:
            root_logger.removeHandler(handler)
            if isinstance(handler, (BotLogHandler, ModuleLogHandler)):
                handler.close()
        root_logger.addFilter(SessionContextFilter())

        for session in self.sessions:
            if getattr(session, "_ui_initialized", True):
                session.add_log_handler()

        root = log_root()
        log_file = root / "system" / "bot.log"
        log_file.parent.mkdir(exist_ok=True)
        file_handler = BotLogHandler(log_file)
        file_handler.addFilter(SessionContextFilter())
        file_handler.setFormatter(logging.Formatter("%(asctime)s - [%(session_name)s] - %(levelname)s - %(message)s"))
        file_handler.addFilter(lambda record: not getattr(record, 'mode', None))
        root_logger.addHandler(file_handler)
        modules = ModuleLogHandler(root, {s.name: s.session_id for s in self.sessions})
        modules.addFilter(SessionContextFilter())
        modules.setFormatter(file_handler.formatter)
        root_logger.addHandler(modules)
        logger.info("로그 폴더: %s", root)
        logger.info("앱 실행 시작 — 구동 앱 버전: v%s", APP_VERSION)

    def _default_macro_definition(self):
        return {
            "id": "secret_shop",
            "name": "비밀상점 갱신",
            "description": "신비의 메달과 성약의 책갈피를 찾고 구매합니다.",
            "runner": "secret_shop",
            "steps": [],
        }

    def _start_settings_update(self):
        thread = threading.Thread(target=self._load_settings_update, daemon=True)
        thread.start()

    def _sync_release_sessions(self):
        for session in self.sessions:
            if getattr(session, "_ui_initialized", True):
                session._sync_release_status()

    def _start_release_check(self, manual=False):
        if self.is_closing or self.release_check_running or self.update_in_progress:
            return
        self.release_check_running = True
        self.release_check_complete = False
        self._sync_release_sessions()
        logger.info("업데이트 확인 시작 (%s, v%s)", "수동" if manual else "자동", APP_VERSION)
        thread = threading.Thread(target=self._load_release_update, daemon=True)
        thread.start()

    def _load_settings_update(self):
        updater = RemoteScriptUpdater()
        config, source = updater.load()
        if not config:
            logger.info("자동 설정 업데이트: 기본 내장값을 사용합니다.")
            return
        self.root.after(0, lambda: self._apply_settings_update(config, source))

    def _load_release_update(self):
        try:
            stable, pre = check_updates()
        except Exception:
            logger.exception("업데이트 확인 중 예기치 않은 오류")
            stable = pre = ChannelResult(failed=True)
        if not self.is_closing:
            self.root.after(0, self._apply_release_update, stable, pre)

    def _apply_settings_update(self, config, source):
        if self.is_closing:
            return

        self.remote_settings = config
        macros = config.get("macros", [])
        self.macro_definitions = macros if isinstance(macros, list) and macros else [self._default_macro_definition()]

        gui_config = config.get("gui", {})
        if isinstance(gui_config, dict) and gui_config.get("window_title"):
            self.window_title = resolve_window_title(gui_config["window_title"])
            self.root.title(self.window_title)

        for session in self.sessions:
            if getattr(session, "_ui_initialized", True):
                session.apply_settings_update(config)
            else:
                session._pending_remote_config = config
        if getattr(self, '_updated_settings', None) is not None:
            self._apply_update_settings(self._updated_settings)
            self._updated_settings = None

        version = config.get("script_version", config.get("config_version", "unknown"))
        logger.info("원격 스크립트 동기화 완료 (%s, 버전: %s)", source, version)

    def _apply_release_update(self, stable, pre):
        if self.is_closing:
            return

        self.release_check_running = False
        self.release_check_complete = True
        self.release_check_failed = stable.failed
        self.prerelease_check_failed = pre.failed
        self.release_info = stable.update
        self.prerelease_info = pre.update
        self._sync_release_sessions()

        for channel, result in (("릴리즈", stable), ("프리릴리즈", pre)):
            if result.failed:
                from .runtime_diagnostics import diagnostic_logger
                diagnostic_logger('updater').warning('%s 확인 실패 (v%s)', channel, APP_VERSION)
            else:
                logger.info("%s 확인 완료: %s", channel, result.update.version if result.update else "새 버전 없음")

        target = stable.update or pre.update
        if target:
            self._request_app_update(target)

    def _request_app_update(self, release=None):
        if self.__dict__.get("gear_active") is not None:
            return
        target_release = release if release is not None else getattr(self, "release_info", None)
        if self.is_closing or self.update_in_progress or not target_release:
            return
        if not getattr(sys, 'frozen', False):
            self._open_release_page(target_release)
            return
        try:
            release_assets(target_release)
            try:
                resolve_updater_executable(Path(sys.executable).parent)
            except ValueError:
                raise ValueError(i18n.tr('자동 업데이트 프로그램이 없습니다. 이번 버전은 수동 설치해 주세요.'))
        except ValueError as exc:
            from .runtime_diagnostics import diagnostic_logger, update_failure_hint
            update_logger = diagnostic_logger('updater')
            update_logger.exception('Update preflight failed')
            if messagebox.askyesno(
                i18n.tr('자동 업데이트 안내'),
                i18n.tr('{error}\n\n다운로드 페이지를 여시겠습니까?', error=i18n.tr(str(exc)) + '\n\n' + update_failure_hint(update_logger, i18n.tr)),
                parent=self.root,
            ):
                self._open_release_page(target_release)
            return
        if not UpdateConfirmationDialog(self.root, target_release, APP_VERSION,
                                        lambda r=target_release: self._open_release_page(r)).confirmed:
            return
        if getattr(target_release, 'prerelease', False):
            if not messagebox.askyesno(
                i18n.tr('프리릴리즈 최종 확인'),
                i18n.tr(
                    '프리릴리즈({version})는 테스트 버전으로 예기치 않은 오류나 동작 불안정이 발생할 수 있습니다.\n정말로 이 프리릴리즈로 업데이트하고 재시작하시겠습니까?',
                    version=target_release.version,
                ),
                icon='warning',
                default='no',
                parent=self.root,
            ):
                return
        self._active_update_release = target_release
        self.update_in_progress = True
        self.update_window = tk.Toplevel(self.root)
        self.update_window.title(i18n.tr('앱 업데이트'))
        self.update_window.transient(self.root)
        self.update_window.protocol('WM_DELETE_WINDOW', lambda: None)
        self.update_window.grab_set()
        self.update_status = ttk.Label(self.update_window, text=i18n.tr('다운로드 준비 중...'), padding=24)
        self.update_status.pack()
        self.update_progress = ttk.Progressbar(self.update_window, mode='indeterminate', length=320)
        self.update_progress.pack(padx=24, pady=(0,24))
        self.update_progress.start()
        threading.Thread(target=self._download_app_update, daemon=True).start()

    def _download_app_update(self):
        try:
            target_release = getattr(self, '_active_update_release', None) or self.release_info
            plan = prepare_update(target_release, Path(sys.executable).parent,
                lambda text: self.root.after(0, lambda value=text: self.update_status.configure(text=value)))
            self.root.after(0, lambda: self._app_update_downloaded(plan))
        except Exception as exc:
            logger.exception('앱 업데이트 준비 실패')
            self.root.after(0, lambda error=str(exc): self._app_update_failed(error))

    def _app_update_failed(self, error):
        from .runtime_diagnostics import diagnostic_logger, update_failure_hint
        update_logger = diagnostic_logger('updater')
        update_logger.error('GUI update failed: %s', error)
        self.update_in_progress = False
        self.update_plan = None
        self.update_progress.stop()
        self.update_window.grab_release()
        self.update_window.destroy()
        messagebox.showerror(i18n.tr('업데이트 실패'),
            i18n.tr('{error}\n\n현재 버전은 그대로 사용할 수 있습니다.', error=i18n.tr(str(error)))
            + '\n\n' + update_failure_hint(update_logger, i18n.tr),
            parent=self.root)

    def _app_update_downloaded(self, plan):
        self.update_plan = plan
        self.update_status.configure(text=i18n.tr('봇 중지 및 업데이트 준비 중...'))
        for session in self.sessions:
            if session.is_running or (session.bot_thread and session.bot_thread.is_alive()):
                session.request_stop_for_close()
        self._finish_app_update()

    def _finish_app_update(self):
        if any(s.bot_thread and s.bot_thread.is_alive() for s in self.sessions):
            self.root.after(300, self._finish_app_update)
            return
        try:
            self._save_update_settings()
            self.update_worker = launch_update(self.update_plan)
            self.update_worker_deadline = time.monotonic() + 30
            self._wait_update_worker()
        except Exception as exc:
            self._app_update_failed(str(exc))

    def _wait_update_worker(self):
        if self.update_worker.poll() is not None:
            self._app_update_failed('파일 교체 프로그램을 시작하지 못했습니다.')
        elif (self.update_plan.parent / 'worker-ready').exists():
            self.is_closing = True
            self._finish_closing()
        elif time.monotonic() > self.update_worker_deadline:
            self.update_worker.terminate()
            self._app_update_failed('파일 교체 프로그램 시작 시간이 초과되었습니다.')
        else:
            self.root.after(200, self._wait_update_worker)

    @staticmethod
    def _update_variables(session):
        def walk(value, path):
            if isinstance(value, (tk.Variable, ttk.Entry, tk.Entry)):
                yield path, value
            elif isinstance(value, dict):
                for key, child in value.items():
                    yield from walk(child, path + '/' + str(key))
            elif isinstance(value, (tuple, list)):
                for index, child in enumerate(value):
                    yield from walk(child, path + '/' + str(index))
        for key, value in vars(session).items():
            yield from walk(value, key)

    def _save_update_settings(self):
        path = Path(sys.executable).parent / 'updates/app-update-settings.json'
        path.parent.mkdir(exist_ok=True)
        values = [{key: var.get() for key, var in self._update_variables(s)} for s in self.sessions]
        payload = {
            'sessions': values,
            'language': i18n.get_language(),
        }
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')

    def _restore_update_settings(self):
        if not getattr(sys, 'frozen', False):
            return
        path = Path(sys.executable).parent / 'updates/app-update-settings.json'
        if not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(raw, dict) and 'sessions' in raw:
                values = raw['sessions']
                lang = raw.get('language')
                if lang:
                    i18n.set_language(lang)
            else:
                values = raw
            self._apply_update_settings(values)
            # Remote defaults arrive asynchronously; restore user choices after them too.
            self._updated_settings = values
            path.unlink()
        except Exception:
            logger.exception('업데이트 이전 설정 복원 실패')

    def _apply_update_settings(self, values):
        for session, saved in zip(self.sessions, values):
            if not getattr(session, "_ui_initialized", True):
                continue
            for key, var in self._update_variables(session):
                if key not in saved:
                    continue
                if isinstance(var, ttk.Combobox):
                    if saved[key] in var.cget('values'):
                        var.set(saved[key])
                elif isinstance(var, tk.Variable):
                    var.set(saved[key])
                else:
                    state = var.cget('state')
                    var.configure(state='normal')
                    var.delete(0, tk.END)
                    var.insert(0, saved[key])
                    var.configure(state=state)
            session._update_macro_dependent_controls()
            session._check_chaos_hero_cost_warning()
            session._restore_chaos_preset()
            if hasattr(session, "_restore_session_settings") and hasattr(session, "mode_notebook"):
                session._restore_session_settings()

    def _open_github_page(self):
        try:
            if webbrowser.open(GITHUB_URL):
                return
        except Exception as exc:
            logger.warning("GitHub 페이지를 열지 못했습니다: %s", exc)
        messagebox.showerror(
            i18n.tr("GitHub 페이지 열기 실패"),
            i18n.tr(
                "기본 브라우저를 열지 못했습니다.\n아래 주소를 브라우저에 입력해 주세요.\n\n{url}",
                url=GITHUB_URL,
            ),
            parent=self.root,
        )

    def _open_support_page(self):
        try:
            if webbrowser.open(SUPPORT_URL):
                return
        except Exception as exc:
            logger.warning("후원 페이지를 열지 못했습니다: %s", exc)
        messagebox.showerror(
            i18n.tr("후원 페이지 열기 실패"),
            i18n.tr(
                "기본 브라우저를 열지 못했습니다.\n아래 주소를 브라우저에 입력해 주세요.\n\n{url}",
                url=SUPPORT_URL,
            ),
            parent=self.root,
        )

    def _open_release_page(self, release=None):
        target = release if release is not None else getattr(self, "release_info", None)
        if not target or not target.url:
            return
        try:
            webbrowser.open(target.url)
        except Exception as exc:
            logger.error("릴리즈 페이지를 열지 못했습니다: %s", exc)

    def is_device_in_use(self, device_id, requester):
        for session in self.sessions:
            if session is requester or not session.adb_controller:
                continue
            if session.adb_controller.device_id == device_id:
                return True
        return False

    def _on_closing(self):
        if self.__dict__.get("gear_active") is not None:
            self.notebook.select(self.gear_tab.panel)
            self.gear_tab.close(exit_app=True)
            return
        if self.update_in_progress:
            return
        if self.is_closing:
            return

        running_sessions = [session for session in self.sessions if session.is_running]
        if running_sessions:
            names = ", ".join(i18n.tr(session.name) for session in running_sessions)
            if not messagebox.askokcancel(
                i18n.tr("종료"),
                i18n.tr("{names} 매크로가 실행 중입니다. 정말로 종료하시겠습니까?", names=names),
            ):
                return
            for session in running_sessions:
                session.request_stop_for_close()

        self.is_closing = True
        self._finish_closing()

    def _finish_closing(self):
        if any(session.bot_thread and session.bot_thread.is_alive() for session in self.sessions):
            self.root.after(300, self._finish_closing)
            return

        for session in self.sessions:
            session.cleanup_on_close()
        self._save_active_session_tab()
        try:
            cleanup_adb = ADBController()
            cleanup_adb.kill_server()
            logger.info("프로그램 종료 - ADB 서버를 종료했습니다.")
        except Exception as e:
            logger.error("ADB 서버 종료 중 오류: %s", e)
        self.root.destroy()


def run_gui(update_ready=None):
    """GUI 실행"""
    root = tk.Tk()
    if sv_ttk:
        sv_ttk.set_theme("light")
    app = SecretShopGUI(root)
    root.after_idle(app._cleanup_logs)
    if update_ready is not None:
        root.after(500, lambda: Path(update_ready).write_text('ready', encoding='ascii'))
    root.mainloop()
