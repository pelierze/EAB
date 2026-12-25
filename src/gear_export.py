"""User-initiated EAB export for BlueStacks or STOVE PC client."""
from collections import Counter
import csv
import ctypes
import io
import http.client
import sys
from datetime import datetime
import json
import os
from pathlib import Path
import queue
import re
import struct
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import unicodedata

from tools import gear_pktmon
from . import i18n
from .log_paths import log_root
from .gear_access import RegistrationError, ensure_registered, post_gear
from .gear_catalog_sync import refresh_catalog
from .gear_format import (
    active_set_labels_ko,
    hero_display_name,
    ingame_equipment_score,
    optimizer_export,
    summarize_skipped,
)


def tr(ko, en):
    return en if i18n.get_language() == "en" else ko


def admin():
    return os.name == "nt" and bool(ctypes.windll.shell32.IsUserAnAdmin())


EMULATOR_EXES = gear_pktmon.EMULATOR_EXES
STOVE_EXES = gear_pktmon.STOVE_EXES
PLAYER_EXES_LOWER = gear_pktmon.PLAYER_EXES


def player_entries():
    result = subprocess.run(
        [str(gear_pktmon.SYSTEM / "tasklist.exe"), "/FO", "CSV", "/NH"],
        capture_output=True, timeout=6, creationflags=gear_pktmon.HIDDEN, check=True)
    entries = []
    for row in csv.reader(result.stdout.decode("ascii", "ignore").splitlines()):
        if len(row) > 1 and row[1].isdigit():
            exe = row[0].lower()
            if exe in PLAYER_EXES_LOWER:
                entries.append((int(row[1]), exe))
    return entries


def players():
    return [pid for pid, _ in player_entries()]


_LOCAL_ADB_RE = re.compile(r"(emulator-|127\.0\.0\.1:|localhost:|\[::1\]:)([0-9]{1,5})", re.IGNORECASE)


def parse_local_adb_port(serial):
    match = _LOCAL_ADB_RE.fullmatch(serial or "")
    if not match:
        return None
    port = int(match[2]) + int(match[1].lower() == "emulator-")
    return port if 1 <= port <= 65535 else None


def save_gear_error_log(event, details):
    """Best-effort non-identifying diagnostic JSON under logs/gear/."""
    try:
        folder = log_root(gear_dir().parent) / "gear"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / datetime.now().strftime("EAB-gear-error-%Y%m%d-%H%M%S-%f.json")
        payload = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "event": event,
            "details": details,
        }
        save_export(path, payload)
        return path
    except OSError:
        return None


def local_player_details(serial, running_pids=None):
    port = parse_local_adb_port(serial)
    if port is None:
        return {
            "serial": serial,
            "port": None,
            "ipv4_owners": [],
            "ipv6_owners": [],
            "matched_pid": None,
            "match_source": "bad_serial",
        }
    v4_pids = {
        struct.unpack_from("<I", row, 20)[0]
        for row in gear_pktmon.tcp_rows()
        if struct.unpack_from("<I", row)[0] == 2
        and struct.unpack_from("!H", row, 8)[0] == port
        and struct.unpack_from("<I", row, 20)[0]
    }
    v6_pids = {p for p in gear_pktmon.tcp6_listener_owners(port) if p}
    all_pids = v4_pids | v6_pids

    def _describe(pid_set):
        return [
            {"pid": p, "exe": gear_pktmon.process_exe_name(p)}
            for p in sorted(pid_set)
        ]

    matched_pid = None
    match_source = "no_owner"
    if len(all_pids) == 1:
        matched_pid = next(iter(all_pids))
        match_source = "ipv4_ipv6_unique"
    elif len(all_pids) > 1:
        if running_pids is not None:
            candidates = [p for p in all_pids if p in running_pids]
        else:
            candidates = [p for p in all_pids if gear_pktmon.process_exe_name(p) in EMULATOR_EXES]
        if len(candidates) == 1:
            matched_pid = candidates[0]
            match_source = "player_unique"
        else:
            match_source = "ambiguous"

    return {
        "serial": serial,
        "port": port,
        "ipv4_owners": _describe(v4_pids),
        "ipv6_owners": _describe(v6_pids),
        "matched_pid": matched_pid,
        "match_source": match_source,
    }


def local_player(serial):
    return local_player_details(serial)["matched_pid"]


def restart(controller, serial, pid, *, allow_sole_fallback=False):
    actual_pid = local_player(serial)
    if not serial or controller.device_id != serial:
        save_gear_error_log("restart_wrong_player", {
            "serial": serial,
            "controller_device_id": getattr(controller, "device_id", None),
            "expected_pid": pid,
            "actual_pid": actual_pid,
        })
        raise RuntimeError("wrong player")
    if actual_pid != pid:
        if allow_sole_fallback:
            bs_pids = [p for p, exe in player_entries() if exe in EMULATOR_EXES]
            if len(bs_pids) != 1 or bs_pids[0] != pid:
                save_gear_error_log("restart_wrong_player", {
                    "serial": serial,
                    "controller_device_id": getattr(controller, "device_id", None),
                    "expected_pid": pid,
                    "actual_pid": actual_pid,
                    "fallback_bs_pids": bs_pids,
                })
                raise RuntimeError("wrong player")
        else:
            save_gear_error_log("restart_wrong_player", {
                "serial": serial,
                "controller_device_id": getattr(controller, "device_id", None),
                "expected_pid": pid,
                "actual_pid": actual_pid,
            })
            raise RuntimeError("wrong player")
    proc = controller._run_adb(
        ["-s", serial, "shell", "am", "start", "-S", "-n",
         "com.stove.epic7.google/kr.supercreative.epic7.AppActivity"], timeout=12)
    if proc.returncode or b"Error" in (proc.stdout + proc.stderr):
        save_gear_error_log("restart_adb_failed", {
            "serial": serial,
            "pid": pid,
            "returncode": proc.returncode,
        })
        raise RuntimeError("restart failed")


class Incomplete(Exception):
    retry_after = None


def gear_dir():
    root = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
    return root / "gears"


def credentials(cancelled=None, on_status=None):
    try:
        creds = ensure_registered(cancelled=cancelled, on_status=on_status)
        if not getattr(creds, "signing_key", None) or not getattr(creds, "device_id", None):
            raise RegistrationError("setup")
        return creds
    except RegistrationError as exc:
        raise Incomplete(exc.code) from None
    except InterruptedError:
        raise
    except (OSError, KeyError, ValueError):
        raise Incomplete("setup") from None


