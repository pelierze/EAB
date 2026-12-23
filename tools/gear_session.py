"""Only the guard process modifies Windows' shared Pktmon configuration."""
from contextlib import contextmanager
import ctypes as c
import multiprocessing as mp
import os
from pathlib import Path
import subprocess as sp
import time
import uuid

SYSTEM = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32"
PKT = str(SYSTEM / "pktmon.exe")
HIDDEN = getattr(sp, "CREATE_NO_WINDOW", 0)
PORTS = (3333, 5222)
WAIT_SECONDS = 120
RECORD_SECONDS = 300
BUSY = "busy or unsupported locale"
CLEANUP = "check session state"


@contextmanager
def exclusive():
    # Lifetime follows the guard's kernel handle, including abnormal termination.
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (c.c_void_p, c.c_int, c.c_wchar_p)
    kernel.CreateMutexW.restype = c.c_void_p
    kernel.CloseHandle.argtypes = (c.c_void_p,)
    c.set_last_error(0)
    handle = kernel.CreateMutexW(None, False, r"Global\EAB.Gear.Pktmon")
    error = c.get_last_error()
    if not handle:
        raise RuntimeError(BUSY)
    try:
        if error == 183:  # ERROR_ALREADY_EXISTS
            raise RuntimeError(BUSY)
        yield
    finally:
        kernel.CloseHandle(handle)


def control(*args):
    return sp.run([PKT, *args], stdout=sp.PIPE, stderr=sp.STDOUT, timeout=10, creationflags=HIDDEN)


def text_of(result):
    if result.returncode:
        return ""
    for encoding in ("utf8", "cp949", "cp1252"):
        try:
            return " ".join(result.stdout.decode(encoding).split())
        except UnicodeError:
            continue
    return ""


def etw_session_state(name="PktMon"):
    """Query ETW session state language-independently via ControlTraceW."""
    if os.name != "nt":
        return "unknown", 0
    try:
        props_size = 120 + 2048
        buf = c.create_string_buffer(props_size)
        import struct
        struct.pack_into("<I", buf, 0, props_size)      # Wnode.BufferSize
        struct.pack_into("<I", buf, 44, 0x00020000)     # WNODE_FLAG_TRACED_GUID
        struct.pack_into("<I", buf, 112, 120 + 1024)    # LogFileNameOffset
        struct.pack_into("<I", buf, 116, 120)           # LoggerNameOffset
        api = c.WinDLL("advapi32", use_last_error=True)
        api.ControlTraceW.argtypes = (c.c_uint64, c.c_wchar_p, c.c_void_p, c.c_uint32)
        api.ControlTraceW.restype = c.c_uint32
        rc = api.ControlTraceW(0, name, buf, 0)  # EVENT_TRACE_CONTROL_QUERY = 0
        if rc == 4201:  # ERROR_WMI_INSTANCE_NOT_FOUND
            return "absent", 0
        if rc == 0:
            mode = struct.unpack_from("<I", buf, 64)[0]
            return "active", mode
        return "unknown", 0
    except Exception:
        return "unknown", 0


def idle(status):
    text = text_of(status)
    if not text:
        return False
    if text in ("패킷 모니터가 실행되고 있지 않습니다.", "Packet Monitor is not running."):
        return True
    ends_sentence = text.endswith((".", "。"))
    has_cjk = any(ord(ch) > 0x2E80 for ch in text)
    enough_structure = (has_cjk and len(text) >= 6) or (len(text.split()) >= 3)
    if (ends_sentence and enough_structure
            and ":" not in text and "：" not in text
            and not any(ch.isascii() and ch.isdigit() for ch in text)
            and ".etl" not in text.lower()
            and etw_session_state()[0] != "active"):
        return True
    return False


def no_filters(filters):
    text = text_of(filters)
    if not text:
        return False
    if text in ("패킷 필터: 없음", "Packet Filters: None"):
        return True
    return not any(byte in b"0123456789" for byte in filters.stdout)


def available(status, filters):
    return idle(status) and no_filters(filters)


def own_filters(result, names):
    # Only accept complete rows. Do not silently skip a malformed/foreign entry.
    if result.returncode or not names:
        return False
    entries = []
    for line in result.stdout.splitlines():
        fields = line.split()
        if not fields:
            continue
        if fields[0].isdigit():
            entries.append(fields[1:])
        elif any(byte in b"0123456789" for byte in line):
            return False
    return entries == [[name.encode(), b"TCP", str(port).encode()] for port, name in names.items()]


def realtime_only(status):
    if not status:
        return False
    low = status.lower()
    if ("로깅 모드: 실시간 로그 파일: 최대 파일 크기:" in status
            or "logging mode: real-time log file: maximum file size:" in low):
        return True
    if ".etl" in low:
        return False
    colons = status.count(":") + status.count("：")
    return colons >= 2


