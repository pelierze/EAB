import io
import json
from pathlib import Path
import struct
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch, call

from src import gear_export as ge


class ExportTests(unittest.TestCase):
    def test_unconfigured_and_not_admin(self):
        for admin, key in ((False, "admin"), (True, "setup")):
            post = Mock()
            with patch.object(ge, "admin", return_value=admin), patch.dict(ge.os.environ, {}, clear=True), patch.object(ge.gear_pktmon, "capture") as capture:
                ge.collect(None, (None, False, False), threading.Event(), threading.Event(), post)
            capture.assert_not_called()
            self.assertEqual(post.call_args_list, [call(key, None), call("done", None)])

    def test_local_session(self):
        row = struct.pack("<I", 2) + bytes(4) + struct.pack(">H", 5555) + bytes(10) + struct.pack("<I", 123)
        with patch.object(ge.gear_pktmon, "tcp_rows", return_value=[row]):
            for serial in ("emulator-5554", "127.0.0.1:5555"):
                self.assertEqual(ge.local_player(serial), 123)
            self.assertIsNone(ge.local_player("example.invalid:5555"))
            adb = Mock(device_id="emulator-5554")
            with self.assertRaises(RuntimeError):
                ge.restart(adb, adb.device_id, 124)
            adb._run_adb.assert_not_called()

    def test_cancel_skips_upload(self):
        cancel = threading.Event()
        post = Mock()
        with patch.multiple(ge, admin=lambda: True, credentials=Mock(), players=lambda: [123]), \
                patch.object(ge.gear_pktmon, "capture", side_effect=lambda *a, **kw: cancel.set()), \
                patch.object(ge, "export_data") as upload:
            ge.collect(None, (None, False, True), threading.Event(), cancel, post)
            upload.assert_not_called()
            post.assert_called_once_with("done", None)

    def test_capture_cleanup(self):
        pkt = ge.gear_pktmon
        monitor = Mock()
        monitor.poll.return_value = None
        consumer = Mock()
        consumer.finish.return_value = (set(), 0, 0, 0)
        control = Mock(return_value=Mock(returncode=0, stdout=b""))
        trace = Mock()
        with patch.multiple(pkt, control=control, available=Mock(return_value=True), check_player=Mock(),
                            own_filters=Mock(return_value=True), realtime_only=Mock(return_value=True),
                            trace=trace, player_flows=lambda pid: set(), Consumer=Mock(return_value=consumer)), \
                patch.object(pkt.sp, "Popen", return_value=monitor), patch.object(pkt.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "restart failed"):
                pkt.capture(123, io.StringIO(), ready=Mock(side_effect=RuntimeError("restart failed")))
            self.assertEqual(trace.call_args_list, [call("start"), call("stop")])
            control.assert_any_call("filter", "remove")
            consumer.finish.assert_called_once()

    def test_fail_closed(self):
        responses = Mock()
        with patch.object(ge, "tunnel"), patch.object(ge.http.client, "HTTPSConnection") as https:
            conn = https.return_value
            for blocks, key in [([], "login"), ([bytes(66000)], "storage"), ([bytes(66000)]*7, "limit")]:
                responses.blocks.return_value = blocks
                with self.assertRaisesRegex(ge.Incomplete, key):
                    ge.export_data(responses, True, None, threading.Event())
            conn.request.assert_not_called()
            for status, key in [(302, "server"), (403, "setup"), (429, "limit")]:
                conn.getresponse.return_value.status = status
                with self.assertRaisesRegex(ge.Incomplete, key):
                    ge.export_data(Mock(blocks=lambda: [bytes(66000)]), False, None, threading.Event())
            self.assertEqual(conn.request.call_count, 3)

    def test_exclusive_save(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "out.json"
            ge.save_export(path, {"data": []})
            with self.assertRaises(FileExistsError):
                ge.save_export(path, {})
            self.assertEqual(json.loads(path.read_bytes()), {"data": []})

    def test_deadlines_and_stop(self):
        from tests.test_gear_pktmon import packet
        pkt = ge.gear_pktmon
        monitor, consumer = Mock(), Mock(errors=0)
        monitor.poll.return_value = None
        stop = threading.Event()
        recording = Mock()
        responses = pkt.Responses()
        responses.wait_until = 60
        frame = packet(1, b"x")
        responses.flows.add(pkt.segment(frame)[0])
        with patch.object(pkt.time, "monotonic", return_value=60) as clock:
            responses.receive(frame)
            self.assertIsNone(responses.first_at)
            with self.assertRaisesRegex(TimeoutError, "no game packets"):
                pkt.record(1, responses, monitor, consumer, stop, recording)
            clock.return_value = 59
            responses.receive(frame)
            clock.return_value = 358
            responses.receive(packet(2, b"y"))
            with patch.object(pkt, "player_flows", return_value=set()), patch.object(pkt.time, "sleep", side_effect=lambda _: stop.set()):
                pkt.record(1, responses, monitor, consumer, stop, recording)
            recording.assert_called_once_with(59)
            self.assertFalse(responses.timed_out)
            stop.clear()
            clock.return_value = 359
            responses.receive(packet(3, b"z"))
            pkt.record(1, responses, monitor, consumer, stop, None)
            self.assertTrue(responses.timed_out)
            self.assertEqual(responses.total, 2)

    def test_timeout_warning_and_save(self):
        result = dict(units=[[dict(code="c1144", id=12, g=5, z=3)]],
                      data=[dict(code="e1j6w", id=7, g=5, f="set_speed", p=12,
                                 op=[["att", 95], ["att_rate", .08], ["att_rate", .04]])])
        for expired in (True, False):
            post = Mock()
            with tempfile.TemporaryDirectory() as d, patch.multiple(
                    ge, admin=lambda: True, credentials=Mock(), players=lambda: [123],
                    gear_dir=lambda: Path(d)/"gears", export_data=Mock(return_value=result)), patch.object(
                    ge.gear_pktmon, "capture", return_value=Mock(timed_out=expired)):
                ge.collect(None, (None, False, False), threading.Event(), threading.Event(), post)
                self.assertEqual([c.args[0] for c in post.call_args_list],
                                 (["timeout"] if expired else []) + ["processing", "result", "done"])
                doc = json.loads(next((Path(d)/"gears").glob("*.json")).read_bytes())
                self.assertEqual(set(doc), {"items", "heroes"})
                self.assertEqual(doc["heroes"][0]["name"], "Abigail")
                item = doc["items"][0]
                self.assertIs(item["storage"], False)
                self.assertEqual(item["main"]["value"], 475)
                self.assertEqual(item["ingameEquippedId"], "12")
                self.assertEqual(item["substats"][0]["value"], 12)

    def test_tab_timeout_popup_and_reset(self):
        root = ge.tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        app = Mock(notebook=ge.ttk.Notebook(root), sessions=[])
        tab = ge.GearTab(app)
        self.assertTrue(tab.primary.instate(["disabled"]))
        tab.consent.set(True)
        tab.update_start()
        self.assertTrue(tab.primary.instate(["!disabled"]))
        for key in ("timeout", "processing", "done"):
            tab.messages.put((key, None))
        with patch.object(ge.messagebox, "showwarning") as warning:
            tab.poll()
            warning.assert_called_once()
        self.assertFalse(tab.consent.get())
        self.assertIsNone(app.gear_active)

    def test_no_packet_error_skips_server(self):
        post = Mock()
        with patch.multiple(ge, admin=lambda: True, credentials=Mock(), players=lambda: [123]), \
                patch.object(ge.gear_pktmon, "capture", side_effect=TimeoutError("no game packets")), \
                patch.object(ge, "export_data") as upload:
            ge.collect(None, (None, False, False), threading.Event(), threading.Event(), post)
            upload.assert_not_called()
            self.assertEqual(post.call_args_list, [call("no_packets", None), call("done", None)])

    def test_storage_and_duplicate_hero_ownership(self):
        root = ge.tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        panel = ge.GearList(root)
        gear = dict(code="e1j6w", g=5, f="set_speed", op=[["att", 95]])
        doc = dict(units=[[dict(code="c1144", id=i, g=5, z=3) for i in (12, 13)]],
                   data=[dict(gear, id=1, p=13), dict(gear, id=2, p=12),
                         dict(gear, id=3), dict(gear, id=4, storage=True)])
        export = json.loads(json.dumps(ge.optimizer_export(doc)))
        self.assertEqual([h["id"] for h in export["heroes"]], [12, 13])
        self.assertEqual([i["ingameEquippedId"] for i in export["items"][:2]], ["13", "12"])
        for item in export["items"]:
            self.assertIs(item["storage"], item["id"] == 4)
        panel.show(export, True)
        table = panel.table
        rows = table.get_children()
        self.assertEqual(table.heading("storage", "text"), ge.tr("창고", "Storage"))
        self.assertEqual([table.set(row, "storage") for row in rows], ["☐", "☐", "☐", "☑"])
        self.assertEqual(table.set(rows[0], "owner"), "Abigail (ID 13)")
        self.assertEqual(table.set(rows[1], "owner"), "Abigail (ID 12)")
        self.assertEqual(table.set(rows[2], "owner"), ge.tr("미착용", "Unequipped"))
        self.assertEqual(table.set(rows[3], "id"), "4")
        self.assertEqual(table.set(rows[3], "owner"), ge.tr("꺼낸 후 착용", "Withdraw first"))
        self.assertIn("(1)", panel.summary.cget("text"))
        export["items"].pop()
        del export["items"][0]["storage"]  # Older exports omitted the inventory flag.
        panel.show(export, False)
        self.assertEqual([table.set(row, "storage") for row in table.get_children()], ["☐"] * 3)
        self.assertIn(ge.tr("미수집", "Not collected"), panel.summary.cget("text"))
        panel.show(export, True)
        self.assertIn("(0)", panel.summary.cget("text"))
