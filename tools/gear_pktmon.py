"""Bounded Windows Pktmon compatibility probe. Aggregate diagnostics only."""
import ctypes as c
import os
from pathlib import Path
import struct
import subprocess as sp
import sys
import threading
import time
import uuid

SYSTEM = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32"
PKT = str(SYSTEM / "pktmon.exe")
HIDDEN = getattr(sp, "CREATE_NO_WINDOW", 0)


def control(*args):
    return sp.run([PKT, *args], stdout=sp.PIPE, stderr=sp.STDOUT, timeout=10, creationflags=HIDDEN)



def text_of(result):
    for encoding in ('utf8','cp949','cp1252'):
        try:
            return ' '.join(result.stdout.decode(encoding).split())
        except UnicodeError:
            continue
    return ''


def available(status, filters):
    return (status.returncode == filters.returncode == 0
            and text_of(status) in ('패킷 모니터가 실행되고 있지 않습니다.', 'Packet Monitor is not running.')
            and text_of(filters) in ('패킷 필터: 없음', 'Packet Filters: None'))


class Consumer:
    """Use the x64 EVENT_TRACE_LOGFILEW / EVENT_RECORD layout on Windows 10."""
    def __init__(self, receive):
        if c.sizeof(c.c_void_p) != 8:
            raise RuntimeError("requires 64-bit Python")
        self.api = c.WinDLL('advapi32', use_last_error=True)
        self.api.OpenTraceW.restype = c.c_uint64
        self.api.CloseTrace.argtypes = [c.c_uint64]
        self.config = c.create_string_buffer(448)
        self.name = c.create_unicode_buffer("E7PktProbe")
        self.errors = self.events = 0
        self.ids = set()
        provider = uuid.UUID("4d4f80d9-c8bd-4d73-bb5b-19c90402c5ac").bytes_le

        @c.WINFUNCTYPE(None, c.c_void_p)
        def record(addr):
            try:
                if c.string_at(addr+24, 16) != provider:
                    return
                size = c.c_ushort.from_address(addr+86).value
                event = c.c_ushort.from_address(addr+40).value
                self.ids.add(event)
                if event not in (160,170) or size < 34:
                    return
                ptr = c.c_void_p.from_address(addr+96).value
                if not ptr:
                    return
                n = c.c_ushort.from_address(ptr+32).value
                if n + 34 != size:
                    self.errors += 1
                    return
                self.events += 1
                receive(c.string_at(ptr+34, n))
            except Exception:
                self.errors += 1

        self.callback = record
        c.c_void_p.from_buffer(self.config,8).value = c.addressof(self.name)
        c.c_uint32.from_buffer(self.config,28).value = 0x10000100
        c.c_void_p.from_buffer(self.config,424).value = c.cast(record, c.c_void_p).value
        self.handle = c.c_uint64(self.api.OpenTraceW(self.config))
        if self.handle.value == 2**64-1:
            raise c.WinError(c.get_last_error())
        self.thread = threading.Thread(target=self.process, daemon=True)
        self.thread.start()

    def process(self):
        self.rc = self.api.ProcessTrace(c.byref(self.handle),1,None,None)

    def finish(self):
        self.thread.join(4)
        self.api.CloseTrace(self.handle)
        self.thread.join(2)
        return self.ids,self.events,self.errors,getattr(self,'rc',-1)


PORTS = (3333, 5222)


def segment(packet):
    """Only IPv4 TCP responses from the two optimizer service ports."""
    if packet[12:14] != b'\x08\x00' or len(packet) < 54:
        return
    ip = packet[14:]
    start = (ip[0] & 15) * 4
    end = int.from_bytes(ip[2:4], 'big')
    if (ip[0] >> 4 != 4 or start < 20 or ip[9] != 6 or not start+20 <= end <= len(ip)
            or int.from_bytes(ip[6:8], 'big') & 0x3fff):
        return
    src, dst, seq, ack = struct.unpack_from('!HHII', ip, start)
    offset = (ip[start+12] >> 4) * 4
    if src not in PORTS or offset < 20 or start+offset >= end:
        return
    return (ip[12:20], src, dst), ack, seq, ip[start+offset:end]


