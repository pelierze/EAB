"""User-initiated EAB export for a single BlueStacks instance."""
from collections import Counter
import csv
import ctypes
import io
import http.client
import ssl
from contextlib import contextmanager
import socket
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
from tkinter import messagebox, ttk

from tools import gear_pktmon
from . import i18n
from .gear_format import optimizer_export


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
    pass


def gear_dir():
    root = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
    return root / "gears"


def credentials():
    try:
        folder = Path(os.environ["LOCALAPPDATA"]) / "EAB" / "gear"
        ctx = ssl.create_default_context(cafile=folder / "server-public.pem")
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(folder / "client.pem", folder / "client.key", password=b"")
        return ctx
    except (OSError, KeyError):
        raise Incomplete("setup") from None


@contextmanager
def tunnel(cancelled):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    ssh = gear_pktmon.SYSTEM / "OpenSSH" / "ssh.exe"
    proc = subprocess.Popen(
        [str(ssh), "-N", "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes",
         "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=10",
         "-L", f"127.0.0.1:{port}:127.0.0.1:19443", "oci1"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=gear_pktmon.HIDDEN)
    try:
        for _ in range(60):
            if proc.poll() is not None or cancelled.is_set():
                raise Incomplete("server")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=.25):
                    break
            except OSError:
                cancelled.wait(.15)
        else:
            raise Incomplete("server")
        yield port
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


def export_data(responses, include_storage, ctx, cancelled):
    body = bytearray(b"EAB1")
    body.append(int(include_storage))
    sizes = []
    for block in responses.blocks():
        n = len(block)
        if not 16384 < n <= 2097153 or (not include_storage and n < 65540):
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
        with tunnel(cancelled) as port:
            return request_export(port, ctx, body, include_storage, cancelled)
    except (OSError, subprocess.SubprocessError):
        raise Incomplete("server") from None


def request_export(port, ctx, body, include_storage, cancelled):
    conn = http.client.HTTPSConnection("127.0.0.1", port, context=ctx, timeout=25)
    try:
        conn.connect()
        if cancelled.is_set():
            return
        conn.request("POST", "/v1/gear", body, {"Content-Type": "application/octet-stream"})
        res = conn.getresponse()
        if res.status in (401, 403):
            raise Incomplete("setup")
        if res.status in (429, 503):
            raise Incomplete("limit")
        if res.status not in (200, 422) or res.getheader("Content-Type") != "application/json":
            raise Incomplete("server")
        if res.length is None or not 0 < res.length <= 8388608:
            raise Incomplete("server")
        doc = json.loads(res.read())
        if res.status == 422 and doc.get("error") in ("mixed", "storage", "login"):
            raise Incomplete(doc["error"])
        if (res.status != 200 or doc.get("status") != "SUCCESS"
                or doc["storageIncluded"] is not include_storage or not doc["units"][0]
                or not doc["data"] or not isinstance(doc["exclusive"], list)
                or any(bool(x.get("storage")) for x in doc["data"]) != include_storage):
            raise Incomplete("server")
        return {k: doc[k] for k in ("status", "units", "data", "exclusive", "storageIncluded")}
    except (OSError, http.client.HTTPException, ValueError, AttributeError, KeyError, IndexError, TypeError):
        raise Incomplete("server") from None
    finally:
        conn.close()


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
        ctx = credentials()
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
                items, heroes = export["items"], export["heroes"]
                post("result", (export, storage, len(result["data"]) - len(items),
                                len(result["units"][0]) - len(heroes), path.name))
    except Incomplete as exc:
        post(str(exc), None)
    except Exception as exc:
        key = {"no game packets": "no_packets", "busy or unsupported locale": "busy", "check session state": "cleanup",
               "restart failed": "restart", "wrong player": "player"}.get(str(exc), "failure")
        post(key, None)
    finally:
        post("done", None)


def busy(app):
    return (app.is_closing or app.update_in_progress or
            any(s.is_running or (s.bot_thread and s.bot_thread.is_alive()) for s in app.sessions))