def likely_game_response(block):
    """Reject unrelated data locally. A statistical screen, not authentication."""
    # Gear samples show more byte matches at both 256 and 512 than
    # adjacent offsets. Reject plaintext, random noise and periodic filler.
    sample = block[:65536]
    if len(sample) < 16385 or len(set(sample)) < 224:
        return False

    def matches(distance):
        return sum(a == b for a, b in zip(sample, sample[distance:]))

    baseline = max(matches(255), matches(257))
    low, high = max(len(sample) // 100, baseline * 2), len(sample) // 5
    return all(low < matches(distance) < high for distance in (256, 512))


def export_data(responses, include_storage, creds, cancelled):
    body = bytearray(b"EAB1")
    # 0 inventory only, 1 required storage, 2 detect storage on the server.
    body.append(2 if include_storage is None else int(include_storage))
    sizes = []
    for block in responses.blocks():
        if cancelled.is_set():
            return
        n = len(block)
        if not 16384 < n <= 2097153 or (include_storage is False and n < 65540):
            continue
        if not likely_game_response(block):
            responses.excluded_unverified = True
            continue
        if len(sizes) >= 6 or len(body)+4+n > 3145728:
            raise Incomplete("limit")
        body.extend(struct.pack(">I", n))
        body.extend(block)
        sizes.append(n)
    if not sizes or max(sizes) < 65540:
        raise Incomplete("login")
    if include_storage and min(sizes) >= 65540:
        raise Incomplete("storage")
    if cancelled.is_set():
        return
    try:
        status, headers, raw = post_gear(creds, body, cancelled)
    except InterruptedError:
        return
    except ValueError:
        raise Incomplete("setup") from None
    except (OSError, http.client.HTTPException, subprocess.SubprocessError):
        raise Incomplete("server") from None
    return parse_export_response(status, headers, raw, include_storage)


def parse_export_response(status, headers, raw, include_storage):
    try:
        if status in (401, 409):
            raise Incomplete("signature")
        if status == 403:
            raise Incomplete("setup")
        if status in (429, 503):
            error = Incomplete("limit")
            delay = headers.get("retry-after")
            if isinstance(delay, str) and delay.isascii() and 0 < len(delay) <= 5 and delay.isdigit():
                error.retry_after = max(1, int(delay))
            raise error
        ctype = (headers.get("content-type") or "").split(";", 1)[0].strip()
        if status not in (200, 422) or ctype != "application/json":
            raise Incomplete("server")
        if not raw or len(raw) > 8388608:
            raise Incomplete("server")
        doc = json.loads(raw)
        if status == 422 and doc.get("error") in ("mixed", "storage", "login"):
            reason = doc.get("reason")
            if isinstance(reason, str) and reason in VALIDATION_ERRORS:
                raise Incomplete(reason)
            raise Incomplete(doc["error"])
        if (status != 200 or doc.get("status") != "SUCCESS"
                or type(doc["storageIncluded"]) is not bool
                or (include_storage is not None and doc["storageIncluded"] is not include_storage)
                or not doc["units"][0]
                or not doc["data"] or not isinstance(doc["exclusive"], list)
                or any(bool(x.get("storage")) for x in doc["data"]) != doc["storageIncluded"]):
            raise Incomplete("server")
        return {k: doc[k] for k in ("status", "units", "data", "exclusive", "storageIncluded")}
    except Incomplete:
        raise
    except (OSError, ValueError, AttributeError, KeyError, IndexError, TypeError):
        raise Incomplete("server") from None


def save_export(path, doc):
    payload = json.dumps(doc, ensure_ascii=False, allow_nan=False).encode("utf8")
    with Path(path).open("xb") as stream:
        try:
            stream.write(payload)
            stream.flush()
        except OSError:
            stream.close()
            Path(path).unlink(missing_ok=True)
            raise


MAX_LOAD_BYTES = 32 * 1024 * 1024


def load_export(path):
    """Load and validate an existing EAB/Fribbels gear export JSON file."""
    target = Path(path)
    if target.stat().st_size > MAX_LOAD_BYTES:
        raise ValueError("file too large")
    doc = json.loads(target.read_text(encoding="utf-8-sig"))
    if not isinstance(doc, dict):
        raise ValueError("invalid export root")
    items = doc.get("items")
    heroes = doc.get("heroes")
    if not isinstance(items, list) or not isinstance(heroes, list):
        raise ValueError("missing items or heroes")
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("invalid item")
        if not isinstance(item.get("gear"), str) or not isinstance(item.get("set"), str):
            raise ValueError("invalid item slot or set")
        main = item.get("main")
        if (not isinstance(main, dict) or not isinstance(main.get("type"), str)
                or isinstance(main.get("value"), bool)
                or not isinstance(main.get("value"), (int, float))):
            raise ValueError("invalid item main stat")
    for hero in heroes:
        if not isinstance(hero, dict) or "id" not in hero:
            raise ValueError("invalid hero")
        if not hero.get("name") and not hero.get("code"):
            raise ValueError("missing hero name or code")
    included = any(bool(item.get("storage")) for item in items)
    return doc, included


def collect(controller, options, stop, cancelled, post):
    """Worker thread. Only send whitelisted status codes and the final projection."""
    serial, automatic, storage = options
    try:
        if not admin():
            post("admin", None)
            return
        ctx = credentials(cancelled=cancelled, on_status=lambda state: post(state, None))
        if cancelled.is_set():
            return
        refresh_catalog()
        running = players()
        fallback_used = False
        if automatic:
            details = local_player_details(serial, running_pids=running)
            pid = details["matched_pid"]
            if pid not in running:
                running_info = [{"pid": p, "exe": gear_pktmon.process_exe_name(p)} for p in running]
                bs_candidates = [item["pid"] for item in running_info if item["exe"] in EMULATOR_EXES]
                if details["port"] is not None and len(bs_candidates) == 1:
                    pid = bs_candidates[0]
                    fallback_used = True
                    save_gear_error_log("adb_sole_player_fallback", {
                        **details,
                        "running": running_info,
                        "fallback_pid": pid,
                    })
                else:
                    save_gear_error_log("player_not_matched", {
                        **details,
                        "running": running_info,
                        "automatic": True,
                        "controller_device_id": getattr(controller, "device_id", None),
                    })
                    post("player", None)
                    return
        elif len(running) > 1:
            running_info = [{"pid": p, "exe": gear_pktmon.process_exe_name(p)} for p in running]
            save_gear_error_log("player_multiple_manual", {"running": running_info, "automatic": False})
            post("player", None)
            return
        elif len(running) == 1:
            exe = gear_pktmon.process_exe_name(running[0])
            pid = None if exe in STOVE_EXES else running[0]
        else:
            pid = None

        def ready(deadline):
            post("ready", deadline)
            if automatic:
                restart(controller, serial, pid, allow_sole_fallback=fallback_used)

        response = gear_pktmon.capture(pid, io.StringIO(), ready=ready, stop=stop,
                                       recording=lambda t: post("recording", t + gear_pktmon.RECORD_SECONDS))
        if not cancelled.is_set():
            if response.timed_out:
                post("timeout", None)
            post("processing", None)
            result = export_data(response, storage, ctx, cancelled)
            if result and not cancelled.is_set():
                try:
                    export = optimizer_export(result)
                except (TypeError, ValueError, KeyError, IndexError):
                    raise Incomplete("format") from None
                if cancelled.is_set():
                    return
                folder = gear_dir()
                path = folder / datetime.now().strftime("EAB-gear-%Y%m%d-%H%M%S-%f.json")
                try:
                    folder.mkdir(exist_ok=True)
                    save_export(path, export)
                except OSError:
                    raise Incomplete("save") from None
                skipped = summarize_skipped(result)
                if skipped["skipped_items_total"] or skipped["skipped_heroes_total"]:
                    try:
                        diag_dir = log_root(folder.parent) / "gear"
                        diag_dir.mkdir(exist_ok=True)
                        save_export(diag_dir / f"{path.stem}-skipped.json", skipped)
                    except OSError:
                        pass
                items, heroes = export["items"], export["heroes"]
                post("result", (export, result["storageIncluded"], len(result["data"]) - len(items),
                                skipped["skipped_heroes_total"], path.name,
                                response.excluded_unverified))
    except Incomplete as exc:
        post(str(exc), exc.retry_after)
    except Exception as exc:
        key = {"no game packets": "no_packets", "unverified flow": "unverified_flow",
               "no trace events": "no_events", "busy or unsupported locale": "busy", "check session state": "cleanup",
               "player not running": "player", "restart failed": "restart", "wrong player": "player"}.get(str(exc), "failure")
        save_gear_error_log("collect_error", {
            "error_key": key,
            "exc_type": type(exc).__name__,
            "exc_msg": str(exc)[:120],
            "automatic": automatic,
            "serial": serial,
        })
        post(key, None)
    finally:
        post("done", None)


def busy(app):
    return (app.is_closing or app.update_in_progress or
            any(s.is_running or (s.bot_thread and s.bot_thread.is_alive()) for s in app.sessions))


VALIDATION_ERRORS = {
    "LOGIN_FRAME_INVALID": ("로그인 응답 프레임 경계가 일치하지 않습니다.", "Login response frame boundary is invalid."),
    "LOGIN_DECOMPRESS_FAILED": ("로그인 응답 압축 해제에 실패했습니다.", "Failed to decompress login response."),
    "LOGIN_MSGPACK_INVALID": ("로그인 응답 직렬화 형식을 해석할 수 없습니다.", "Login response serialization format is invalid."),
    "LOGIN_MSGPACK_TRUNCATED": ("로그인 응답 데이터가 중간에 잘렸습니다.", "Login response data is truncated."),
    "LOGIN_MSGPACK_DEPTH": ("로그인 응답 중첩 깊이가 한도를 초과했습니다.", "Login response nesting exceeded limit."),
    "LOGIN_MSGPACK_FLOAT": ("로그인 응답에 유효하지 않은 숫자가 있습니다.", "Login response contains an invalid number."),
    "LOGIN_MSGPACK_SIZE": ("로그인 응답 컬렉션 크기가 한도를 초과했습니다.", "Login response collection exceeded limit."),
    "LOGIN_MSGPACK_KEY": ("로그인 응답 맵 키 형식이 올바르지 않습니다.", "Login response map key is invalid."),
    "LOGIN_MSGPACK_TAG": ("로그인 응답에 지원되지 않는 데이터 태그가 있습니다.", "Login response contains an unsupported data tag."),
    "LOGIN_MSGPACK_TRAILING": ("로그인 응답 끝에 예상 외 데이터가 남아 있습니다.", "Login response contains trailing data."),
    "LOGIN_MSGPACK_UTF8": ("로그인 응답 문자열 인코딩을 해석할 수 없습니다.", "Login response text encoding is invalid."),
    "LOGIN_MISSING": ("로그인 응답 형식을 확인할 수 없습니다.", "Login response not recognized."),
    "LOGIN_FAILED": ("게임 로그인에 성공하지 못했습니다.", "Game login was unsuccessful."),
    "ACCOUNT_MISSING": ("로그인 응답에 계정 정보가 없거나 형식이 다릅니다.", "Account data is missing or invalid."),
    "ACCOUNT_UPDATE_ONLY": ("계정 변경 내역만 확인됐습니다. 전체 로그인 정보가 필요합니다.", "Only account changes were received. A full login is required."),
    "HERO_EMPTY": ("영웅 목록이 없거나 비어 있습니다.", "Hero list is missing or empty."),
    "HERO_INVALID": ("영웅 데이터 형식이 올바르지 않습니다.", "Invalid hero data."),
    "HERO_ID_MISMATCH": ("영웅 목록의 ID가 일치하지 않습니다.", "Hero IDs do not match."),
    "GEAR_EMPTY": ("일반 장비 목록이 없거나 비어 있습니다.", "Regular gear list is missing or empty."),
    "GEAR_INVALID": ("장비 데이터 형식이 올바르지 않습니다.", "Invalid gear data."),
    "GEAR_ID_MISMATCH": ("장비 목록의 ID가 일치하지 않습니다.", "Gear IDs do not match."),
    "GEAR_OPTION_INVALID": ("장비 옵션 형식이 올바르지 않습니다.", "Invalid gear option format."),
    "HERO_MISMATCH": ("장비를 착용한 영웅이 영웅 목록에 없습니다.", "Equipped hero is missing from the roster."),
}

ERRORS = {
    **VALIDATION_ERRORS,
    "no_packets": ("2분 동안 게임 연결을 찾지 못했습니다. 재실행 후 타이틀 화면을 눌러 로비까지 진입하세요.", "No game connection in 120 seconds. Tap the title screen after restart and enter the lobby."),
    "no_events": ("게임 연결은 확인했지만 Windows에서 응답을 수집하지 못했습니다. 게임이 로비까지 진입했는지 확인하세요.", "Game connection detected, but Windows captured no response. Check that you reached the lobby."),
    "unverified_flow": ("선택한 블루스택 또는 STOVE PC 클라이언트의 응답인지 확인하지 못했습니다. 다른 게임 클라이언트를 닫고 다시 시도하세요.", "Could not verify the selected BlueStacks or STOVE PC client connection. Close other game clients and retry."),
    "save": ("EAB의 gears 폴더에 쓸 수 없습니다. 쓰기 권한을 확인하세요.", "Cannot write to the EAB gears folder."),
    "format": ("변환 가능한 장비가 없습니다.", "No compatible equipment found."),
    "signature": ("서명 또는 중복 요청 오류입니다. Windows 시각을 동기화하고 새로 수집하세요.",
                  "Signature or duplicate request error. Sync the Windows clock and start a new capture."),
    "setup": ("기기 인증이 거부됐습니다. '기기 초기화'로 재등록하거나 반복 시 GitHub Issues로 문의해 주세요.",
              "Device authentication was rejected. Reset the device to re-register, or report on GitHub Issues if it persists."),
    "register_limit": ("일시적으로 신규 기기 등록 한도에 도달했습니다. 잠시 후 다시 시도해 주세요.",
                       "Temporary daily registration limit reached. Please try again later."),
    "server": ("해석 서버(gear.dpadpa.com)에 연결할 수 없습니다. 인터넷 연결과 방화벽 설정을 확인하세요.",
               "Could not connect to the decode server (gear.dpadpa.com). Check your internet and firewall settings."),
    "limit": ("요청 크기 또는 사용량 제한입니다. 잠시 후 다시 시도하세요.", "Size or rate limit reached. Try later."),
    "admin": ("관리자 권한이 필요합니다.", "Administrator privileges required."),
    "player": ("블루스택 또는 STOVE PC 클라이언트를 한 개만 실행하거나 해당 인스턴스의 로컬 ADB 연결을 확인하세요. (진단 로그: logs/gear)", "Run only one BlueStacks or STOVE PC client instance, or check its local ADB connection. (Diagnostic log: logs/gear)"),
    "busy": ("다른 수집 세션이 있거나 지원되지 않는 Windows 환경입니다.", "Another session is active or this Windows configuration is unsupported."),
    "login": ("로그인 응답이 없습니다. 수집 시작 후 게임을 다시 실행하세요.", "No login response. Restart the game after starting collection."),
    "storage": ("창고 응답을 확인하지 못했습니다. 창고를 열고 로딩이 끝난 뒤 수집을 종료하세요.", "Let equipment storage finish loading before ending collection."),
    "restart": ("게임 재실행에 실패했습니다. 직접 재실행으로 다시 시도하세요.", "Game restart failed. Retry with manual restart."),
    "cleanup": ("캡처 정리를 확인할 수 없어 전송하지 않았습니다. 다른 진단 도구를 중지하지 말고 Pktmon 상태와 필터를 확인하세요.", "Cleanup unconfirmed. Nothing was sent. Check Pktmon status and filters without stopping other diagnostics."),
    "mixed": ("서로 맞지 않는 데이터입니다. 한 계정으로 다시 시도하세요.", "Inconsistent records. Retry with one account."),
    "failure": ("장비 추출에 실패했습니다. 블루스택/STOVE PC 클라이언트 연결과 Windows 권한을 확인하세요.", "Export failed. Check BlueStacks/STOVE PC client and Windows permissions."),
}


def _fit_display_text(text, max_weight=20):
    """Truncate wide/long display text cleanly with ellipsis without mutating stored data."""
    if not text:
        return ""
    weight = 0
    for idx, ch in enumerate(text):
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if weight + w > max_weight:
            return text[:idx].rstrip() + "…"
        weight += w
    return text


class VirtualGearTable(ttk.Frame):
    """Virtualized pooled Canvas table rendering only visible rows and columns."""

    ROW_HEIGHT = 26
    HEADER_HEIGHT = 28
    BG_EVEN = "#fbf6ee"
    BG_ODD = "#eee4d4"
    BG_HEADER = "#e8dbc8"
    BG_SELECT = "#7a5c3e"
    FG_TEXT = "#2f261f"
    FG_SELECT = "#ffffff"
    BORDER = "#d2c0a8"
    HEADER_BORDER = "#c9b69f"
    FONT_BODY = ("맑은 고딕", 9)
    FONT_HEADER = ("맑은 고딕", 9, "bold")

    def __init__(self, parent, columns, widths):
        super().__init__(parent)
        self.columns = tuple(columns)
        self.widths = tuple(widths)
        self._col_index = {c: i for i, c in enumerate(self.columns)}
        self._col_x = []
        x = 0
        for w in self.widths:
            self._col_x.append((x, x + w))
            x += w
        self._total_width = x

        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        self.header_canvas = tk.Canvas(
            self,
            height=self.HEADER_HEIGHT,
            bg=self.BG_HEADER,
            highlightthickness=1,
            highlightbackground=self.HEADER_BORDER,
            bd=0,
            cursor="hand2",
            scrollregion=(0, 0, self._total_width, self.HEADER_HEIGHT),
        )
        self.body_canvas = tk.Canvas(
            self,
            height=14 * self.ROW_HEIGHT,
            bg=self.BG_EVEN,
            highlightthickness=1,
            highlightbackground=self.HEADER_BORDER,
            bd=0,
            takefocus=True,
            scrollregion=(0, 0, self._total_width, 14 * self.ROW_HEIGHT),
        )
        self.vscroll = ttk.Scrollbar(self, orient="vertical", command=self.yview)
        self.hscroll = ttk.Scrollbar(self, orient="horizontal", command=self.xview)
        self.body_canvas.configure(xscrollcommand=self._on_body_xscroll)

        self.header_canvas.grid(row=0, column=0, sticky="ew")
        corner = tk.Frame(self, bg=self.BG_HEADER, width=16, height=self.HEADER_HEIGHT,
                          highlightthickness=1, highlightbackground=self.HEADER_BORDER)
        corner.grid(row=0, column=1, sticky="nsew")
        self.body_canvas.grid(row=1, column=0, sticky="nsew")
        self.vscroll.grid(row=1, column=1, sticky="ns")
        self.hscroll.grid(row=2, column=0, sticky="ew")

        self._header_text_ids = {}
        self._heading_texts = {}
        self._heading_commands = {}
        for col, (cx0, cx1) in zip(self.columns, self._col_x):
            self.header_canvas.create_rectangle(
                cx0, 0, cx1, self.HEADER_HEIGHT,
                fill=self.BG_HEADER, outline=self.HEADER_BORDER,
            )
            tid = self.header_canvas.create_text(
                (cx0 + cx1) // 2, self.HEADER_HEIGHT // 2,
                text="", fill=self.FG_TEXT, font=self.FONT_HEADER,
            )
            self._header_text_ids[col] = tid
            self._heading_texts[col] = ""

        self._owner_idx = self._col_index.get("owner")
        self._tk_call = self.body_canvas.tk.call
        self._body_w = self.body_canvas._w
        self._rows = []
        self._row_index = {}
        self._top_row = 0
        self._selected_iid = None
        self._render_job = None
        self._last_vline_h = -1
        self._last_body_h = 0

        self._rects = []
        self._texts = []
        self._slot_visible = []
        self._slot_bg = []
        self._slot_row = []
        self._slot_y = []
        self._cell_txt = []
        self._cell_fg = []
        self._vlines = [
            self.body_canvas.create_line(cx1, 0, cx1, 0, fill=self.BORDER, state="hidden")
            for _cx0, cx1 in self._col_x
        ]

        self.header_canvas.bind("<Button-1>", self._on_header_click)
        self.header_canvas.bind("<MouseWheel>", self._on_mousewheel)
        self.body_canvas.bind("<Button-1>", self._on_body_click)
        self.body_canvas.bind("<MouseWheel>", self._on_mousewheel)
        self.body_canvas.bind("<Configure>", self._on_body_configure)
        self.body_canvas.bind("<Up>", lambda _e: self._move_selection(-1))
        self.body_canvas.bind("<Down>", lambda _e: self._move_selection(1))
        self.body_canvas.bind("<Prior>", lambda _e: self._move_selection(-self._visible_full_rows()))
        self.body_canvas.bind("<Next>", lambda _e: self._move_selection(self._visible_full_rows()))
        self.body_canvas.bind("<Home>", lambda _e: self._select_index(0))
        self.body_canvas.bind("<End>", lambda _e: self._select_index(len(self._rows) - 1))
        self.bind("<Destroy>", self._on_destroy, add="+")

    def _on_destroy(self, event=None):
        if event is None or getattr(event, "widget", None) is self:
            if self._render_job is not None:
                try:
                    self.after_cancel(self._render_job)
                except tk.TclError:
                    pass
                self._render_job = None

    def _visible_full_rows(self):
        h = self.body_canvas.winfo_height()
        if h <= 1:
            return 14
        return max(1, h // self.ROW_HEIGHT)

    def _ensure_pool(self, needed):
        added = False
        n_cols = len(self.columns)
        while len(self._rects) < needed:
            sr = len(self._rects)
            y0 = sr * self.ROW_HEIGHT
            y1 = y0 + self.ROW_HEIGHT
            slot_tag = f"s{sr}"
            rect = self.body_canvas.create_rectangle(
                0, y0, self._total_width, y1,
                fill=self.BG_EVEN, outline=self.BORDER, state="hidden", tags=(slot_tag,),
            )
            rt = []
            for cx0, cx1 in self._col_x:
                tid = self.body_canvas.create_text(
                    (cx0 + cx1) // 2, y0 + self.ROW_HEIGHT // 2,
                    text="", fill=self.FG_TEXT, font=self.FONT_BODY, state="hidden", tags=(slot_tag,),
                )
                rt.append(tid)
            self._rects.append(rect)
            self._texts.append(rt)
            self._slot_visible.append(False)
            self._slot_bg.append(self.BG_EVEN)
            self._slot_row.append(-1)
            self._slot_y.append(y0)
            self._cell_txt.append([""] * n_cols)
            self._cell_fg.append([self.FG_TEXT] * n_cols)
            added = True
        if added:
            for vl in self._vlines:
                self.body_canvas.tag_raise(vl)

    def _schedule_render(self):
        if self._render_job is None:
            self._render_job = self.after_idle(self._render)

    def _update_vscroll(self):
        total = len(self._rows)
        vis = self._visible_full_rows()
        if total <= vis or total == 0:
            self.vscroll.set(0.0, 1.0)
            return
        first = self._top_row / total
        last = min(1.0, (self._top_row + vis) / total)
        self.vscroll.set(first, last)

    def _on_body_xscroll(self, first, last):
        self.hscroll.set(first, last)
        self.header_canvas.xview_moveto(first)

    def _on_body_configure(self, event):
        ch = max(event.height, self.ROW_HEIGHT)
        if ch != self._last_body_h:
            self._last_body_h = ch
            self.body_canvas.configure(scrollregion=(0, 0, self._total_width, ch))
        self._schedule_render()

    def _on_header_click(self, event):
        cx = self.header_canvas.canvasx(event.x)
        for col, (cx0, cx1) in zip(self.columns, self._col_x):
            if cx0 <= cx < cx1:
                cmd = self._heading_commands.get(col)
                if cmd:
                    cmd()
                break

    def _on_body_click(self, event):
        self.body_canvas.focus_set()
        ri = self._top_row + int(event.y // self.ROW_HEIGHT)
        if 0 <= ri < len(self._rows):
            self._selected_iid = self._rows[ri][0]
            self._render()

    def _on_mousewheel(self, event):
        if not event.delta:
            return "break"
        steps = int(-event.delta / 120)
        if steps == 0:
            steps = -1 if event.delta > 0 else 1
        if event.state & 0x0001:  # Shift held -> horizontal scroll
            self.xview("scroll", steps * 2, "units")
        else:
            self.yview("scroll", steps * 3, "units")
        return "break"

    def _move_selection(self, delta):
        if not self._rows:
            return "break"
        if self._selected_iid in self._row_index:
            cur = self._row_index[self._selected_iid]
        else:
            cur = self._top_row
        self._select_index(cur + delta)
        return "break"

    def _select_index(self, index):
        if not self._rows:
            return
        idx = max(0, min(len(self._rows) - 1, index))
        self._selected_iid = self._rows[idx][0]
        vis = self._visible_full_rows()
        if idx < self._top_row:
            self._top_row = idx
        elif idx >= self._top_row + vis:
            self._top_row = idx - vis + 1
        self._render()

    def yview(self, *args):
        if not args:
            return self.vscroll.get()
        total = len(self._rows)
        vis = self._visible_full_rows()
        max_top = max(0, total - vis)
        op = args[0]
        if op == "moveto":
            frac = float(args[1])
            self._top_row = max(0, min(max_top, int(round(frac * total))))
        elif op == "scroll":
            count = int(args[1])
            what = args[2] if len(args) > 2 else "units"
            delta = count * vis if what == "pages" else count
            self._top_row = max(0, min(max_top, self._top_row + delta))
        self._update_vscroll()
        self._schedule_render()

    def yview_moveto(self, frac):
        self.yview("moveto", frac)

    def yview_scroll(self, count, what="units"):
        self.yview("scroll", count, what)

    def xview(self, *args):
        if not args:
            return self.body_canvas.xview()
        self.header_canvas.xview(*args)
        self.body_canvas.xview(*args)
        self._schedule_render()

    def xview_moveto(self, frac):
        self.xview("moveto", frac)

    def xview_scroll(self, count, what="units"):
        self.xview("scroll", count, what)

    def _render(self):
        self._render_job = None
        if not self.body_canvas.winfo_exists():
            return
        bh = self.body_canvas.winfo_height()
        bw = self.body_canvas.winfo_width()
        ch = bh if bh > 1 else 14 * self.ROW_HEIGHT
        cw = bw if bw > 1 else 1000
        vis_full = max(1, ch // self.ROW_HEIGHT)
        vis_count = vis_full + 2
        total = len(self._rows)
        max_top = max(0, total - vis_full)
        if self._top_row > max_top:
            self._top_row = max_top
        elif self._top_row < 0:
            self._top_row = 0

        self._ensure_pool(vis_count)
        x_left = self.body_canvas.canvasx(0)
        x_right = x_left + cw
        vis_cols = [
            ci for ci, (cx0, cx1) in enumerate(self._col_x)
            if cx1 > x_left and cx0 < x_right
        ]

        selected_iid = self._selected_iid
        owner_idx = self._owner_idx
        tk_call = self._tk_call
        w = self._body_w
        end_row = min(total, self._top_row + vis_count)

        kept = {}
        free_slots = []
        for sr, cur_ri in enumerate(self._slot_row):
            if self._top_row <= cur_ri < end_row and cur_ri not in kept:
                kept[cur_ri] = sr
            else:
                free_slots.append(sr)

        for offset in range(end_row - self._top_row):
            ri = self._top_row + offset
            target_y = offset * self.ROW_HEIGHT
            sr = kept.get(ri)
            if sr is None:
                sr = free_slots.pop()
                self._slot_row[sr] = ri
            if self._slot_y[sr] != target_y:
                tk_call(w, "move", f"s{sr}", 0, target_y - self._slot_y[sr])
                self._slot_y[sr] = target_y
            if not self._slot_visible[sr]:
                tk_call(w, "itemconfigure", f"s{sr}", "-state", "normal")
                self._slot_visible[sr] = True

            iid, values = self._rows[ri]
            is_sel = iid == selected_iid
            bg = self.BG_SELECT if is_sel else (self.BG_EVEN if ri % 2 == 0 else self.BG_ODD)
            fg = self.FG_SELECT if is_sel else self.FG_TEXT
            if bg != self._slot_bg[sr]:
                tk_call(w, "itemconfigure", self._rects[sr], "-fill", bg)
                self._slot_bg[sr] = bg

            rt = self._texts[sr]
            ct = self._cell_txt[sr]
            cf = self._cell_fg[sr]
            for ci in vis_cols:
                raw = str(values[ci])
                disp = _fit_display_text(raw) if ci == owner_idx else raw
                txt_changed = disp != ct[ci]
                fg_changed = fg != cf[ci]
                if txt_changed and fg_changed:
                    tk_call(w, "itemconfigure", rt[ci], "-text", disp, "-fill", fg)
                    ct[ci] = disp
                    cf[ci] = fg
                elif txt_changed:
                    tk_call(w, "itemconfigure", rt[ci], "-text", disp)
                    ct[ci] = disp
                elif fg_changed:
                    tk_call(w, "itemconfigure", rt[ci], "-fill", fg)
                    cf[ci] = fg

        for sr in free_slots:
            self._slot_row[sr] = -1
            if self._slot_visible[sr]:
                tk_call(w, "itemconfigure", f"s{sr}", "-state", "hidden")
                self._slot_visible[sr] = False

        used_h = (end_row - self._top_row) * self.ROW_HEIGHT
        if used_h != self._last_vline_h:
            self._last_vline_h = used_h
            state = "normal" if used_h > 0 else "hidden"
            for (_cx0, cx1), vl in zip(self._col_x, self._vlines):
                tk_call(w, "coords", vl, cx1, 0, cx1, used_h)
                tk_call(w, "itemconfigure", vl, "-state", state)

        self._update_vscroll()

    def set_rows(self, rows, *, reset_scroll=True):
        self._rows = list(rows)
        self._row_index = {iid: idx for idx, (iid, _vals) in enumerate(self._rows)}
        self._slot_row = [-1] * len(self._rects)
        if reset_scroll:
            self._top_row = 0
        if self._selected_iid not in self._row_index:
            self._selected_iid = None
        if self._render_job is not None:
            try:
                self.after_cancel(self._render_job)
            except tk.TclError:
                pass
            self._render_job = None
        self._render()

    def clear(self, *, render=True):
        self._rows = []
        self._row_index = {}
        self._slot_row = [-1] * len(self._rects)
        self._top_row = 0
        self._selected_iid = None
        if self._render_job is not None:
            try:
                self.after_cancel(self._render_job)
            except tk.TclError:
                pass
            self._render_job = None
        if render:
            self._render()

    def get_children(self, _item=""):
        return tuple(iid for iid, _vals in self._rows)

    def set(self, iid, col):
        return str(self._rows[self._row_index[iid]][1][self._col_index[col]])

    def heading(self, col, option=None, **kw):
        if option == "text" and not kw:
            return self._heading_texts.get(col, "")
        if "text" in kw:
            self._heading_texts[col] = kw["text"]
            self.header_canvas.itemconfigure(self._header_text_ids[col], text=kw["text"])
        if "command" in kw:
            self._heading_commands[col] = kw["command"]

    def item(self, iid, option=None):
        if option == "tags":
            idx = self._row_index[iid]
            return ("even",) if idx % 2 == 0 else ("odd",)
        return {"tags": (("even",) if self._row_index[iid] % 2 == 0 else ("odd",))}

    def selection(self):
        return (self._selected_iid,) if self._selected_iid in self._row_index else ()

    def selection_set(self, iid):
        if iid in self._row_index:
            self._selected_iid = iid
            self._render()


class GearList:
    COLUMNS = (
        "set", "gear", "rank", "level", "enhance", "main_stat", "main_val",
        "att_p", "att", "spd", "cri", "cdmg", "hp_p", "hp", "def_p", "def", "eff", "res",
        "score", "owner", "storage", "locked", "id",
    )
    WIDTHS = (
        62, 58, 52, 42, 42, 74, 58,
        46, 46, 40, 46, 46, 46, 48, 46, 46, 46, 46,
        52, 150, 46, 42, 95,
    )
    SUBSTAT_COLS = {
        "AttackPercent": "att_p",
        "Attack": "att",
        "Speed": "spd",
        "CriticalHitChancePercent": "cri",
        "CriticalHitDamagePercent": "cdmg",
        "HealthPercent": "hp_p",
        "Health": "hp",
        "DefensePercent": "def_p",
        "Defense": "def",
        "EffectivenessPercent": "eff",
        "EffectResistancePercent": "res",
    }
    SUBSTAT_IDX = {name: i for i, name in enumerate(SUBSTAT_COLS)}
    NUMERIC_COLS = frozenset((
        "level", "enhance", "main_val", "score", "id", *SUBSTAT_COLS.values(),
    ))
    DESC_FIRST_COLS = frozenset((
        "level", "enhance", "score", *SUBSTAT_COLS.values(),
    ))

    def __init__(self, parent):
        self.frame = ttk.Frame(parent)
        self.summary = ttk.Label(self.frame)
        self.summary.pack(anchor="w", pady=(0, 4))
        self.table = VirtualGearTable(self.frame, self.COLUMNS, self.WIDTHS)
        self.table.pack(fill="both", expand=True)
        self._headings = {}
        self._sort_col = None
        self._sort_desc = False
        self.result = None

    def clear(self, *, render=True):
        if render:
            self.frame.pack_forget()
        self.result = None
        self._sort_col = None
        self._sort_desc = False
        self.table.clear(render=render)

    def _update_heading_labels(self):
        for key, title in self._headings.items():
            if key == self._sort_col:
                marker = " ▼" if self._sort_desc else " ▲"
                self.table.heading(key, text=title + marker, command=lambda c=key: self._sort_by(c))
            else:
                self.table.heading(key, text=title, command=lambda c=key: self._sort_by(c))

    @staticmethod
    def _sort_key(value, is_numeric):
        text = str(value).strip()
        if not text:
            return (1, 0.0 if is_numeric else "")
        if is_numeric:
            cleaned = text.rstrip("*%").lstrip("+")
            try:
                return (0, float(cleaned))
            except ValueError:
                return (1, 0.0)
        return (0, text.lower())

    def _sort_by(self, col):
        if self._sort_col == col:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_col = col
            self._sort_desc = col in self.DESC_FIRST_COLS
        is_numeric = col in self.NUMERIC_COLS
        col_idx = self.COLUMNS.index(col)
        non_empty = []
        empty = []
        for row in self.table._rows:
            key = self._sort_key(row[1][col_idx], is_numeric)
            if key[0] == 1:
                empty.append(row)
            else:
                non_empty.append((key[1], row))
        non_empty.sort(key=lambda pair: pair[0], reverse=self._sort_desc)
        ordered = [pair[1] for pair in non_empty] + empty
        self.table.set_rows(ordered, reset_scroll=True)
        self._update_heading_labels()

    def show(self, export, included):
        self.clear(render=False)
        self.result = export, included
        heroes = export.get("heroes") or []
        counts = Counter(h.get("code", "") for h in heroes)
        lang = i18n.get_language()
        is_en = lang == "en"
        owners = {}
        for h in heroes:
            code = h.get("code", "")
            name = h.get("name") or code or str(h["id"])
            display = hero_display_name(code, name, lang=lang) if code else name
            owners[str(h["id"])] = f"{display} (ID {h['id']})" if code and counts[code] > 1 else display
        headings = (
            ("Set", "Slot", "Rank", "Lv", "+", "Main", "Val",
             "Atk%", "Atk", "Spd", "CC", "CD", "HP%", "HP", "Def%", "Def", "Eff", "Res",
             "Score", "Equipped", "Storage", "Lock", "ID")
            if is_en else
            ("세트", "장비", "등급", "레벨", "강화", "주옵션", "수치",
             "공%", "공", "속", "치확", "치피", "생%", "생", "방%", "방", "효적", "저항",
             "점수", "장착 영웅", "창고", "잠금", "ID")
        )
        self._headings = dict(zip(self.COLUMNS, headings))
        self._update_heading_labels()
        slot_map = {} if is_en else {
            "Weapon": "무기", "Helmet": "투구", "Armor": "갑옷",
            "Necklace": "목걸이", "Ring": "반지", "Boots": "신발",
        }
        rank_map = {} if is_en else {
            "Normal": "일반", "Good": "고급", "Rare": "희귀", "Heroic": "영웅", "Epic": "전설",
        }
        stat_map = {} if is_en else {
            "Attack": "공격력", "Defense": "방어력", "Health": "생명력", "Speed": "속도",
            "CriticalHitChance": "치명확률", "CriticalHitDamage": "치명피해",
            "EffectResistance": "효과저항", "Effectiveness": "효과적중",
        }
        set_map = {} if is_en else {
            "Hit": "적중", "Attack": "공격", "Unity": "협공", "Counter": "반격",
            "Destruction": "파멸", "Critical": "치명", "Immunity": "면역", "Health": "생명",
            "Penetration": "관통", "Rage": "분노", "Resist": "저항", "Revenge": "복수",
            "Injury": "상처", "Speed": "속도", "Lifesteal": "흡혈", "Protection": "수호",
            "Torrent": "격류", "Defense": "방어", "Reversal": "역습", "Riposte": "응수",
            "Pursuit": "추격", "Warfare": "개전", "Weakening": "쇠약", "Fervor": "광폭",
        }
        if not is_en:
            set_map.update(active_set_labels_ko())
        storage_label = "Equipment storage" if is_en else "장비 보관함"
        unequipped_label = "Unequipped" if is_en else "미착용"
        unknown_prefix = "Unknown (ID " if is_en else "미확인 (ID "
        substat_idx = self.SUBSTAT_IDX
        warehouse = 0
        rows = []
        for index, item in enumerate(export["items"]):
            stored = item.get("storage", False)
            owner = str(item.get("ingameEquippedId", "undefined"))
            if stored:
                warehouse += 1
                state = storage_label
            elif owner == "undefined":
                state = unequipped_label
            else:
                state = owners.get(owner) or (unknown_prefix + owner + ")")
            main = item["main"]
            mtype = main["type"]
            if mtype.endswith("Percent"):
                base_stat = mtype[:-7]
                main_label = (base_stat if is_en else stat_map.get(base_stat, base_stat)) + "%"
                main_value = f"{main['value']:g}%"
            else:
                main_label = mtype if is_en else stat_map.get(mtype, mtype)
                main_value = f"{main['value']:g}"
            slot = item["gear"]
            rank = item.get("rank", "")
            set_name = item["set"].removesuffix("Set")
            subs = [""] * 11
            sublist = item.get("substats")
            if sublist:
                for sub in sublist:
                    idx = substat_idx.get(sub.get("type"))
                    if idx is not None:
                        val = sub.get("value", 0)
                        subs[idx] = f"{val:g}*" if sub.get("modified") else f"{val:g}"
            score = ingame_equipment_score(item)
            locked = "🔒" if item.get("l") or item.get("locked") else ""
            values = (
                set_name if is_en else set_map.get(set_name, set_name),
                slot if is_en else slot_map.get(slot, slot),
                rank if is_en else rank_map.get(rank, rank),
                item.get("level", 0),
                f"+{item.get('enhance', 0)}",
                main_label,
                main_value,
                *subs,
                score,
                state,
                "☑" if stored else "☐",
                locked,
                item.get("id", ""),
            )
            rows.append((f"r{index}", values))
        count = str(warehouse) if included else ("Not collected" if is_en else "미수집")
        summary_fmt = "Inventory ({}) · Storage ({})" if is_en else "보관함 ({}) · 창고 ({})"
        self.summary.configure(text=summary_fmt.format(len(export["items"]) - warehouse, count))
        self.frame.pack(fill="both", expand=True, pady=(12, 0))
        self.table.set_rows(rows)


class GearTab:
    def __init__(self, app):
        self.app = app
        self.panel = ttk.Frame(app.notebook, padding=24)
        app.notebook.add(self.panel)
        self.thread = None
        self.exit_app = False
        self.messages = queue.Queue()
        self.stop = threading.Event()
        self.cancelled = threading.Event()
        self.cleanup_warning = False
        self.completion_warnings = []
        self.deadline = None
        self.labels = []

        def label(ko, en, **kwargs):
            widget = ttk.Label(self.panel, wraplength=720, justify="left", **kwargs)
            widget.pack(anchor="w", pady=(0, 10))
            self.labels.append((widget, ko, en))

        label("장비 추출", "Gear export", font=("Segoe UI", 16, "bold"))
        label("안내 : 장비 추출 시 에픽세븐 장비 데이터를 서버에서 해석합니다. 결과는 서버 내에 저장되지 않고 로컬 PC의 gears 폴더에만 저장됩니다.",
              "Notice: Epic Seven gear data is decoded on the server during export. Results are not stored on the server and are saved only to your local PC's gears folder.")
        label("관리자 권한으로 EAB를 실행하고 블루스택 또는 STOVE PC 클라이언트에서 전투를 마쳐 주세요. 직접 재실행할 때는 에픽세븐 클라이언트를 하나만 열어 두세요.",
              "Run EAB as administrator and finish battles in BlueStacks or the STOVE PC client. Keep only one game client open for manual restart.")
        label("게임 재실행 후 타이틀 화면을 눌러 로비에 진입하세요. 수집 종료 전에 장비 창고를 열고 로딩을 기다리면 창고 장비도 자동으로 포함됩니다.",
              "After restart, tap the title screen and enter the lobby. Open equipment storage and let it load before finishing to include it automatically.")
        self.source = ttk.Combobox(self.panel, state="readonly", width=36)
        self.source.pack(anchor="w", pady=6)
        self.progress = ttk.Progressbar(self.panel, maximum=100)
        self.progress.pack(fill="x", pady=(12, 6))
        self.status = tk.StringVar(self.panel)
        ttk.Label(self.panel, textvariable=self.status, wraplength=720, justify="left").pack(anchor="w", pady=8)
        bar = ttk.Frame(self.panel)
        bar.pack(fill="x")
        self.primary = ttk.Button(bar, command=self.start)
        self.primary.pack(side="left")
        self.cancel = ttk.Button(bar, command=self.close)
        self.cancel.pack(side="left", padx=8)
        folder = ttk.Button(bar, command=self.open_folder)
        folder.pack(side="right")
        self.load_btn = ttk.Button(bar, command=self.load_json)
        self.load_btn.pack(side="right", padx=(0, 6))
        self.labels.extend([
            (self.cancel, "취소", "Cancel"),
            (folder, "저장 폴더 열기", "Open gears folder"),
            (self.load_btn, "JSON 불러오기", "Load JSON"),
        ])
        self.register_btn = ttk.Button(bar, command=self.reset_device)
        self.register_btn.pack(side="right", padx=6)
        self.labels.append((self.register_btn, "기기 초기화", "Reset device"))
        self.gear_list = GearList(self.panel)
        self.translate()
        self.idle()

    def reset_device(self):
        if self.thread:
            return
        from . import gear_enrollment as enrollment
        prompt = tr(
            "이 PC의 기기 등록 정보를 초기화하고 다음 추출 시 자동으로 다시 등록합니다. 계속할까요?",
            "Clear this PC's device registration so the next export re-registers automatically. Continue?",
        )
        if not messagebox.askokcancel(self.title, prompt, parent=self.panel):
            return
        try:
            removed = enrollment.reset_registration()
            msg = tr("기기 등록 정보를 초기화했습니다.", "Device registration cleared.") if removed else tr(
                "저장된 기기 등록 정보가 없습니다.", "No saved device registration found.")
            messagebox.showinfo(self.title, msg, parent=self.panel)
        except Exception:
            messagebox.showerror(
                self.title,
                tr("기기 초기화에 실패했습니다. EAB를 관리자 권한으로 실행하거나 잠시 후 다시 시도하세요.",
                   "Failed to reset device registration. Check permissions and try again."),
                parent=self.panel,
            )

    def translate(self):
        if self.gear_list.result:
            sort_col = self.gear_list._sort_col
            sort_desc = self.gear_list._sort_desc
            top_row = self.gear_list.table._top_row
            sel = self.gear_list.table.selection()
            self.gear_list.show(*self.gear_list.result)
            if sort_col:
                self.gear_list._sort_col = sort_col
                self.gear_list._sort_desc = not sort_desc
                self.gear_list._sort_by(sort_col)
            self.gear_list.table._top_row = top_row
            if sel and sel[0] in self.gear_list.table._row_index:
                self.gear_list.table._selected_iid = sel[0]
            self.gear_list.table._render()
        self.title = tr("장비 관리", "Gear management")
        self.app.notebook.tab(self.panel, text=self.title)
        for widget, ko, en in self.labels:
            widget.configure(text=tr(ko, en))
        selected = self.source.current()
        self.source.configure(values=[tr("직접 재실행", "Manual restart")] + [
            i18n.tr(s.name) + tr(" · ADB 자동 재실행", " · ADB restart") for s in self.app.sessions])
        self.source.current(max(0, selected))
        self.primary.configure(text=tr("수집 종료", "Finish collection") if self.thread else tr("장비 추출", "Export gear"))

    def open_folder(self):
        try:
            gear_dir().mkdir(exist_ok=True)
            os.startfile(gear_dir())
        except OSError:
            messagebox.showerror(self.title, tr(*ERRORS["save"]), parent=self.panel)

    def load_json(self):
        if self.thread:
            return
        initialdir = str(gear_dir()) if gear_dir().is_dir() else str(gear_dir().parent)
        selected = filedialog.askopenfilename(
            parent=self.panel,
            title=tr("장비 JSON 불러오기", "Load gear JSON"),
            initialdir=initialdir,
            filetypes=[(tr("JSON 파일", "JSON files"), "*.json"), (tr("모든 파일", "All files"), "*.*")],
        )
        if not selected:
            return
        try:
            export, included = load_export(selected)
        except (OSError, ValueError, KeyError, TypeError):
            messagebox.showerror(
                self.title,
                tr("장비 JSON 파일을 불러올 수 없습니다. 파일 형식과 권한을 확인하세요.",
                   "Could not load the gear JSON file. Check the file format and permissions."),
                parent=self.panel,
            )
            return
        self.gear_list.show(export, included)
        self.progress.configure(value=0)
        self.status.set(tr("불러오기 완료 · 장비 {}개 · 영웅 {}명\n{}",
                           "Loaded {} items and {} heroes\n{}").format(
            len(export["items"]), len(export["heroes"]), Path(selected).name))

    def idle(self):
        self.app.gear_active = self.thread = self.deadline = None
        self.source.configure(state="readonly")
        self.load_btn.configure(state="normal")
        self.register_btn.configure(state="normal")
        self.cancel.configure(state="disabled")
        self.primary.configure(text=tr("장비 추출", "Export gear"), command=self.start, state="normal")

    def start(self):
        if self.thread:
            return
        if busy(self.app):
            messagebox.showinfo(self.title, tr("매크로 또는 업데이트를 먼저 종료하세요.",
                                               "Stop all macros or finish the update first."), parent=self.panel)
            return
        controller = serial = None
        index = self.source.current()
        if index > 0:
            session = self.app.sessions[index-1]
            session.ensure_ui_built()
            if session.backend_type_var.get() == "adb":
                controller = session.adb_controller
                serial = getattr(controller, "device_id", None)
            if not serial:
                messagebox.showerror(self.title, tr("선택한 세션의 ADB 연결을 확인하세요.",
                                                    "Check the selected ADB connection."), parent=self.panel)
                return
            if not messagebox.askokcancel(self.title, tr("게임을 재실행합니다. 진행 중인 전투가 중단될 수 있습니다.",
                                                         "Restarting the game may interrupt a battle."), parent=self.panel):
                return
        self.gear_list.clear()
        self.stop.clear()
        self.cancelled.clear()
        self.cleanup_warning = False
        self.progress.configure(value=0)
        self.status.set(tr("수집 준비 중", "Preparing capture"))
        for widget in (self.primary, self.source, self.load_btn, self.register_btn):
            widget.configure(state="disabled")
        self.cancel.configure(state="normal")
        self.app.gear_active = self
        self.thread = threading.Thread(target=collect, args=(
            controller, (serial, index > 0, None), self.stop, self.cancelled,
            lambda key, value: self.messages.put((key, value))), daemon=False)
        self.thread.start()
        self.panel.after(150, self.poll)

    def finish(self):
        self.stop.set()
        self.deadline = None
        self.primary.configure(state="disabled")
        self.status.set(tr("수집 종료 중", "Stopping collection"))

    def close(self, exit_app=False):
        if self.thread:
            self.exit_app |= exit_app
            self.cancelled.set()
            self.finish()
            self.cancel.configure(state="disabled")

    def poll(self):
        while not self.messages.empty():
            key, value = self.messages.get_nowait()
            self.deadline = None
            if key == "done":
                if self.cancelled.is_set() and not self.cleanup_warning:
                    self.status.set(tr("추출을 취소했습니다.", "Export cancelled."))
                if self.completion_warnings and not self.cancelled.is_set():
                    messagebox.showwarning(self.title, "\n\n".join(self.completion_warnings), parent=self.panel)
                self.completion_warnings.clear()
                self.idle()
                if self.exit_app:
                    self.app.root.after_idle(self.app._on_closing)
                return
            if key == "cleanup":
                self.cleanup_warning = True
            elif self.cancelled.is_set():
                continue
            if key in ("ready", "recording"):
                if not self.stop.is_set():
                    self.deadline = value
                    self.recording = key == "recording"
                    if self.recording:
                        self.primary.configure(text=tr("수집 종료", "Finish collection"), state="normal", command=self.finish)
            elif key == "timeout":
                self.primary.configure(state="disabled")
                self.completion_warnings.append(tr(
                    "5분이 지나 수집을 자동 종료했습니다. 일부 장비 데이터가 누락될 수 있습니다.",
                    "Collection ended automatically after 5 minutes. Gear data may be incomplete."))
            elif key == "registering":
                self.status.set(tr("기기 자동 등록 중입니다...", "Registering device..."))
            elif key == "processing":
                self.primary.configure(state="disabled")
                self.cancel.configure(state="disabled")
                self.status.set(tr("해석 서버에서 처리 중입니다.", "Decoding on server."))
            elif key == "result":
                self.progress.configure(value=100)
                export, included, missing_items, missing_heroes, filename, _excluded = value
                self.gear_list.show(export, included)
                self.status.set(tr("장비 {}개 · 영웅 {}명 저장   (미확인 장비 {}개 · 영웅 {}명 제외)\ngears/{}",
                                   "Saved {} items and {} heroes. Skipped {} unknown items and {} heroes.\ngears/{}").format(
                    len(export["items"]), len(export["heroes"]), missing_items, missing_heroes, filename))
            else:
                text = tr(*ERRORS.get(key, ERRORS["failure"]))
                if key == "limit" and value:
                    text = tr("요청 한도에 도달했습니다. {}초 후 다시 추출해 주세요. 자동 재전송하지 않습니다.",
                              "Rate limit reached. Export again in {} seconds. No automatic retry.").format(value)
                self.status.set(text)
                messagebox.showerror(self.title, text, parent=self.panel)
        if self.deadline is not None:
            left = max(0, self.deadline - time.monotonic())
            duration = gear_pktmon.RECORD_SECONDS if self.recording else gear_pktmon.WAIT_SECONDS
            self.progress.configure(value=100 * (1 - left / duration))
            guide = (tr("수집 중", "Recording") if self.recording else
                     tr("에픽세븐 응답 대기 중", "Waiting for Epic Seven"))
            self.status.set(guide + tr(" · {}초 남음", " · {}s left").format(int(left + .999)))
        self.panel.after(150, self.poll)