def trace(action, name):
    args = ["create", "trace", name, "-rt", "-p", "Microsoft-Windows-PktMon", "0x10", "4"]
    if action == "stop":
        args = ["stop", name]
    sp.run([str(SYSTEM/"logman.exe"), *args, "-ets"], stdout=sp.DEVNULL,
           stderr=sp.DEVNULL, timeout=10, check=True, creationflags=HIDDEN)


def owns_running(monitor, names):
    return (monitor.poll() is None and realtime_only(text_of(control("status")))
            and own_filters(control("filter", "list"), names) and monitor.poll() is None)


def cleanup(monitor, names, tracing):
    # The CLI has no conditional stop or per-filter delete. Recheck immediately
    # before each shared mutation, including after a failed or partial start.
    failed = False
    if tracing:
        try:
            trace("stop", tracing)
        except (OSError, sp.SubprocessError):
            failed = True
    try:
        if monitor is not None:
            if not owns_running(monitor, names):
                raise RuntimeError(CLEANUP)
            if control("stop").returncode:
                raise RuntimeError(CLEANUP)
            monitor.wait(timeout=5)
        if names:
            if not idle(control("status")) or not own_filters(control("filter", "list"), names):
                raise RuntimeError(CLEANUP)
            if control("filter", "remove").returncode:
                raise RuntimeError(CLEANUP)
        if failed or not available(control("status"), control("filter", "list")):
            raise RuntimeError(CLEANUP)
    except (OSError, sp.SubprocessError) as exc:
        raise RuntimeError(CLEANUP) from exc


def closed(pipe, timeout=0):
    try:
        return pipe.poll(timeout)
    except (EOFError, OSError):
        return True


def guard(pipe, dry_run):
    if not available(control("status"), control("filter", "list")):
        raise RuntimeError(BUSY)
    token = uuid.uuid4().hex
    names = {}
    monitor = tracing = None
    try:
        for port in ((59133, 59134) if dry_run else PORTS):
            if closed(pipe):
                return
            if names and (not idle(control("status")) or not own_filters(control("filter", "list"), names)):
                raise RuntimeError(CLEANUP)
            name = "E" + token[:9] + str(port)
            if control("filter", "add", name, "-t", "TCP", "-p", str(port)).returncode:
                raise RuntimeError("filter not installed")
            names[port] = name
        if not idle(control("status")) or not own_filters(control("filter", "list"), names):
            raise RuntimeError(CLEANUP)
        if closed(pipe):
            return
        monitor = sp.Popen([PKT, "start", "--capture", "--log-mode", "real-time",
                            "--file-name", "NUL", "--pkt-size", "0"],
                           stdout=sp.DEVNULL, stderr=sp.DEVNULL, creationflags=HIDDEN)
        time.sleep(1)
        if not owns_running(monitor, names):
            raise RuntimeError(CLEANUP)
        name = "EABGear-" + token
        trace("start", name)
        tracing = name
        pipe.send(name)
        deadline = time.monotonic() + WAIT_SECONDS + RECORD_SECONDS + 20
        # An explicit finish or EOF (even a killed parent) wakes this wait.
        while not closed(pipe, .25):
            if monitor.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError(CLEANUP)
    finally:
        cleanup(monitor, names, tracing)


def worker(pipe, dry_run):
    with pipe:
        try:
            with exclusive():
                guard(pipe, dry_run)
                pipe.send("clean")
        except Exception as exc:
            try:
                pipe.send(BUSY if str(exc) == BUSY else CLEANUP)
            except (EOFError, OSError):
                pass
            raise SystemExit(1)


@contextmanager
def session(dry_run):
    ctx = mp.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=worker, args=(child, dry_run), name="EAB gear guard")
    with parent:
        try:
            proc.start()
        finally:
            child.close()
        busy = ready = False
        try:
            if not parent.poll(70):
                raise RuntimeError(CLEANUP)
            try:
                name = parent.recv()
            except (EOFError, OSError) as exc:
                raise RuntimeError(CLEANUP) from exc
            if name == BUSY:
                busy = True
                raise RuntimeError(BUSY)
            if not name.startswith("EABGear-"):
                raise RuntimeError(CLEANUP)
            ready = True
            yield name, proc
        finally:
            confirmed = False
            try:
                if ready:
                    parent.send("finish")
                    confirmed = parent.poll(90) and parent.recv() == "clean"
            except (EOFError, OSError):
                pass
            finally:
                parent.close()
                proc.join(5 if ready else 90)
                code = proc.exitcode
                if code is not None:
                    proc.close()
            if not busy and (not confirmed or code != 0):
                raise RuntimeError(CLEANUP)
