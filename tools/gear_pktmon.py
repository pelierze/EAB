"""Bounded Windows Pktmon compatibility probe. Aggregate diagnostics only."""
import ctypes as c
from collections import deque
import os
from pathlib import Path
import struct
from contextlib import contextmanager, nullcontext
import sys
import threading
import time
import uuid

if __package__:
    from .gear_session import HIDDEN, SYSTEM, PORTS, WAIT_SECONDS, RECORD_SECONDS, session
else:
    from gear_session import HIDDEN, SYSTEM, PORTS, WAIT_SECONDS, RECORD_SECONDS, session


class Consumer:
    """Use the x64 EVENT_TRACE_LOGFILEW / EVENT_RECORD layout on Windows 10."""
    def __init__(self, receive, name):
        if c.sizeof(c.c_void_p) != 8:
            raise RuntimeError("requires 64-bit Python")
        self.api = c.WinDLL('advapi32', use_last_error=True)
        self.api.OpenTraceW.restype = c.c_uint64
        self.api.CloseTrace.argtypes = [c.c_uint64]
        self.config = c.create_string_buffer(448)
        self.name = c.create_unicode_buffer(name)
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
                if self.events > 100_000:
                    self.errors += 1
                if not self.errors:
                    # ProcessTrace converts timestamps to Windows FILETIME by default.
                    stamp = c.c_uint64.from_address(addr+16).value
                    receive(c.string_at(ptr+34, n), stamp)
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
    for _ in range(4):
        rc = api(None, c.byref(size), False, 2, 5, 0)
        if rc not in (0, 122) or size.value < 4:
            return
        buf_size = size.value + 1024
        size.value = buf_size
        table = c.create_string_buffer(buf_size)
        rc = api(table, c.byref(size), False, 2, 5, 0)
        if rc == 0:
            count = struct.unpack_from('<I', table)[0]
            max_count = max(0, (size.value - 4) // 24)
            for i in range(min(count, max_count)):
                base = 4 + 24 * i
                yield table[base:base + 24]
            return
        if rc != 122:
            return


def tcp6_listener_owners(port):
    """Return owning PIDs of IPv6 TCP LISTEN sockets on the given local port."""
    if os.name != "nt":
        return set()
    api = c.windll.iphlpapi.GetExtendedTcpTable
    size = c.c_ulong()
    owners = set()
    for _ in range(4):
        rc = api(None, c.byref(size), False, 23, 3, 0)
        if rc not in (0, 122) or size.value < 4:
            return owners
        buf_size = size.value + 1024
        size.value = buf_size
        table = c.create_string_buffer(buf_size)
        rc = api(table, c.byref(size), False, 23, 3, 0)
        if rc == 0:
            count = struct.unpack_from('<I', table)[0]
            max_count = max(0, (size.value - 4) // 56)
            for i in range(min(count, max_count)):
                base = 4 + 56 * i
                lport = struct.unpack_from('!H', table, base + 20)[0]
                if lport == port:
                    owner = struct.unpack_from('<I', table, base + 52)[0]
                    if owner:
                        owners.add(owner)
            return owners
        if rc != 122:
            return owners
    return owners


def player_flows(pid):
    """Snapshot the selected player’s current IPv4 TCP connections."""
    result = set()
    for table in tcp_rows():
        owner = struct.unpack_from('<I', table, 20)[0]
        src = struct.unpack_from('!H', table, 16)[0]
        if owner == pid and src in PORTS:
            dst = struct.unpack_from('!H', table, 8)[0]
            result.add((table[12:16]+table[4:8], src, dst))
    return result


def foreign_flows(pid):
    """Snapshot IPv4 TCP connections on game ports owned by other PIDs."""
    result = set()
    for table in tcp_rows():
        state = struct.unpack_from('<I', table, 0)[0]
        owner = struct.unpack_from('<I', table, 20)[0]
        src = struct.unpack_from('!H', table, 16)[0]
        if owner and state != 11 and owner != pid and src in PORTS:
            dst = struct.unpack_from('!H', table, 8)[0]
            result.add((table[12:16]+table[4:8], src, dst))
    return result


def stitch_boundary(verified_parts, boundary_parts):
    """Extend a verified byte stream with contiguous opening/closing edge segments."""
    base = join_segments(verified_parts)
    if base is None:
        return None
    if not boundary_parts:
        return base
    origin = min(verified_parts)
    if max(verified_parts) - origin > 2**31:
        origin = min(i for i in verified_parts if i >= 2**31)

    def rel(seq):
        diff = (seq - origin) % 2**32
        return diff - 2**32 if diff >= 2**31 else diff

    items = [(rel(seq), data) for seq, data in boundary_parts.items()]
    cur = bytearray(base)
    cur_start = 0

    def consistent(s, d):
        end = cur_start + len(cur)
        ov_start = max(s, cur_start)
        ov_end = min(s + len(d), end)
        if ov_start >= ov_end:
            return True
        return d[ov_start - s:ov_end - s] == cur[ov_start - cur_start:ov_end - cur_start]

    while True:
        cur_end = cur_start + len(cur)
        back = [it for it in items if it[0] < cur_start <= it[0] + len(it[1])]
        fwd = [it for it in items if it[0] <= cur_end < it[0] + len(it[1])]
        if back:
            s, d = min(back, key=lambda it: it[0])
            if not consistent(s, d):
                return None
            cur = bytearray(d[:cur_start - s]) + cur
            cur_start = s
            continue
        if fwd:
            s, d = max(fwd, key=lambda it: it[0] + len(it[1]))
            if not consistent(s, d):
                return None
            cur.extend(d[cur_end - s:])
            continue
        break

    for s, d in items:
        if not consistent(s, d):
            return None
    return bytes(cur)


EMULATOR_EXES = frozenset((
    "hd-player.exe",
    "ld9boxheadless.exe",
    "ldvboxheadless.exe",
    "mumuvmmsvc.exe",
    "mumuheadless.exe",
    "nemuheadless.exe",
    "noxvmhandle.exe",
    "memuheadless.exe",
))
STOVE_EXES = frozenset(("epicseven.exe", "epic7.exe"))
PLAYER_EXES = EMULATOR_EXES | STOVE_EXES


def process_exe_name(pid):
    """Return the lowercase executable basename for a live Windows PID, or None."""
    if os.name != "nt" or not isinstance(pid, int) or not 0 < pid < 2**32:
        return None
    kernel = c.windll.kernel32
    kernel.OpenProcess.restype = c.c_void_p
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        name = c.create_unicode_buffer(32768)
        size = c.c_ulong(len(name))
        if not kernel.QueryFullProcessImageNameW(c.c_void_p(handle), 0, name, c.byref(size)):
            return None
        return Path(name.value).name.lower() or None
    except (OSError, ValueError):
        return None
    finally:
        kernel.CloseHandle(c.c_void_p(handle))


def _player_alive(pid):
    """Return True if pid is a live supported game player process."""
    if os.name != "nt" or not isinstance(pid, int) or not 0 < pid < 2**32:
        return False
    kernel = c.windll.kernel32
    kernel.OpenProcess.restype = c.c_void_p
    handle = kernel.OpenProcess(0x1000 | 0x100000, False, pid)
    if not handle:
        return False
    try:
        name = c.create_unicode_buffer(32768)
        size = c.c_ulong(len(name))
        if not kernel.QueryFullProcessImageNameW(c.c_void_p(handle), 0, name, c.byref(size)):
            return False
        if Path(name.value).name.lower() not in PLAYER_EXES:
            return False
        return kernel.WaitForSingleObject(c.c_void_p(handle), 0) == 258  # WAIT_TIMEOUT
    except (OSError, ValueError):
        return False
    finally:
        kernel.CloseHandle(c.c_void_p(handle))


def dynamic_flows(locked_pid=None, exe_cache=None, allow_lock=True):
    """Snapshot flows for a dynamically tracked game player on optimizer ports."""
    cache = {} if exe_cache is None else exe_cache
    by_owner = {}
    for table in tcp_rows():
        state = struct.unpack_from('<I', table, 0)[0]
        owner = struct.unpack_from('<I', table, 20)[0]
        src = struct.unpack_from('!H', table, 16)[0]
        if owner and state != 11 and src in PORTS:
            dst = struct.unpack_from('!H', table, 8)[0]
            by_owner.setdefault(owner, set()).add((table[12:16] + table[4:8], src, dst))
    game_owners = []
    for owner in by_owner:
        if owner not in cache:
            cache[owner] = process_exe_name(owner)
        if cache[owner] in PLAYER_EXES:
            game_owners.append(owner)
    all_flows = set().union(*by_owner.values()) if by_owner else set()
    if locked_pid is not None:
        if (locked_pid in by_owner and locked_pid in game_owners) or _player_alive(locked_pid):
            current = by_owner.get(locked_pid, set())
            foreign = set()
            for owner, flows in by_owner.items():
                if owner != locked_pid:
                    foreign.update(flows)
            return current, foreign, locked_pid
        cache.pop(locked_pid, None)
        if not allow_lock:
            return set(), all_flows, locked_pid
        locked_pid = None
    if allow_lock and len(game_owners) == 1:
        locked_pid = game_owners[0]
        current = by_owner[locked_pid]
        foreign = set()
        for owner, flows in by_owner.items():
            if owner != locked_pid:
                foreign.update(flows)
        return current, foreign, locked_pid
    return set(), all_flows, locked_pid


@contextmanager
def player_process(pid):
    if not 0 < pid < 2**32:
        raise ValueError("bad PID")
    kernel = c.windll.kernel32
    kernel.OpenProcess.restype = c.c_void_p
    handle = kernel.OpenProcess(0x1000 | 0x100000, False, pid)
    if not handle:
        raise RuntimeError("player not running")
    try:
        name = c.create_unicode_buffer(32768)
        size = c.c_ulong(len(name))
        if not kernel.QueryFullProcessImageNameW(c.c_void_p(handle), 0, name, c.byref(size)):
            raise RuntimeError("unknown player")
        if Path(name.value).name.lower() not in PLAYER_EXES:
            raise RuntimeError("expected supported game player")

        def alive():
            return kernel.WaitForSingleObject(c.c_void_p(handle), 0) == 258  # WAIT_TIMEOUT

        if not alive():
            raise RuntimeError("player not running")
        yield alive
    finally:
        kernel.CloseHandle(c.c_void_p(handle))


MAX_PARTS = 32768
MAX_GROUPS = 4096


class Responses:
    def __init__(self):
        self.flows = set()
        self.windows = deque(maxlen=1024)
        self.saw_connection = False
        self.saw_response = False
        self.first_at = None
        self.wait_until = float("inf")
        self.timed_out = False
        self.excluded_unverified = False
        self.parts = {}
        self.total = self.segments = 0
        self.conflicts = set()
        self.boundary = {}
        self.boundary_edges = {}
        self.boundary_total = 0
        self.boundary_segments = 0
        self.boundary_conflicts = set()
        self.locked_pid = None
        self._exe_cache = {}

    def refresh(self, pid):
        if pid is None:
            current, foreign, self.locked_pid = dynamic_flows(
                self.locked_pid, self._exe_cache, allow_lock=(self.first_at is None)
            )
        else:
            current = player_flows(pid)
            foreign = foreign_flows(pid)
        stamp = time.time_ns() // 100 + 116444736000000000
        self.saw_connection |= bool(current)
        if self.windows and stamp <= self.windows[-1][2]:
            self.windows.clear()
        self.windows.append((current, foreign, stamp))
        self.flows = current

    def owned_at(self, flow, stamp):
        if stamp is None:
            return flow in self.flows
        # A delayed ETW event must fall between observations of the same
        # player socket. Never keep a closed socket in the live allowlist.
        recent = tuple(self.windows)
        if not recent:
            return False
        if stamp >= recent[-1][2]:
            return stamp - recent[-1][2] <= 2_500_000 and flow in recent[-1][0]
        for i in range(len(recent)-2, -1, -1):
            sockets, _, when = recent[i]
            if when <= stamp:
                next_sockets, _, next_when = recent[i+1]
                return 0 < next_when - when <= 2_500_000 and flow in sockets and flow in next_sockets
        return False

    def boundary_edge(self, flow, stamp):
        if stamp is None:
            return None
        recent = tuple(self.windows)
        if len(recent) < 2 or stamp < recent[0][2] or stamp >= recent[-1][2]:
            return None
        for i in range(len(recent)-2, -1, -1):
            s0, f0, t0 = recent[i]
            if t0 <= stamp:
                s1, f1, t1 = recent[i+1]
                if not 0 < t1 - t0 <= 2_500_000:
                    return None
                if flow not in s0 and flow not in f0 and flow in s1:
                    return ("open", t1)
                if flow in s0 and flow not in s1 and flow not in f1:
                    return ("close", t0)
                return None
        return None

    def receive(self, packet, stamp=None):
        parsed = segment(packet)
        if not parsed:
            return
        flow, ack, seq, data = parsed
        key = flow, ack
        now = time.monotonic()
        if not self.owned_at(flow, stamp):
            edge = self.boundary_edge(flow, stamp)
            if edge is None:
                self.saw_response = True
                self.excluded_unverified = True
                return
            self.saw_response = True
            if self.first_at is None:
                if now >= self.wait_until:
                    return
            elif now >= self.first_at + RECORD_SECONDS:
                return
            if key not in self.boundary and len(self.boundary) >= MAX_GROUPS:
                return
            bparts = self.boundary.setdefault(key, {})
            if seq not in bparts:
                if self.boundary_segments >= MAX_PARTS:
                    return
                self.boundary_segments += 1
            old = bparts.get(seq, b'')
            if not data.startswith(old) and not old.startswith(data):
                self.boundary_conflicts.add(key)
            if len(data) > len(old):
                added = len(data) - len(old)
                if self.boundary_total + added > 16*1024*1024:
                    return
                self.boundary_total += added
                bparts[seq] = data
            edges = self.boundary_edges.setdefault(key, {"open": set(), "close": set()})
            edges[edge[0]].add(edge[1])
            if (self.first_at is None and (edges["open"] & edges["close"])
                    and key not in self.boundary_conflicts):
                self.first_at = now
            return
        if self.first_at is None:
            if now >= self.wait_until:
                return
            self.first_at = now
        if now >= self.first_at + RECORD_SECONDS:
            return
        if key not in self.parts and len(self.parts) >= MAX_GROUPS:
            raise ValueError("too many responses")
        parts = self.parts.setdefault(key, {})
        if seq not in parts:
            self.segments += 1
            if self.segments > MAX_PARTS:
                raise ValueError("too many segments")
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
            if key in self.conflicts:
                continue
            bparts = None if key in self.boundary_conflicts else self.boundary.get(key)
            block = stitch_boundary(parts, bparts)
            if block and len(block) > 16384:
                yield block
        for key, edges in self.boundary_edges.items():
            if key in self.parts or key in self.conflicts or key in self.boundary_conflicts:
                continue
            if edges["open"] & edges["close"]:
                block = join_segments(self.boundary.get(key, {}))
                if block and len(block) > 16384:
                    yield block


def record(pid, responses, monitor, consumer, stop, recording, alive):
    announced = False
    while not (stop and stop.is_set()):
        if not alive():
            raise RuntimeError("player not running")
        if consumer.errors or not monitor.is_alive():
            raise RuntimeError("capture interrupted")
        now = time.monotonic()
        if responses.first_at is None:
            if now >= responses.wait_until:
                if responses.saw_response:
                    raise TimeoutError("unverified flow")
                if responses.saw_connection:
                    raise TimeoutError("no trace events")
                raise TimeoutError("no game packets")
        else:
            if not announced and recording:
                recording(responses.first_at)
                announced = True
            if now >= responses.first_at + RECORD_SECONDS:
                responses.timed_out = True
                return
        # Replace instead of accumulating sockets that may be reassigned.
        responses.refresh(pid)
        time.sleep(.01)


def capture(pid, log, *, dry_run=False, ready=None, stop=None, recording=None):
    responses = Responses()
    consumer = None
    with (nullcontext(lambda: True) if dry_run or pid is None else player_process(pid)) as alive:
        try:
            with session(dry_run) as (name, monitor):
                if not dry_run:
                    if not alive():
                        raise RuntimeError("player not running")
                    responses.refresh(pid)
                consumer = Consumer(responses.receive, name)
                responses.wait_until = time.monotonic() + WAIT_SECONDS
                print("ready", file=log, flush=True)
                if not dry_run:
                    if ready and not (stop and stop.is_set()):
                        ready(responses.wait_until)
                    record(pid, responses, monitor, consumer, stop, recording, alive)
        finally:
            if consumer:
                stats = consumer.finish()
                print("events", stats, "flows", len(responses.flows), file=log)
        if not dry_run and not alive():
            raise RuntimeError("player not running")
        if stats[2] or stats[3]:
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
