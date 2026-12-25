"""Use real process boundaries but never invoke Windows capture tools."""
import multiprocessing as mp
import os
import subprocess
import unittest
from unittest.mock import Mock, call, patch

from tools import gear_session as gs


def result(text):
    return subprocess.CompletedProcess([], 0, text.encode())


def simulate(pipe):
    # Model a Windows Pktmon instance; all mutating entry points are mocks.
    filters = {}
    active = False
    actions = []

    def cmd(*args):
        nonlocal active
        if args == ("status",):
            return result("Logging mode: Real-time Log file: Maximum file size:" if active
                          else "Packet Monitor is not running.")
        if args == ("filter", "list"):
            return result("\n".join(f"{i} {n} TCP {p}" for i, (p,n) in
                                    enumerate(filters.items(), 1)) or "Packet Filters: None")
        if args[:2] == ("filter", "add"):
            filters[args[-1]] = args[2]
        elif args == ("stop",):
            actions.append("stop")
            active = False
        elif args == ("filter", "remove"):
            actions.append("remove")
            filters.clear()
        else:
            raise AssertionError(args)
        return result("")

    def spawn(*args, **kwargs):
        nonlocal active
        active = True
        m = Mock()
        m.poll.return_value = None
        return m

    with patch.object(gs, "control", side_effect=cmd), patch.object(gs, "trace") as trace, \
            patch.object(gs.sp, "Popen", side_effect=spawn), patch.object(gs.time, "sleep"):
        gs.guard(pipe, False)
        start, stop = trace.call_args_list
        assert start.args[0] == "start" and stop.args == ("stop", start.args[1])
        assert actions == ["stop", "remove"]


def simulated_worker(pipe, dry_run):
    with pipe:
        simulate(pipe)
        if not dry_run:
            pipe.send("clean")


def owner(pipe):
    # This isolated test process exits without sending an orderly shutdown.
    assert pipe.recv().startswith("EABGear-")
    os._exit(0)


def lock_probe(pipe):
    try:
        with gs.exclusive():
            pipe.send(False)
    except RuntimeError as exc:
        pipe.send(str(exc) == gs.BUSY)