def join_segments(parts):
    """Deduplicate repeated appearances and reject missing or conflicting bytes."""
    if not parts:
        return
    origin = min(parts)
    if max(parts) - origin > 2**31:
        origin = min(i for i in parts if i >= 2**31)
    out = bytearray()
    for seq in sorted(parts, key=lambda i: (i-origin) % 2**32):
        offset = (seq-origin) % 2**32
        data = parts[seq]
        if offset > len(out):
            return
        overlap = min(len(out)-offset, len(data))
        if out[offset:offset+overlap] != data[:overlap]:
            return
        out.extend(data[overlap:])
    return bytes(out)


def tcp_rows():
    api = c.windll.iphlpapi.GetExtendedTcpTable
    size = c.c_ulong()
    api(None, c.byref(size), False, 2, 5, 0)
    table = c.create_string_buffer(size.value)
    if api(table, c.byref(size), False, 2, 5, 0):
        return
    for i in range(struct.unpack_from('<I', table)[0]):
        base = 4+24*i
        yield table[base:base+24]


def player_flows(pid):
    """Match the local socket owner even if a connection closes before ETW flush."""
    result = set()
    for table in tcp_rows():
        base = 0
        owner = struct.unpack_from('<I', table, base+20)[0]
        src = struct.unpack_from('!H', table, base+16)[0]
        if owner == pid and src in PORTS:
            dst = struct.unpack_from('!H', table, base+8)[0]
            result.add((table[base+12:base+16]+table[base+4:base+8], src, dst))
    return result


def check_player(pid):
    if not 0 < pid < 2**32:
        raise ValueError("bad PID")
    kernel = c.windll.kernel32
    kernel.OpenProcess.restype = c.c_void_p
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        raise RuntimeError("player not running")
    try:
        name = c.create_unicode_buffer(32768)
        size = c.c_ulong(len(name))
        if not kernel.QueryFullProcessImageNameW(c.c_void_p(handle), 0, name, c.byref(size)):
            raise RuntimeError("unknown player")
        if Path(name.value).name.lower() != "hd-player.exe":
            raise RuntimeError("expected BlueStacks player")
    finally:
        kernel.CloseHandle(c.c_void_p(handle))


WAIT_SECONDS = 60
RECORD_SECONDS = 300


class Responses:
    def __init__(self):
        self.flows = set()
        self.first_at = None
        self.wait_until = float("inf")
        self.timed_out = False
        self.parts = {}
        self.total = 0
        self.conflicts = set()

    def receive(self, packet):
        parsed = segment(packet)
        if not parsed or parsed[0] not in self.flows:
            return
        now = time.monotonic()
        if self.first_at is None:
            if now >= self.wait_until:
                return
            self.first_at = now
        if now >= self.first_at + RECORD_SECONDS:
            return
        flow, ack, seq, data = parsed
        key = flow, ack
        parts = self.parts.setdefault(key, {})
        old = parts.get(seq, b'')
        if not data.startswith(old) and not old.startswith(data):
            self.conflicts.add(key)
        if len(data) > len(old):
            self.total += len(data)-len(old)
            if self.total > 16*1024*1024:
                raise ValueError("session size limit")
            parts[seq] = data

    def blocks(self):
        for key, parts in self.parts.items():
            if key not in self.conflicts:
                block = join_segments(parts)
                if block and len(block) > 16384:
                    yield block


def own_filters(result, ports):
    entries = [line.split() for line in result.stdout.decode("ascii", "ignore").splitlines()
               if line.strip() and line.split()[0].isdigit()]
    return (not result.returncode and bool(ports) and len(entries) == len(ports)
            and all(fields[1:] == ['E7gear'+str(p), 'TCP', str(p)] for fields, p in zip(entries, ports)))


def realtime_only(status):
    # Windows 10 19045 reports an empty file name for the NUL device.
    return ('로깅 모드: 실시간 로그 파일: 최대 파일 크기:' in status or
            'logging mode: real-time log file: maximum file size:' in status.lower())


def trace(action):
    args = ['create','trace','E7PktProbe','-rt','-p','Microsoft-Windows-PktMon','0x10','4']
    if action == 'stop':
        args = ['stop','E7PktProbe']
    return sp.run([str(SYSTEM/'logman.exe'), *args, '-ets'], stdout=sp.DEVNULL,
                  stderr=sp.DEVNULL, timeout=10, check=True, creationflags=HIDDEN)


