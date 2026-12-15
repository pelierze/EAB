import struct
import unittest
from subprocess import CompletedProcess
from unittest.mock import patch
from tools.gear_pktmon import Responses, available, capture, join_segments, own_filters, realtime_only, segment


def packet(seq, data, port=3333, ack=1):
    ip = struct.pack('!BBHHHBBHII', 69, 0, 40+len(data), 1, 0, 64, 6, 0, 1, 2)
    tcp = struct.pack('!HHIIBBHHH', port, 50000, seq, ack, 80, 16, 1, 0, 0)
    return bytes(12)+bytes([8,0])+ip+tcp+data


def result(text):
    return CompletedProcess([], 0, text.encode())


class Probe(unittest.TestCase):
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
        assembler.receive(p)
        self.assertFalse(assembler.parts)
        assembler.flows.add(segment(p)[0])
        assembler.receive(p)
        assembler.receive(p)
        self.assertEqual(assembler.total, 3)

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

    def test_filters(self):
        line = '1 E7gear3333 TCP 3333'
        self.assertTrue(own_filters(result(line),[3333]))
        self.assertFalse(own_filters(result(line+'\n2 Existing TCP 1000'),[3333]))
        self.assertFalse(own_filters(result('3 Foreign UDP 999\n'+line),[3333]))
        self.assertFalse(available(result('active'),result('Packet Filters: None')))
        self.assertTrue(available(result('Packet Monitor is not running.'),result('Packet Filters: None')))

    def test_busy(self):
        with patch('tools.gear_pktmon.control',return_value=result('busy')) as control:
            with self.assertRaises(RuntimeError):
                capture(42,None)
            self.assertEqual(control.call_count,2)