class SessionTests(unittest.TestCase):
    def test_guard_handshake(self):
        with patch.object(gs, "worker", simulated_worker):
            with gs.session(False) as (name, proc):
                self.assertTrue(proc.is_alive())
                self.assertTrue(name.startswith("EABGear-"))
            # Exit code 0 without a cleanup acknowledgement still blocks export.
            with self.assertRaisesRegex(RuntimeError, gs.CLEANUP):
                with gs.session(True):
                    pass

    def test_parent_death(self):
        ctx = mp.get_context("spawn")
        a, b = ctx.Pipe()
        guard = ctx.Process(target=simulate, args=(b,))
        parent = ctx.Process(target=owner, args=(a,))
        guard.start()
        parent.start()
        a.close()
        b.close()
        for proc in (parent, guard):
            proc.join(12)
            if proc.is_alive():
                proc.terminate()
                proc.join(3)
            self.assertEqual(proc.exitcode, 0)

    @unittest.skipUnless(os.name == "nt", "Windows mutex")
    def test_cross_process_lock(self):
        ctx = mp.get_context("spawn")
        a, b = ctx.Pipe()
        with a, b, gs.exclusive():
            other = ctx.Process(target=lock_probe, args=(b,))
            other.start()
            other.join(10)
            self.assertEqual(other.exitcode, 0)
            self.assertTrue(a.poll() and a.recv())
        with gs.exclusive():
            pass

    def setUp(self):
        self.names = {3333:"ours"}
        self.ours = result("1 ours TCP 3333")
        self.idle = result("Packet Monitor is not running.")
        self.active = result("Logging mode: Real-time Log file: Maximum file size:")
        self.monitor = Mock()
        self.monitor.poll.return_value = None

    def test_foreign_and_replaced(self):
        for state, filters, poll in [
                (self.active, result("1 ours TCP 3333\n2 other TCP 443"), [None]),
                (self.active, result("1 foreign TCP 3333"), [None]),
                (self.idle, self.ours, [None]),
                (self.active, self.ours, [0]),
                (self.active, self.ours, [None, 0])]:
            self.monitor.poll.side_effect = poll
            with patch.object(gs, "control", side_effect=[state, filters]) as cmd, \
                    patch.object(gs, "trace") as trace:
                with self.assertRaisesRegex(RuntimeError, gs.CLEANUP):
                    gs.cleanup(self.monitor, self.names, "EABGear-unique")
                trace.assert_called_once_with("stop", "EABGear-unique")
                self.assertNotIn(call("stop"), cmd.call_args_list)
                self.assertNotIn(call("filter", "remove"), cmd.call_args_list)

    def test_foreign_filter_after_stop(self):
        with patch.object(gs, "control", side_effect=[
                self.active, self.ours, result(""), self.idle,
                result("1 ours TCP 3333\n2 added TCP 5222")]) as cmd:
            with self.assertRaisesRegex(RuntimeError, gs.CLEANUP):
                gs.cleanup(self.monitor, self.names, None)
            cmd.assert_any_call("stop")
            self.assertNotIn(call("filter", "remove"), cmd.call_args_list)

    def test_partial_setup_cleanup(self):
        with patch.object(gs, "control", side_effect=[
                self.idle, self.ours, result(""), self.idle, result("Packet Filters: None")]) as cmd:
            gs.cleanup(None, self.names, None)
            self.assertNotIn(call("stop"), cmd.call_args_list)
            cmd.assert_any_call("filter", "remove")

    def test_failed_stop_never_clears_filters(self):
        with patch.object(gs, "control", side_effect=[
                self.active, self.ours, subprocess.CompletedProcess([], 1)]) as cmd:
            with self.assertRaisesRegex(RuntimeError, gs.CLEANUP):
                gs.cleanup(self.monitor, self.names, None)
            self.assertNotIn(call("filter", "remove"), cmd.call_args_list)

    def test_id_is_unique(self):
        pipes = [Mock(), Mock()]
        for pipe in pipes:
            pipe.poll.side_effect = [False, False, False, True]
            simulate(pipe)
        self.assertNotEqual(*[p.send.call_args for p in pipes])

    def test_existing_filters_preserved(self):
        with patch.object(gs, "control", side_effect=[self.idle, self.ours]) as cmd:
            with self.assertRaisesRegex(RuntimeError, gs.BUSY):
                gs.guard(Mock(), False)
            self.assertEqual(cmd.call_args_list, [call("status"), call("filter", "list")])

    def test_non_ko_en_locales_supported(self):
        # Japanese, Simplified Chinese, Traditional Chinese, German, French
        idle_samples = [
            "パケット モニターは実行されていません。",
            "数据包监视器未运行。",
            "封包監視器未執行。",
            "Paketmonitor wird nicht ausgeführt.",
            "Le Moniteur de paquets n’est pas en cours d’exécution.",
        ]
        empty_filter_samples = [
            "パケット フィルター: なし",
            "数据包筛选器: 无",
            "封包篩選器: 無",
            "Paketfilter: Keine",
            "Filtres de paquets : Aucun",
        ]
        realtime_samples = [
            "ログ モード: リアルタイム ログ ファイル: 最大ファイル サイズ: 512 MB",
            "日志记录模式: 实时 日志文件: 最大文件大小: 512 MB",
            "記録模式: 即時 記錄檔: 最大檔案大小: 512 MB",
            "Protokollierungsmodus: Echtzeit Protokolldatei: Maximale Dateigröße: 512 MB",
        ]
        with patch.object(gs, "etw_session_state", return_value=("absent", 0)):
            for idle_text, flt_text in zip(idle_samples, empty_filter_samples):
                self.assertTrue(gs.available(result(idle_text), result(flt_text)), idle_text)
        with patch.object(gs, "etw_session_state", return_value=("active", 0x100)):
            self.assertFalse(gs.idle(result(idle_samples[0])))
        for rt_text in realtime_samples:
            self.assertTrue(gs.realtime_only(rt_text), rt_text)
        self.assertFalse(gs.realtime_only("Logging mode: Memory Log file: PktMon.etl"))
        self.assertFalse(gs.no_filters(result("1 foreign TCP 443")))