def record(pid, responses, monitor, consumer, stop, recording):
    announced = False
    while not (stop and stop.is_set()):
        if consumer.errors or monitor.poll() is not None:
            raise RuntimeError("capture interrupted")
        now = time.monotonic()
        if responses.first_at is None:
            if now >= responses.wait_until:
                raise TimeoutError("no game packets")
        else:
            if not announced and recording:
                recording(responses.first_at)
                announced = True
            if now >= responses.first_at + RECORD_SECONDS:
                responses.timed_out = True
                return
        responses.flows.update(player_flows(pid))
        time.sleep(.08)


def capture(pid, log, *, dry_run=False, ready=None, stop=None, recording=None):
    if not available(control('status'), control('filter','list')):
        raise RuntimeError("busy or unsupported locale")
    if not dry_run:
        check_player(pid)
    responses = Responses()
    ports = []
    monitor = consumer = None
    tracing = started = False
    try:
        for port in ((59133, 59134) if dry_run else PORTS):
            if control('filter','add','E7gear'+str(port),'-t','TCP','-p',str(port)).returncode:
                raise RuntimeError("filter not installed")
            ports.append(port)
        if not own_filters(control('filter','list'), ports):
            raise RuntimeError("filter conflict")
        monitor = sp.Popen([PKT,'start','--capture','--log-mode','real-time','--file-name','NUL',
                            '--pkt-size','0'], stdout=sp.DEVNULL, stderr=sp.DEVNULL, creationflags=HIDDEN)
        time.sleep(1)
        if monitor.poll() is not None:
            raise RuntimeError("monitor start failed")
        started = True
        status = text_of(control('status'))
        if not realtime_only(status):
            raise RuntimeError("unexpected output target")
        trace('start')
        tracing = True
        responses.wait_until = time.monotonic() + WAIT_SECONDS
        if not dry_run:
            responses.flows.update(player_flows(pid))
        consumer = Consumer(responses.receive)
        print('ready',file=log,flush=True)
        if dry_run:
            return
        if ready and not (stop and stop.is_set()):
            ready(responses.wait_until)
        record(pid, responses, monitor, consumer, stop, recording)
    finally:
        try:
            if tracing:
                trace('stop')
        finally:
            try:
                if started:
                    control('stop')
                    try:
                        monitor.wait(timeout=2)
                    except sp.TimeoutExpired:
                        monitor.terminate()
                        monitor.wait(timeout=3)
            finally:
                if consumer:
                    stats = consumer.finish()
                    print('events', stats, 'flows', len(responses.flows),file=log)
                if ports and own_filters(control('filter','list'), ports):
                    control('filter','remove')
                idle = available(control('status'), control('filter','list'))
                print('idle', idle,file=log,flush=True)
                if not idle:
                    raise RuntimeError("check session state")
            if consumer and (stats[2] or stats[3]):
                raise RuntimeError("incomplete event stream")
    return responses


def verify(responses, log):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from gear_offline import decode_login, decode_warehouse
    blocks = sorted(responses.blocks(), key=len, reverse=True)
    print('block sizes',list(map(len,blocks))[:8],file=log)
    found = storage = False
    for block in blocks:
        try:
            if len(block) < 65540:
                print('storage',len(decode_warehouse(block)),file=log)
                storage = True
                continue
            doc = decode_login(block)
        except ValueError:
            continue
        heroes = {str(h['id']) for h in doc['units'][0]}
        links = [str(r['p']) for r in doc['data'] if r.get('p')]
        extra = [str(r['p']) for r in doc['exclusive'] if r.get('p')]
        missing = set(links+extra) - heroes
        print('units',len(heroes),'regular',len(doc['data']),'exclusive',len(doc['exclusive']),
              'linked',len(links),'exclusive linked',len(extra),'missing',len(missing),
              'unequipped',len(doc['data'])+len(doc['exclusive'])-len(links)-len(extra),file=log)
        if missing:
            return 1
        found = True
    return 0 if found and storage else 1


if __name__ == '__main__':
    if os.name != 'nt' or not c.windll.shell32.IsUserAnAdmin():
        sys.exit(2)
    with open(sys.argv[1],'x',encoding='utf8') as log:
        try:
            if sys.argv[2] == 'check':
                capture(0,log,dry_run=True)
                sys.exit(0)
            sys.exit(verify(capture(int(sys.argv[2]),log),log))
        except Exception as error:
            print(type(error).__name__,str(error) if isinstance(error,RuntimeError) else '',file=log)
            sys.exit(3)
