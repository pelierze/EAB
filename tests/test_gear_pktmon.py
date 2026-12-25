import struct
import unittest
from subprocess import CompletedProcess
from unittest.mock import patch
from tools.gear_pktmon import Responses, join_segments, segment
from tools.gear_session import available, guard, own_filters, realtime_only


def packet(seq, data, port=3333, ack=1):
    ip = struct.pack('!BBHHHBBHII', 69, 0, 40+len(data), 1, 0, 64, 6, 0, 1, 2)
    tcp = struct.pack('!HHIIBBHHH', port, 50000, seq, ack, 80, 16, 1, 0, 0)
    return bytes(12)+bytes([8,0])+ip+tcp+data


def result(text):
    return CompletedProcess([], 0, text.encode())


class Probe(unittest.TestCase):
    def test_delayed_response_cannot_bridge_clock_gap_or_socket_reuse(self):
        responses = Responses()
        frame = packet(1, b'abc')
        flow = segment(frame)[0]
        with patch('tools.gear_pktmon.player_flows', side_effect=[{flow}, set(), {flow}, {flow}]), \
             patch('tools.gear_pktmon.time.time_ns', side_effect=[0, 40000000, 80000000, 500000000]):
            for _ in range(3):
                responses.refresh(42)
            for offset in (200000, 600000):
                responses.receive(frame, 116444736000000000 + offset)
            responses.refresh(42)
            responses.receive(frame, 116444736001000000)
        self.assertFalse(responses.parts)

    def test_delayed_event_only_within_verified_socket_lifetime(self):
        responses = Responses()
        frame = packet(1, b'abc')
        flow = segment(frame)[0]
        with patch('tools.gear_pktmon.player_flows', side_effect=[{flow}, {flow}, set()]), \
             patch('tools.gear_pktmon.time.time_ns', side_effect=[0, 40000000, 80000000]):
            for _ in range(3):
                responses.refresh(123)
        self.assertFalse(responses.flows)
        start = 116444736000000000
        for stamp in (start - 1, start + 600000, start + 900000):
            responses.receive(frame, stamp)
        self.assertIsNone(responses.first_at)
        responses.receive(frame, start + 200000)
        self.assertEqual(responses.total, 3)

    def test_realtime_with_filename_is_rejected(self):
        self.assertFalse(realtime_only('로깅 모드: 실시간 로그 파일: PktMon.etl 최대 파일 크기: 512MB'))
        self.assertTrue(realtime_only('로깅 모드: 실시간 로그 파일: 최대 파일 크기: 512MB'))
        self.assertFalse(realtime_only(''))

    def test_out_of_order_repeated_segments(self):
        data = bytes(range(256))*150
        assembler = Responses()
        assembler.flows.add(segment(packet(1,b'x'))[0])
        for start in reversed(range(0, len(data), 1460)):
            for _ in range(3):
                assembler.receive(packet(1000+start,data[start:start+1460]))
        self.assertEqual(list(assembler.blocks()), [data])

    def test_owner_and_port(self):
        p = packet(9, b'abc')
        self.assertIsNone(segment(packet(9,b'abc',443)))
        self.assertIsNone(segment(p[:-1]))
        self.assertIsNone(segment(bytes(54)))
        assembler = Responses()
        assembler.receive(packet(9, b'abc', 443))
        self.assertFalse(assembler.excluded_unverified)
        assembler.receive(p)
        self.assertTrue(assembler.excluded_unverified)
        self.assertFalse(assembler.parts)
        assembler.flows.add(segment(p)[0])
        assembler.receive(p)
        assembler.receive(p)
        self.assertEqual(assembler.total, 3)
        self.assertTrue(assembler.excluded_unverified)
        self.assertFalse(Responses().excluded_unverified)

    def test_overlap(self):
        self.assertEqual(join_segments({5:b'efgh',1:b'abcdef'}), b'abcdefgh')
        self.assertEqual(join_segments({2**32-1:b'ab',1:b'cd'}), b'abcd')
        self.assertIsNone(join_segments({1:b'ab',4:b'cd'}))
        self.assertIsNone(join_segments({1:b'ab',2:b'cd'}))

    def test_duplicate_conflict(self):
        assembler = Responses()
        assembler.flows.add(segment(packet(1,b'a'))[0])
        assembler.receive(packet(1,b'a'*20000))
        assembler.receive(packet(1,b'b'))
        self.assertFalse(list(assembler.blocks()))

    def test_fragment_limits(self):
        assembler = Responses()
        frame = packet(1, b"test")
        assembler.flows.add(segment(frame)[0])
        assembler.receive(frame)
        with patch("tools.gear_pktmon.MAX_PARTS", 1):
            assembler.receive(frame)
            with self.assertRaises(ValueError):
                assembler.receive(packet(5, b"x"))
        with patch("tools.gear_pktmon.MAX_GROUPS", 1):
            with self.assertRaises(ValueError):
                assembler.receive(packet(6, b"x", ack=2))

    def test_filters(self):
        line = '1 E7gear3333 TCP 3333'
        self.assertTrue(own_filters(result(line),{3333: "E7gear3333"}))
        self.assertFalse(own_filters(result(line+'\n2 Existing TCP 1000'),{3333: "E7gear3333"}))
        self.assertFalse(own_filters(result('3 Foreign UDP 999\n'+line),{3333: "E7gear3333"}))
        self.assertFalse(available(result('active'),result('Packet Filters: None')))
        self.assertTrue(available(result('Packet Monitor is not running.'),result('Packet Filters: None')))

    def test_busy(self):
        with patch('tools.gear_session.control',return_value=result('busy')) as control:
            with self.assertRaises(RuntimeError):
                guard(None, False)
            self.assertEqual(control.call_count,2)

    def test_boundary_segments_stitch_head_and_tail(self):
        responses = Responses()
        head = packet(100, b'H' * 1000)
        mid = packet(1100, b'M' * 15000)
        tail = packet(16100, b'T' * 1000)
        flow = segment(head)[0]
        start = 116444736000000000
        with patch('tools.gear_pktmon.player_flows', side_effect=[set(), {flow}, {flow}, set()]), \
             patch('tools.gear_pktmon.foreign_flows', return_value=set()), \
             patch('tools.gear_pktmon.time.time_ns', side_effect=[0, 10_000_000, 20_000_000, 30_000_000]):
            for _ in range(4):
                responses.refresh(42)
        responses.receive(head, start + 50_000)
        responses.receive(mid, start + 150_000)
        responses.receive(tail, start + 250_000)
        self.assertFalse(responses.excluded_unverified)
        self.assertEqual(list(responses.blocks()), [b'H' * 1000 + b'M' * 15000 + b'T' * 1000])

    def test_single_poll_spike_spanning_verified_snapshot(self):
        responses = Responses()
        p1 = packet(1, b'A' * 9000)
        p2 = packet(9001, b'B' * 9000)
        flow = segment(p1)[0]
        start = 116444736000000000
        with patch('tools.gear_pktmon.player_flows', side_effect=[set(), {flow}, set()]), \
             patch('tools.gear_pktmon.foreign_flows', return_value=set()), \
             patch('tools.gear_pktmon.time.time_ns', side_effect=[0, 10_000_000, 20_000_000]):
            for _ in range(3):
                responses.refresh(42)
        responses.receive(p1, start + 50_000)
        self.assertIsNone(responses.first_at)
        responses.receive(p2, start + 150_000)
        self.assertIsNotNone(responses.first_at)
        self.assertFalse(responses.excluded_unverified)
        self.assertEqual(list(responses.blocks()), [b'A' * 9000 + b'B' * 9000])

    def test_foreign_owner_blocks_boundary_stitch(self):
        responses = Responses()
        head = packet(100, b'H' * 1000)
        mid = packet(1100, b'M' * 17000)
        tail = packet(18100, b'T' * 1000)
        flow = segment(head)[0]
        start = 116444736000000000
        with patch('tools.gear_pktmon.player_flows', side_effect=[set(), {flow}, {flow}, set()]), \
             patch('tools.gear_pktmon.foreign_flows', side_effect=[{flow}, set(), set(), {flow}]), \
             patch('tools.gear_pktmon.time.time_ns', side_effect=[0, 10_000_000, 20_000_000, 30_000_000]):
            for _ in range(4):
                responses.refresh(42)
        responses.receive(head, start + 50_000)
        responses.receive(mid, start + 150_000)
        responses.receive(tail, start + 250_000)
        self.assertTrue(responses.excluded_unverified)
        self.assertEqual(list(responses.blocks()), [b'M' * 17000])

    def test_forward_stall_preserves_prior_windows_but_rejects_gap(self):
        responses = Responses()
        frame = packet(1, b'abc')
        flow = segment(frame)[0]
        start = 116444736000000000
        with patch('tools.gear_pktmon.player_flows', side_effect=[{flow}, {flow}, {flow}]), \
             patch('tools.gear_pktmon.foreign_flows', return_value=set()), \
             patch('tools.gear_pktmon.time.time_ns', side_effect=[0, 10_000_000, 400_000_000]):
            for _ in range(3):
                responses.refresh(42)
        responses.receive(frame, start + 50_000)
        self.assertEqual(responses.total, 3)
        responses.receive(packet(4, b'xyz'), start + 1_000_000)
        self.assertEqual(responses.total, 3)
        self.assertTrue(responses.excluded_unverified)

    def test_dynamic_flows_locks_stove_ignores_non_game_relocks_and_rejects_dual(self):
        def row(pid, src=3333, dst=50000, local_ip=b'\x0a\x00\x00\x01', remote_ip=b'\x01\x02\x03\x04'):
            raw = struct.pack('<I', 5) + local_ip + struct.pack('!H', dst) + b'\x00\x00'
            raw += remote_ip + struct.pack('!H', src) + b'\x00\x00' + struct.pack('<I', pid)
            return raw

        f_game1 = (b'\x01\x02\x03\x04\x0a\x00\x00\x01', 3333, 50000)
        f_game2 = (b'\x01\x02\x03\x04\x0a\x00\x00\x01', 3333, 50001)
        f_stove = (b'\x01\x02\x03\x04\x0a\x00\x00\x01', 3333, 50002)
        f_chrome = (b'\x01\x02\x03\x04\x0a\x00\x00\x01', 5222, 50003)
        exe_map = {
            100: 'epicseven.exe',
            200: 'epic7.exe',
            300: 'stove.exe',
            400: 'chrome.exe',
        }
        responses = Responses()
        with patch('tools.gear_pktmon.process_exe_name', side_effect=lambda p: exe_map.get(p)), \
             patch('tools.gear_pktmon._player_alive', return_value=False), \
             patch('tools.gear_pktmon.time.time_ns', side_effect=[0, 10_000_000, 20_000_000, 30_000_000]):
            # 1) Non-game processes only -> no lock, all marked foreign.
            with patch('tools.gear_pktmon.tcp_rows', return_value=[row(300, 3333, 50002), row(400, 5222, 50003)]):
                responses.refresh(None)
            self.assertIsNone(responses.locked_pid)
            self.assertEqual(responses.flows, set())
            self.assertEqual(responses.windows[-1][1], {f_stove, f_chrome})

            # 2) Single STOVE game PID locks onto 100 and ignores stove.exe / chrome.exe.
            with patch('tools.gear_pktmon.tcp_rows', return_value=[
                row(100, 3333, 50000), row(300, 3333, 50002), row(400, 5222, 50003)
            ]):
                responses.refresh(None)
            self.assertEqual(responses.locked_pid, 100)
            self.assertEqual(responses.flows, {f_game1})
            self.assertEqual(responses.windows[-1][1], {f_stove, f_chrome})

            # 3) Before first_at, if PID 100 exits and PID 200 (epic7.exe) starts, re-lock cleanly.
            with patch('tools.gear_pktmon.tcp_rows', return_value=[row(200, 3333, 50001)]):
                responses.refresh(None)
            self.assertEqual(responses.locked_pid, 200)
            self.assertEqual(responses.flows, {f_game2})

            # 4) Once first_at is set, even if PID 200 exits, NEVER re-lock onto PID 100.
            responses.first_at = 1.0
            with patch('tools.gear_pktmon.tcp_rows', return_value=[row(100, 3333, 50000)]):
                responses.refresh(None)
            self.assertEqual(responses.locked_pid, 200)
            self.assertEqual(responses.flows, set())
            self.assertEqual(responses.windows[-1][1], {f_game1})

        # 5) Two simultaneous game PIDs before lock -> reject all as foreign.
        dual = Responses()
        with patch('tools.gear_pktmon.process_exe_name', side_effect=lambda p: exe_map.get(p)), \
             patch('tools.gear_pktmon.tcp_rows', return_value=[row(100, 3333, 50000), row(200, 3333, 50001)]), \
             patch('tools.gear_pktmon.time.time_ns', return_value=0):
            dual.refresh(None)
        self.assertIsNone(dual.locked_pid)
        self.assertEqual(dual.flows, set())
        self.assertEqual(dual.windows[-1][1], {f_game1, f_game2})

        # 6) capture(None, ...) skips player_process and passes None to refresh/record.
        from tools.gear_pktmon import capture
        import io
        from contextlib import contextmanager
        from unittest.mock import Mock

        @contextmanager
        def fake_session(dry_run):
            yield 'test', Mock(is_alive=lambda: True)

        consumer = Mock()
        consumer.errors = 0
        consumer.finish.return_value = (set(), 0, 0, 0)
        stop = __import__('threading').Event()
        stop.set()
        with patch('tools.gear_pktmon.session', fake_session), \
             patch('tools.gear_pktmon.player_process') as pp, \
             patch('tools.gear_pktmon.dynamic_flows', return_value=(set(), set(), None)) as df, \
             patch('tools.gear_pktmon.Consumer', return_value=consumer):
            capture(None, io.StringIO(), stop=stop)
        pp.assert_not_called()
        df.assert_called_once()

    def test_time_wait_and_idle_pid_ignored_in_foreign_and_dynamic_flows(self):
        from tools.gear_pktmon import dynamic_flows, foreign_flows

        def row(state, pid, src=3333, dst=50000, local_ip=b'\x0a\x00\x00\x01', remote_ip=b'\x01\x02\x03\x04'):
            raw = struct.pack('<I', state) + local_ip + struct.pack('!H', dst) + b'\x00\x00'
            raw += remote_ip + struct.pack('!H', src) + b'\x00\x00' + struct.pack('<I', pid)
            return raw

        tw_row = row(11, 0, 3333, 50000)
        est_row = row(5, 100, 3333, 50001)
        f_game = (b'\x01\x02\x03\x04\x0a\x00\x00\x01', 3333, 50001)
        with patch('tools.gear_pktmon.tcp_rows', return_value=[tw_row]):
            self.assertEqual(foreign_flows(42), set())
        with patch('tools.gear_pktmon.tcp_rows', return_value=[tw_row, est_row]), \
             patch('tools.gear_pktmon.process_exe_name', return_value='epicseven.exe'):
            self.assertEqual(foreign_flows(100), set())
            current, foreign, locked = dynamic_flows(100, {100: 'epicseven.exe'})
        self.assertEqual(current, {f_game})
        self.assertEqual(foreign, set())
        self.assertEqual(locked, 100)