ERRORS = {
    "no_packets": ("1분 동안 에픽세븐 응답을 받지 못했습니다. 게임을 재실행해 다시 시도하세요.", "No Epic Seven traffic in 60 seconds. Restart the game and retry."),
    "save": ("EAB의 gears 폴더에 쓸 수 없습니다. 쓰기 권한을 확인하세요.", "Cannot write to the EAB gears folder."),
    "format": ("변환 가능한 장비가 없습니다.", "No compatible equipment found."),
    "setup": ("해석 서버 설정과 유효한 설치 인증서가 필요합니다.", "Server configuration and a valid installation certificate are required."),
    "server": ("OCI 서버 연결 또는 응답 확인에 실패했습니다. oci1 SSH 연결과 인증서를 확인하세요.", "Check the oci1 SSH connection and certificates."),
    "limit": ("요청 크기 또는 사용량 제한입니다. 잠시 후 다시 시도하세요.", "Size or rate limit reached. Try later."),
    "admin": ("관리자 권한이 필요합니다.", "Administrator privileges required."),
    "player": ("블루스택 한 개만 실행하거나 해당 인스턴스의 로컬 ADB 연결을 확인하세요.", "Run one BlueStacks instance or check its local ADB connection."),
    "busy": ("다른 수집 세션이 있거나 지원되지 않는 Windows 환경입니다.", "Another session is active or this Windows configuration is unsupported."),
    "login": ("로그인 응답이 없습니다. 수집 시작 후 게임을 다시 실행하세요.", "No login response. Restart the game after starting collection."),
    "storage": ("창고 응답이 없습니다. 창고를 열거나 창고 포함을 해제하고 다시 시도하세요.", "Storage missing. Open storage during collection or retry without it."),
    "restart": ("게임 재실행에 실패했습니다. 직접 재실행으로 다시 시도하세요.", "Game restart failed. Retry with manual restart."),
    "cleanup": ("Windows 패킷 모니터의 종료 상태를 확인하세요.", "Check Windows Packet Monitor status."),
    "mixed": ("서로 맞지 않는 데이터입니다. 한 계정으로 다시 시도하세요.", "Inconsistent records. Retry with one account."),
    "failure": ("장비 추출에 실패했습니다. 블루스택 연결과 Windows 권한을 확인하세요.", "Export failed. Check BlueStacks and Windows permissions."),
}


