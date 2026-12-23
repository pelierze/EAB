"""User-initiated EAB export for a single BlueStacks instance."""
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

from tools import gear_pktmon
from . import i18n
from .gear_access import RegistrationError, ensure_registered, post_gear
from .gear_catalog_sync import refresh_catalog
from .gear_format import active_set_labels_ko, hero_display_name, optimizer_export, summarize_skipped


def tr(ko, en):
    return en if i18n.get_language() == "en" else ko


def admin():
    return os.name == "nt" and bool(ctypes.windll.shell32.IsUserAnAdmin())


def players():
    result = subprocess.run(
        [str(gear_pktmon.SYSTEM / "tasklist.exe"), "/FI", "IMAGENAME eq HD-Player.exe", "/FO", "CSV", "/NH"],
        capture_output=True, timeout=6, creationflags=gear_pktmon.HIDDEN, check=True)
    return [int(row[1]) for row in csv.reader(result.stdout.decode("ascii", "ignore").splitlines())
            if len(row) > 1 and row[0].lower() == "hd-player.exe" and row[1].isdigit()]


def local_player(serial):
    match = re.fullmatch(r"(emulator-|127\.0\.0\.1:|localhost:)([0-9]{1,5})", serial or "")
    if not match:
        return None
    port = int(match[2]) + int(match[1] == "emulator-")
    owners = {struct.unpack_from("<I", row, 20)[0] for row in gear_pktmon.tcp_rows()
              if struct.unpack_from("<I", row)[0] == 2 and struct.unpack_from("!H", row, 8)[0] == port}
    return owners.pop() if len(owners) == 1 else None


def restart(controller, serial, pid):
    if not serial or controller.device_id != serial or local_player(serial) != pid:
        raise RuntimeError("wrong player")
    proc = controller._run_adb(
        ["-s", serial, "shell", "am", "start", "-S", "-n",
         "com.stove.epic7.google/kr.supercreative.epic7.AppActivity"], timeout=12)
    if proc.returncode or b"Error" in (proc.stdout + proc.stderr):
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
        pid = local_player(serial)
        if pid not in running:
            if automatic or len(running) != 1:
                post("player", None)
                return
            pid = running[0]

        def ready(deadline):
            post("ready", deadline)
            if automatic:
                restart(controller, serial, pid)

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
                        diag_dir = folder / "diagnostics"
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
    "no_packets": ("1분 동안 게임 연결을 찾지 못했습니다. 재실행 후 타이틀 화면을 눌러 로비까지 진입하세요.", "No game connection in 60 seconds. Tap the title screen after restart and enter the lobby."),
    "no_events": ("게임 연결은 확인했지만 Windows에서 응답을 수집하지 못했습니다. 게임이 로비까지 진입했는지 확인하세요.", "Game connection detected, but Windows captured no response. Check that you reached the lobby."),
    "unverified_flow": ("선택한 블루스택의 응답인지 확인하지 못했습니다. 다른 인스턴스를 닫고 다시 시도하세요.", "Could not verify the selected BlueStacks connection. Close other instances and retry."),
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
    "player": ("블루스택 한 개만 실행하거나 해당 인스턴스의 로컬 ADB 연결을 확인하세요.", "Run one BlueStacks instance or check its local ADB connection."),
    "busy": ("다른 수집 세션이 있거나 지원되지 않는 Windows 환경입니다.", "Another session is active or this Windows configuration is unsupported."),
    "login": ("로그인 응답이 없습니다. 수집 시작 후 게임을 다시 실행하세요.", "No login response. Restart the game after starting collection."),
    "storage": ("창고 응답을 확인하지 못했습니다. 창고를 열고 로딩이 끝난 뒤 수집을 종료하세요.", "Let equipment storage finish loading before ending collection."),
    "restart": ("게임 재실행에 실패했습니다. 직접 재실행으로 다시 시도하세요.", "Game restart failed. Retry with manual restart."),
    "cleanup": ("캡처 정리를 확인할 수 없어 전송하지 않았습니다. 다른 진단 도구를 중지하지 말고 Pktmon 상태와 필터를 확인하세요.", "Cleanup unconfirmed. Nothing was sent. Check Pktmon status and filters without stopping other diagnostics."),
    "mixed": ("서로 맞지 않는 데이터입니다. 한 계정으로 다시 시도하세요.", "Inconsistent records. Retry with one account."),
    "failure": ("장비 추출에 실패했습니다. 블루스택 연결과 Windows 권한을 확인하세요.", "Export failed. Check BlueStacks and Windows permissions."),
}