class GearLists:
    def __init__(self, parent):
        self.tabs = ttk.Notebook(parent)
        self.tables = []
        for _ in range(2):
            page = ttk.Frame(self.tabs)
            self.tabs.add(page)
            table = ttk.Treeview(page, columns=("id", "gear", "set", "level", "enhance", "main", "owner"),
                                 show="headings", height=6, selectmode="browse")
            scroll = ttk.Scrollbar(page, command=table.yview)
            table.configure(yscrollcommand=scroll.set)
            scroll.pack(side="right", fill="y")
            table.pack(fill="both", expand=True)
            for key, width in zip(table["columns"], (105, 90, 115, 55, 55, 200, 190)):
                table.column(key, width=width, minwidth=40, anchor="center")
            self.tables.append(table)
        self.result = None

    def clear(self):
        self.tabs.pack_forget()
        self.result = None
        for table in self.tables:
            table.delete(*table.get_children())

    def show(self, export, included):
        self.clear()
        self.result = export, included
        heroes = export["heroes"]
        counts = Counter(h["code"] for h in heroes)
        owners = {str(h["id"]): (f"{h['name']} (ID {h['id']})" if counts[h["code"]] > 1 else h["name"])
                  for h in heroes}
        headings = (tr("장비 ID", "Item ID"), tr("부위", "Slot"), tr("세트", "Set"),
                    tr("레벨", "Level"), tr("강화", "Enhance"), tr("주옵션 (+15)", "Main (+15)"),
                    tr("착용 상태", "Equipped by"))
        for table in self.tables:
            for key, title in zip(table["columns"], headings):
                table.heading(key, text=title)
        slots = {"Weapon": "무기", "Helmet": "투구", "Armor": "갑옷",
                 "Necklace": "목걸이", "Ring": "반지", "Boots": "신발"}
        stats = {"Attack": "공격력", "Defense": "방어력", "Health": "생명력", "Speed": "속도",
                 "CriticalHitChance": "치명확률", "CriticalHitDamage": "치명피해",
                 "EffectResistance": "효과저항", "Effectiveness": "효과적중"}
        sets = {"Hit": "적중", "Attack": "공격", "Unity": "협공", "Counter": "반격",
                "Destruction": "파멸", "Critical": "치명", "Immunity": "면역", "Health": "생명",
                "Penetration": "관통", "Rage": "분노", "Resist": "저항", "Revenge": "복수",
                "Injury": "상처", "Speed": "속도", "Lifesteal": "흡혈", "Protection": "수호",
                "Torrent": "격류", "Defense": "방어"}
        for item in export["items"]:
            stored = bool(item.get("storage"))
            owner = item["ingameEquippedId"]
            if stored:
                state = tr("꺼낸 후 착용", "Withdraw first")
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
            self.tables[stored].insert("", "end", values=(
                item["id"], tr(slots.get(slot, slot), slot), tr(sets.get(set_name, set_name), set_name),
                item["level"], f"+{item['enhance']}", f"{stat} {main['value']:g}{suffix}", state))
        bag, warehouse = (len(table.get_children()) for table in self.tables)
        self.tabs.tab(0, text=tr("보관함", "Inventory") + f" ({bag})")
        count = str(warehouse) if included else tr("미수집", "Not collected")
        self.tabs.tab(1, text=tr("창고", "Storage") + f" ({count})",
                      state="normal" if included else "disabled")
        self.tabs.select(0 if bag or not included else 1)
        self.tabs.pack(fill="both", expand=True, pady=(12, 0))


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
        self.deadline = None
        self.labels = []

        def label(ko, en, **kwargs):
            widget = ttk.Label(self.panel, wraplength=720, justify="left", **kwargs)
            widget.pack(anchor="w", pady=(0, 10))
            self.labels.append((widget, ko, en))

        label("장비 추출", "Gear export", font=("Segoe UI", 16, "bold"))
        label("관리자 권한으로 EAB를 실행하고 블루스택에서 전투를 마쳐 주세요. 직접 재실행할 때는 블루스택을 하나만 열어 두세요.",
              "Run EAB as administrator and finish battles in BlueStacks. Keep one instance open for manual restart.")
        label("추출을 시작하면 1분 안에 에픽세븐을 재실행하세요. 로그인 후 로비가 뜨면 수집 종료를 누르세요. 창고를 포함하려면 종료 전에 장비 창고를 열고 로딩을 기다리세요.",
              "Restart Epic Seven within a minute of starting. Finish collection after login. For storage, open the equipment storage and let it load first.")
        self.source = ttk.Combobox(self.panel, state="readonly", width=36)
        self.source.pack(anchor="w", pady=6)
        self.storage = tk.BooleanVar(self.panel, False)
        self.consent = tk.BooleanVar(self.panel, False)
        self.boxes = []
        for var, ko, en in (
            (self.storage, "창고 장비 포함", "Include storage"),
            (self.consent, "계정 정보가 포함될 수 있는 게임 응답을 OCI 해석 서버로 전송하는 데 동의합니다.",
             "I agree to send game responses that may contain account data to the OCI decoder.")):
            box = ttk.Checkbutton(self.panel, variable=var, command=self.update_start)
            box.pack(anchor="w", pady=4)
            self.labels.append((box, ko, en))
            self.boxes.append(box)
        label("첫 응답 후 5분이 지나면 자동 종료하고 전송합니다. 전송 후에는 회수할 수 없습니다. 일반 장비와 영웅을 gears 폴더에 저장합니다.",
              "After 5 minutes of recording, collection ends and uploads automatically. Uploads cannot be recalled. Regular gear and heroes are saved in gears.")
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
        self.lists = GearLists(self.panel)
        self.translate()
        self.idle()

    def translate(self):
        if self.lists.result:
            selected = self.lists.tabs.index("current")
            self.lists.show(*self.lists.result)
            self.lists.tabs.select(selected)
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

    def update_start(self):
        if not self.thread:
            self.primary.configure(state="normal" if self.consent.get() else "disabled")

    def idle(self):
        self.app.gear_active = self.thread = self.deadline = None
        self.source.configure(state="readonly")
        for box in self.boxes:
            box.configure(state="normal")
        self.cancel.configure(state="disabled")
        self.primary.configure(text=tr("장비 추출", "Export gear"), command=self.start)
        self.consent.set(False)
        self.update_start()

    def start(self):
        if self.thread or not self.consent.get():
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
        self.lists.clear()
        self.stop.clear()
        self.cancelled.clear()
        self.progress.configure(value=0)
        self.status.set(tr("수집 준비 중", "Preparing capture"))
        for widget in (self.primary, self.source, *self.boxes):
            widget.configure(state="disabled")
        self.cancel.configure(state="normal")
        self.app.gear_active = self
        self.thread = threading.Thread(target=collect, args=(
            controller, (serial, index > 0, self.storage.get()), self.stop, self.cancelled,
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
                if self.cancelled.is_set():
                    self.status.set(tr("추출을 취소했습니다.", "Export cancelled."))
                self.idle()
                if self.exit_app:
                    self.app.root.after_idle(self.app._on_closing)
                return
            if self.cancelled.is_set():
                continue
            if key in ("ready", "recording"):
                if not self.stop.is_set():
                    self.deadline = value
                    self.recording = key == "recording"
                    if self.recording:
                        self.primary.configure(text=tr("수집 종료", "Finish collection"), state="normal", command=self.finish)
            elif key == "timeout":
                self.primary.configure(state="disabled")
                messagebox.showwarning(self.title, tr(
                    "5분이 지나 수집을 자동 종료했습니다. 일부 장비 데이터가 누락될 수 있습니다.",
                    "Collection ended automatically after 5 minutes. Gear data may be incomplete."), parent=self.panel)
            elif key == "processing":
                self.primary.configure(state="disabled")
                self.cancel.configure(state="disabled")
                self.status.set(tr("OCI에서 해석 중입니다.", "Decoding on OCI."))
            elif key == "result":
                self.progress.configure(value=100)
                export, included, missing_items, missing_heroes, filename = value
                self.lists.show(export, included)
                self.status.set(tr("장비 {}개 · 영웅 {}명 저장   (미확인 장비 {}개 · 영웅 {}명 제외)\ngears/{}",
                                   "Saved {} items and {} heroes. Skipped {} unknown items and {} heroes.\ngears/{}").format(
                    len(export["items"]), len(export["heroes"]), missing_items, missing_heroes, filename))
            else:
                text = tr(*ERRORS.get(key, ERRORS["failure"]))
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