class GearList:
    def __init__(self, parent):
        self.frame = ttk.Frame(parent)
        self.summary = ttk.Label(self.frame)
        self.summary.pack(anchor="w", pady=(0, 4))
        columns = ("id", "gear", "set", "level", "enhance", "main", "owner", "storage")
        self.table = ttk.Treeview(self.frame, columns=columns, show="headings", height=6, selectmode="browse")
        scroll = ttk.Scrollbar(self.frame, command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.table.pack(fill="both", expand=True)
        for key, width in zip(columns, (105, 90, 115, 55, 65, 200, 190, 75)):
            self.table.column(key, width=width, minwidth=40, anchor="center")
        self.result = None

    def clear(self):
        self.frame.pack_forget()
        self.result = None
        self.table.delete(*self.table.get_children())

    def show(self, export, included):
        self.clear()
        self.result = export, included
        heroes = export["heroes"]
        counts = Counter(h["code"] for h in heroes)
        lang = i18n.get_language()
        owners = {}
        for h in heroes:
            display = hero_display_name(h["code"], h["name"], lang=lang)
            owners[str(h["id"])] = f"{display} (ID {h['id']})" if counts[h["code"]] > 1 else display
        headings = (tr("장비 ID", "Item ID"), tr("부위", "Slot"), tr("세트", "Set"),
                    tr("레벨", "Level"), tr("강화", "Enhance"), tr("주옵션 (+15)", "Main (+15)"),
                    tr("착용 상태", "Equipped by"), tr("창고", "Storage"))
        for key, title in zip(self.table["columns"], headings):
            self.table.heading(key, text=title)
        slots = {"Weapon": "무기", "Helmet": "투구", "Armor": "갑옷",
                 "Necklace": "목걸이", "Ring": "반지", "Boots": "신발"}
        stats = {"Attack": "공격력", "Defense": "방어력", "Health": "생명력", "Speed": "속도",
                 "CriticalHitChance": "치명확률", "CriticalHitDamage": "치명피해",
                 "EffectResistance": "효과저항", "Effectiveness": "효과적중"}
        sets = {"Hit": "적중", "Attack": "공격", "Unity": "협공", "Counter": "반격",
                "Destruction": "파멸", "Critical": "치명", "Immunity": "면역", "Health": "생명",
                "Penetration": "관통", "Rage": "분노", "Resist": "저항", "Revenge": "복수",
                "Injury": "상처", "Speed": "속도", "Lifesteal": "흡혈", "Protection": "수호",
                "Torrent": "격류", "Defense": "방어", "Reversal": "역습", "Riposte": "응수",
                "Pursuit": "추격", "Warfare": "개전", "Weakening": "쇠약", "Fervor": "광폭"}
        sets.update(active_set_labels_ko())
        warehouse = 0
        for item in export["items"]:
            stored = item.get("storage", False)
            owner = item["ingameEquippedId"]
            if stored:
                warehouse += 1
                state = tr("장비 보관함", "Equipment storage")
            elif owner == "undefined":
                state = tr("미착용", "Unequipped")
            else:
                state = owners.get(owner, tr("미확인", "Unknown") + f" (ID {owner})")
            main = item["main"]
            stat = main["type"].removesuffix("Percent")
            suffix = "%" if stat != main["type"] else ""
            stat = tr(stats.get(stat, stat), stat)
            slot = item["gear"]
            set_name = item["set"].removesuffix("Set")
            self.table.insert("", "end", values=(
                item["id"], tr(slots.get(slot, slot), slot), tr(sets.get(set_name, set_name), set_name),
                item["level"], f"+{item['enhance']}", f"{stat} {main['value']:g}{suffix}", state,
                "☑" if stored else "☐"))
        count = str(warehouse) if included else tr("미수집", "Not collected")
        self.summary.configure(text=tr("보관함 ({}) · 창고 ({})", "Inventory ({}) · Storage ({})").format(
            len(export["items"]) - warehouse, count))
        self.frame.pack(fill="both", expand=True, pady=(12, 0))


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
        label("관리자 권한으로 EAB를 실행하고 블루스택에서 전투를 마쳐 주세요. 직접 재실행할 때는 블루스택을 하나만 열어 두세요.",
              "Run EAB as administrator and finish battles in BlueStacks. Keep one instance open for manual restart.")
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
        self.labels.extend([(self.cancel, "취소", "Cancel"), (folder, "저장 폴더 열기", "Open gears folder")])
        register = ttk.Button(bar, command=self.reset_device)
        register.pack(side="right", padx=6)
        self.labels.append((register, "기기 초기화", "Reset device"))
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
            self.gear_list.show(*self.gear_list.result)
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

    def idle(self):
        self.app.gear_active = self.thread = self.deadline = None
        self.source.configure(state="readonly")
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
        for widget in (self.primary, self.source):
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
                export, included, missing_items, missing_heroes, filename, excluded = value
                self.gear_list.show(export, included)
                self.status.set(tr("장비 {}개 · 영웅 {}명 저장   (미확인 장비 {}개 · 영웅 {}명 제외)\ngears/{}",
                                   "Saved {} items and {} heroes. Skipped {} unknown items and {} heroes.\ngears/{}").format(
                    len(export["items"]), len(export["heroes"]), missing_items, missing_heroes, filename))
                if excluded:
                    self.completion_warnings.append(tr(
                        "장비 추출을 완료하고 결과를 저장했습니다.\n\n"
                        "에픽세븐 응답인지 확인할 수 없는 데이터는 전송 대상에서 제외했습니다. "
                        "장비가 누락됐다면 블루스택에서 다른 앱을 닫고 다시 추출해 주세요.",
                        "Gear export complete. The results were saved.\n\n"
                        "Unverified responses were excluded from the upload. If any gear is missing, "
                        "close other apps in BlueStacks and try again."))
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
