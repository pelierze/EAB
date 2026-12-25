from contextlib import contextmanager, nullcontext
import io
import random
import json
from pathlib import Path
import struct
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch, call

from src import gear_export as ge


class ExportTests(unittest.TestCase):
    def test_validation_reason_and_legacy_fallback(self):
        for reason, expected in [("GEAR_ID_MISMATCH", "GEAR_ID_MISMATCH"),
                                 ("unknown", "login"), (None, "login")]:
            raw = json.dumps({"error": "login", "reason": reason}).encode()
            with self.assertRaisesRegex(ge.Incomplete, "^" + expected + "$"):
                ge.parse_export_response(422, {"content-type": "application/json"}, raw, None)

    def test_unconfigured_and_not_admin(self):
        for admin, key in ((False, "admin"), (True, "setup")):
            post = Mock()
            with patch.object(ge, "admin", return_value=admin), \
                    patch.object(ge, "ensure_registered", side_effect=ge.RegistrationError("setup")), \
                    patch.object(ge.gear_pktmon, "capture") as capture:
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

    def test_adb_local_player_ipv6_multi_owner_fallback_and_diag_log(self):
        # 1) IPv6-only listener resolves correctly
        with patch.object(ge.gear_pktmon, "tcp_rows", return_value=[]), \
             patch.object(ge.gear_pktmon, "tcp6_listener_owners", return_value={456}), \
             patch.object(ge.gear_pktmon, "process_exe_name", return_value="hd-player.exe"):
            self.assertEqual(ge.local_player("127.0.0.1:5555"), 456)
            self.assertEqual(ge.local_player("[::1]:5555"), 456)

        # 2) Multiple listeners on port -> selects unique running BlueStacks PID
        row_bs = struct.pack("<I", 2) + bytes(4) + struct.pack(">H", 5555) + bytes(10) + struct.pack("<I", 100)
        row_other = struct.pack("<I", 2) + bytes(4) + struct.pack(">H", 5555) + bytes(10) + struct.pack("<I", 999)
        with patch.object(ge.gear_pktmon, "tcp_rows", return_value=[row_bs, row_other]), \
             patch.object(ge.gear_pktmon, "tcp6_listener_owners", return_value=set()), \
             patch.object(ge.gear_pktmon, "process_exe_name", side_effect=lambda p: "hd-player.exe" if p == 100 else "adb.exe"):
            details = ge.local_player_details("127.0.0.1:5555", running_pids=[100])
            self.assertEqual(details["matched_pid"], 100)
            self.assertEqual(details["match_source"], "player_unique")

        # 3) Sole BlueStacks instance fallback + diagnostic log written when port owner is absent
        cancel = threading.Event()
        post = Mock()
        with tempfile.TemporaryDirectory() as d, \
             patch.multiple(ge, admin=lambda: True, credentials=Mock(), refresh_catalog=Mock(),
                            players=lambda: [777], gear_dir=lambda: Path(d) / "gears"), \
             patch.object(ge.gear_pktmon, "tcp_rows", return_value=[]), \
             patch.object(ge.gear_pktmon, "tcp6_listener_owners", return_value=set()), \
             patch.object(ge.gear_pktmon, "process_exe_name", return_value="hd-player.exe"), \
             patch.object(ge.gear_pktmon, "capture", side_effect=lambda *a, **kw: cancel.set()) as cap:
            ge.collect(Mock(device_id="127.0.0.1:5555"), ("127.0.0.1:5555", True, None),
                       threading.Event(), cancel, post)
            self.assertEqual(cap.call_args.args[0], 777)
            logs = list((Path(d) / "gears" / "diagnostics").glob("EAB-gear-error-*.json"))
            self.assertEqual(len(logs), 1)
            logged = json.loads(logs[0].read_text(encoding="utf-8"))
            self.assertEqual(logged["event"], "adb_sole_player_fallback")
            self.assertEqual(logged["details"]["fallback_pid"], 777)

        # 4) Multiple BlueStacks instances without matching listener -> error + diagnostic log
        post_err = Mock()
        with tempfile.TemporaryDirectory() as d, \
             patch.multiple(ge, admin=lambda: True, credentials=Mock(), refresh_catalog=Mock(),
                            players=lambda: [111, 222], gear_dir=lambda: Path(d) / "gears"), \
             patch.object(ge.gear_pktmon, "tcp_rows", return_value=[]), \
             patch.object(ge.gear_pktmon, "tcp6_listener_owners", return_value=set()), \
             patch.object(ge.gear_pktmon, "process_exe_name", return_value="hd-player.exe"), \
             patch.object(ge.gear_pktmon, "capture") as cap_err:
            ge.collect(Mock(device_id="127.0.0.1:5555"), ("127.0.0.1:5555", True, None),
                       threading.Event(), threading.Event(), post_err)
            cap_err.assert_not_called()
            self.assertEqual(post_err.call_args_list, [call("player", None), call("done", None)])
            logs = list((Path(d) / "gears" / "diagnostics").glob("EAB-gear-error-*.json"))
            self.assertEqual(len(logs), 1)
            logged = json.loads(logs[0].read_text(encoding="utf-8"))
            self.assertEqual(logged["event"], "player_not_matched")
            self.assertEqual(len(logged["details"]["running"]), 2)

        # 5) LDPlayer 9 (ld9boxheadless.exe) resolves cleanly in both player_entries and ADB collect
        tasklist_ld = '"LD9BoxHeadless.exe","21024","Console","1","900,000 K"\r\n'.encode("ascii")
        with patch.object(ge.subprocess, "run", return_value=Mock(stdout=tasklist_ld)):
            self.assertEqual(ge.player_entries(), [(21024, "ld9boxheadless.exe")])
            self.assertEqual(ge.players(), [21024])
        row_ld = struct.pack("<I", 2) + bytes(4) + struct.pack(">H", 5555) + bytes(10) + struct.pack("<I", 21024)
        cancel_ld = threading.Event()
        post_ld = Mock()
        with patch.multiple(ge, admin=lambda: True, credentials=Mock(), refresh_catalog=Mock(),
                            players=lambda: [21024]), \
             patch.object(ge.gear_pktmon, "tcp_rows", return_value=[row_ld]), \
             patch.object(ge.gear_pktmon, "tcp6_listener_owners", return_value=set()), \
             patch.object(ge.gear_pktmon, "process_exe_name", return_value="ld9boxheadless.exe"), \
             patch.object(ge.gear_pktmon, "capture", side_effect=lambda *a, **kw: cancel_ld.set()) as cap_ld:
            ge.collect(Mock(device_id="emulator-5554"), ("emulator-5554", True, None),
                       threading.Event(), cancel_ld, post_ld)
            self.assertEqual(cap_ld.call_args.args[0], 21024)
            self.assertEqual(post_ld.call_args_list, [call("done", None)])

    def test_cancel_skips_upload(self):
        cancel = threading.Event()
        post = Mock()
        with patch.multiple(ge, admin=lambda: True, credentials=Mock(), refresh_catalog=Mock(), players=lambda: [123]), \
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
        exit_guard = Mock()

        @contextmanager
        def session(dry_run):
            try:
                yield "test", monitor
            finally:
                exit_guard()

        with patch.multiple(pkt, session=session, player_process=lambda _: nullcontext(lambda: True),
                            player_flows=lambda pid: set(), Consumer=Mock(return_value=consumer)):
            with self.assertRaisesRegex(RuntimeError, "restart failed"):
                pkt.capture(123, io.StringIO(), ready=Mock(side_effect=RuntimeError("restart failed")))
            exit_guard.assert_called_once()
            consumer.finish.assert_called_once()
            monitor.is_alive.return_value = False
            with self.assertRaisesRegex(RuntimeError, "capture interrupted"):
                pkt.capture(123, io.StringIO())

    def test_unrelated_data_never_enters_network(self):
        with patch.object(ge, "post_gear") as send:
            for b in (b"Z"*72000, random.Random(7).randbytes(72000), bytes(range(256))*300):
                with self.assertRaisesRegex(ge.Incomplete, "login"):
                    ge.export_data(Mock(blocks=lambda: [b]), False, None, threading.Event())
            send.assert_not_called()

    def test_mixed_samples(self):
        data = bytearray(random.Random(8).randbytes(72000))
        for i in range(512, len(data), 16):
            data[i] = data[i-256]
        with patch.object(ge, "post_gear", return_value=(200, {"content-type": "application/json"}, b"{}")) as send, \
                patch.object(ge, "parse_export_response", return_value={"ok": True}):
            ge.export_data(Mock(blocks=lambda: [b"Z"*72000, data]), False, None, threading.Event())
            self.assertEqual(send.call_args.args[1][9:], data)

    def test_lost_player(self):
        pkt = ge.gear_pktmon
        with self.assertRaisesRegex(RuntimeError, "player not running"):
            pkt.record(1, Mock(), Mock(), Mock(), None, None, lambda: False)

    def test_fail_closed(self):
        responses = Mock()
        with patch.object(ge, "likely_game_response", return_value=True), \
                patch.object(ge, "post_gear") as send:
            for blocks, key in [([], "login"), ([bytes(66000)], "storage"), ([bytes(66000)]*7, "limit")]:
                responses.blocks.return_value = blocks
                with self.assertRaisesRegex(ge.Incomplete, key):
                    ge.export_data(responses, True, None, threading.Event())
            send.assert_not_called()
            for status, key in [(302, "server"), (403, "setup"), (429, "limit")]:
                send.return_value = (status, {}, b"")
                with self.assertRaisesRegex(ge.Incomplete, key):
                    ge.export_data(Mock(blocks=lambda: [bytes(66000)]), False, None, threading.Event())
            self.assertEqual(send.call_count, 3)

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
                pkt.record(1, responses, monitor, consumer, stop, recording, lambda: True)
            clock.return_value = 59
            responses.receive(frame)
            clock.return_value = 358
            responses.receive(packet(2, b"y"))
            with patch.object(pkt, "player_flows", return_value=set()), patch.object(pkt.time, "sleep", side_effect=lambda _: stop.set()):
                pkt.record(1, responses, monitor, consumer, stop, recording, lambda: True)
            recording.assert_called_once_with(59)
            self.assertFalse(responses.flows)
            self.assertFalse(responses.timed_out)
            stop.clear()
            clock.return_value = 359
            responses.receive(packet(3, b"z"))
            pkt.record(1, responses, monitor, consumer, stop, None, lambda: True)
            self.assertTrue(responses.timed_out)
            self.assertEqual(responses.total, 2)

    def test_timeout_warning_and_save(self):
        result = dict(storageIncluded=False, units=[[dict(code="c1144", id=12, g=5, z=3)]],
                      data=[dict(code="e1j6w", id=7, g=5, f="set_speed", p=12,
                                 op=[["att", 95], ["att_rate", .08], ["att_rate", .04]])])
        for expired in (True, False):
            post = Mock()
            with tempfile.TemporaryDirectory() as d, patch.multiple(
                    ge, admin=lambda: True, credentials=Mock(), refresh_catalog=Mock(), players=lambda: [123],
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
                self.assertFalse((Path(d)/"gears"/"diagnostics").exists())

    def test_skipped_diagnostics_summary(self):
        result = dict(
            storageIncluded=True,
            units=[
                [
                    dict(code="c1144", id=12, g=5, z=3),
                    dict(code="c9999_new", id=888777, g=5, z=0),
                    dict(code="c9999_new", id=888778, g=5, z=0),
                    dict(code="s0001", id=777666, g=5, z=0),
                    dict(code="m9999", id=777667, g=5, z=0),
                ]
            ],
            data=[
                dict(code="e1j6w", id=100001, g=5, f="set_speed", p=12,
                     op=[["att", 95], ["att_rate", .08]]),
                dict(code="efuture_99x", id=999111, g=5, f="set_speed", p=888777, storage=True,
                     op=[["att", 95], ["speed", 4]]),
                dict(code="e1j6w", id=999222, g=4, f="set_future", p=888778, storage=False,
                     op=[["att", 95], ["future_stat", 0.1]]),
                dict(code="eah33w", id=999333, g=5, f="set_immune", p=888777, storage=False,
                     op=[["att", 103], ["speed", 4]]),
            ],
        )
        post = Mock()
        with tempfile.TemporaryDirectory() as d, patch.multiple(
                ge, admin=lambda: True, credentials=Mock(), refresh_catalog=Mock(), players=lambda: [123],
                gear_dir=lambda: Path(d)/"gears", export_data=Mock(return_value=result)), patch.object(
                ge.gear_pktmon, "capture", return_value=Mock(timed_out=False, excluded_unverified=False)):
            ge.collect(None, (None, False, None), threading.Event(), threading.Event(), post)
            main_path, = (Path(d)/"gears").glob("*.json")
            main_doc = json.loads(main_path.read_bytes())
            self.assertEqual(set(main_doc), {"items", "heroes"})
            self.assertEqual(len(main_doc["items"]), 2)
            self.assertEqual(len(main_doc["heroes"]), 3)
            by_hero_id = {h["id"]: h for h in main_doc["heroes"]}
            self.assertEqual(by_hero_id[888777]["name"], "c9999_new")
            self.assertNotIn(777666, by_hero_id)
            self.assertNotIn(777667, by_hero_id)
            result_payload = next(c.args[1] for c in post.call_args_list if c.args[0] == "result")
            self.assertEqual(result_payload[3], 1)
            root = ge.tk.Tk()
            root.withdraw()
            self.addCleanup(root.destroy)
            panel = ge.GearList(root)
            panel.show(main_doc, True)
            owners = [panel.table.set(row, "owner") for row in panel.table.get_children()]
            self.assertIn("c9999_new (ID 888777)", owners)
            diag_path = Path(d)/"gears"/"diagnostics"/f"{main_path.stem}-skipped.json"
            self.assertTrue(diag_path.is_file())
            diag_text = diag_path.read_text(encoding="utf-8")
            for secret_id in ("999111", "999222", "999333", "888777", "888778", "777666", "777667", "100001"):
                self.assertNotIn(secret_id, diag_text)
            diag = json.loads(diag_text)
            self.assertEqual(diag["skipped_items_total"], 2)
            self.assertEqual(diag["skipped_heroes_total"], 1)
            self.assertEqual(diag["hero_codes"], {"m9999": 1})
            self.assertEqual(diag["by_reason"], {"unknown_code": 1, "unknown_set": 1, "unknown_stat": 1})
            by_code = {e["code"]: e for e in diag["items"]}
            self.assertEqual(by_code["efuture_99x"]["storage_count"], 1)
            self.assertEqual(by_code["efuture_99x"]["inventory_count"], 0)
            self.assertEqual(by_code["e1j6w"]["inventory_count"], 1)
            self.assertEqual(by_code["e1j6w"]["unknown_stats"], ["future_stat"])

        guardian_only = dict(
            storageIncluded=False,
            units=[[dict(code="c1144", id=12, g=5, z=3), dict(code="s0001", id=777666, g=5, z=0)]],
            data=[dict(code="e1j6w", id=100001, g=5, f="set_speed", p=12, op=[["att", 95]])],
        )
        post2 = Mock()
        with tempfile.TemporaryDirectory() as d, patch.multiple(
                ge, admin=lambda: True, credentials=Mock(), refresh_catalog=Mock(), players=lambda: [123],
                gear_dir=lambda: Path(d)/"gears", export_data=Mock(return_value=guardian_only)), patch.object(
                ge.gear_pktmon, "capture", return_value=Mock(timed_out=False, excluded_unverified=False)):
            ge.collect(None, (None, False, None), threading.Event(), threading.Event(), post2)
            self.assertFalse((Path(d)/"gears"/"diagnostics").exists())
            result_payload2 = next(c.args[1] for c in post2.call_args_list if c.args[0] == "result")
            self.assertEqual(result_payload2[3], 0)

    def test_new_sets_korean_labels(self):
        expected = {
            "set_revenant": "역습",
            "set_riposte": "응수",
            "set_chase": "추격",
            "set_opener": "개전",
            "set_weak": "쇠약",
            "set_might": "광폭",
        }
        doc = dict(
            units=[[dict(code="c1144", id=12, g=5, z=3)]],
            data=[dict(code="e1j6w", id=idx, g=5, f=set_code, op=[["att", 95]])
                  for idx, set_code in enumerate(expected, start=1)],
        )
        export = ge.optimizer_export(doc)
        root = ge.tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        panel = ge.GearList(root)
        with patch.object(ge.i18n, "get_language", return_value="ko"):
            panel.show(export, False)
        rendered = [panel.table.set(row, "set") for row in panel.table.get_children()]
        self.assertEqual(rendered, list(expected.values()))

    def test_resolve_gear_catalog_and_family_rules(self):
        from src.gear_format import resolve_gear
        expected = {
            "eah33b": ("boot", 88), "eah33n": ("neck", 88), "eah33r": ("ring", 88),
            "eah33w": ("weapon", 88), "eah34a": ("armor", 88), "eah34h": ("helm", 88),
            "ecb6w_chaos_u": ("weapon", 90), "ecd6a_chaos": ("armor", 85),
            "ecd6b_chaos_u": ("boot", 90), "ecd6n_chaos": ("neck", 85),
            "ecd6r_chaos": ("ring", 85), "ecep_a": ("armor", 88),
            "econf_1r_s": ("ring", 88), "econl_1n_s": ("neck", 88),
            "ecp6n_craft_chaos_u": ("neck", 90), "ecq6h_chaos": ("helm", 85),
            "ecq6w_chaos": ("weapon", 85), "ecs27h": ("helm", 88),
            "ecs28h": ("helm", 88), "ecw6a_chaos_u": ("armor", 90),
            "ecw6n_chaos_u": ("neck", 90), "ees2w": ("weapon", 88),
            "ees3a": ("armor", 88), "ela18b": ("boot", 88),
            "ela18h": ("helm", 88), "ela18w": ("weapon", 88),
            "emp16_w": ("weapon", 88), "ewc26r": ("ring", 88),
            # Future codes matched by verified family patterns
            "eah35w": ("weapon", 88), "ecw6h_craft_chaos_u": ("helm", 90),
            "ela19b": ("boot", 88), "ecs1n": ("neck", 78),
        }
        for code, meta in expected.items():
            self.assertEqual(resolve_gear(code), meta, code)
        self.assertIsNone(resolve_gear("ecs99w"))
        self.assertIsNone(resolve_gear("efuture_99x"))

    def test_warning_only_after_successful_mixed_export(self):
        root = ge.tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        tab = ge.GearTab(Mock(notebook=ge.ttk.Notebook(root), sessions=[]))
        result = dict(storageIncluded=False, units=[[dict(code="c1144", id=12, g=5, z=3)]],
                      data=[dict(code="e1j6w", id=7, g=5, f="set_speed", p=12,
                                 op=[["att", 95], ["att_rate", .08]])])
        for foreign_flow, rejected, timed_out in ((True, False, False), (False, True, False),
                                                  (True, False, True), (False, False, False)):
            response = ge.gear_pktmon.Responses()
            response.excluded_unverified = foreign_flow
            response.timed_out = timed_out
            good = b"g" * 72000
            blocks = [good, b"x" * 20000]  # storage not requested
            if rejected:
                blocks.extend([b"x" * 72000] * 2)
            response.blocks = lambda: iter(blocks)
            with tempfile.TemporaryDirectory() as d, patch.multiple(
                    ge, admin=lambda: True, credentials=Mock(), refresh_catalog=Mock(), players=lambda: [123],
                    gear_dir=lambda: Path(d), likely_game_response=lambda block: block == good,
                    post_gear=Mock(return_value=(200, {"content-type": "application/json"}, b"{}")),
                    parse_export_response=Mock(return_value=result)), patch.object(
                    ge.gear_pktmon, "capture", return_value=response), patch.object(
                    ge.messagebox, "showwarning") as warning:
                ge.collect(None, (None, False, False), tab.stop, tab.cancelled,
                           lambda key, value: tab.messages.put((key, value)))
                warning.assert_not_called()
                saved, = Path(d).glob("*.json")
                self.assertEqual(set(json.loads(saved.read_bytes())), {"items", "heroes"})
                tab.poll()
                self.assertIn(saved.name, tab.status.get())
                if timed_out:
                    self.assertEqual(warning.call_count, 1)
                    self.assertIn("5", warning.call_args.args[1])
                else:
                    warning.assert_not_called()

    def test_tab_timeout_popup_and_reset(self):
        root = ge.tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        app = Mock(notebook=ge.ttk.Notebook(root), sessions=[])
        tab = ge.GearTab(app)
        self.assertFalse(any(isinstance(w, ge.ttk.Checkbutton) for w in tab.panel.winfo_children()))
        self.assertIsNone(tab.thread)
        self.assertTrue(tab.primary.instate(["!disabled"]))
        for key in ("timeout", "processing", "done"):
            tab.messages.put((key, None))
        with patch.object(ge.messagebox, "showwarning") as warning:
            tab.poll()
            warning.assert_called_once()
        self.assertTrue(tab.primary.instate(["!disabled"]))
        self.assertIsNone(app.gear_active)

    def test_unconfirmed_cleanup_prevents_upload(self):
        post = Mock()
        with patch.multiple(ge, admin=lambda: True, credentials=Mock(), refresh_catalog=Mock(), players=lambda: [123]), \
                patch.object(ge.gear_pktmon, "capture", side_effect=RuntimeError("check session state")), \
                patch.object(ge, "export_data") as upload:
            ge.collect(None, (None, False, False), threading.Event(), threading.Event(), post)
            upload.assert_not_called()
            self.assertEqual(post.call_args_list, [call("cleanup", None), call("done", None)])

    def test_cleanup_warning_survives_cancel(self):
        root = ge.tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        tab = ge.GearTab(Mock(notebook=ge.ttk.Notebook(root), sessions=[]))
        tab.cancelled.set()
        tab.messages.put(("cleanup", None))
        tab.messages.put(("done", None))
        with patch.object(ge.messagebox, "showerror") as error:
            tab.poll()
            error.assert_called_once()
            self.assertEqual(tab.status.get(), ge.tr(*ge.ERRORS["cleanup"]))

    def test_no_packet_error_skips_server(self):
        post = Mock()
        with patch.multiple(ge, admin=lambda: True, credentials=Mock(), refresh_catalog=Mock(), players=lambda: [123]), \
                patch.object(ge.gear_pktmon, "capture", side_effect=TimeoutError("no game packets")), \
                patch.object(ge, "export_data") as upload:
            ge.collect(None, (None, False, False), threading.Event(), threading.Event(), post)
            upload.assert_not_called()
            self.assertEqual(post.call_args_list, [call("no_packets", None), call("done", None)])

    def test_storage_and_duplicate_hero_ownership(self):
        from src import gear_catalog_sync as cat_sync
        cat_sync.set_overlay({})
        self.addCleanup(cat_sync.set_overlay, None)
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
        self.assertEqual(table.set(rows[3], "owner"), ge.tr("장비 보관함", "Equipment storage"))
        self.assertIn("(1)", panel.summary.cget("text"))
        export["items"].pop()
        del export["items"][0]["storage"]  # Older exports omitted the inventory flag.
        panel.show(export, False)
        self.assertEqual([table.set(row, "storage") for row in table.get_children()], ["☐"] * 3)
        self.assertIn(ge.tr("미수집", "Not collected"), panel.summary.cget("text"))
        panel.show(export, True)
        self.assertIn("(0)", panel.summary.cget("text"))

    def test_ingame_equipment_score(self):
        from src.gear_format import ingame_equipment_score
        # Real Lv.90 +15 helm: 26 + 8*1 + 22*2 + 11*1.6 + 8*(8/7) = 104.74 -> 105
        helm = {
            "level": 90, "enhance": 15,
            "substats": [
                {"type": "AttackPercent", "value": 8.0},
                {"type": "Speed", "value": 22.0},
                {"type": "CriticalHitChancePercent", "value": 11.0},
                {"type": "CriticalHitDamagePercent", "value": 8.0},
            ],
        }
        self.assertEqual(ingame_equipment_score(helm), 105)
        # Lv.85 +15 with flat stats: 25 + 40*0.1 + 100*0.02 + 20*0.15 = 34
        flat85 = {
            "level": 85, "enhance": 15,
            "substats": [
                {"type": "Attack", "value": 40},
                {"type": "Health", "value": 100},
                {"type": "Defense", "value": 20},
            ],
        }
        self.assertEqual(ingame_equipment_score(flat85), 34)
        # Lv.88 +0: 26 * 0.2 = 5.2 -> 5 (+ substats)
        unenhanced = {"level": 88, "enhance": 0, "substats": [{"type": "Speed", "value": 4}]}
        self.assertEqual(ingame_equipment_score(unenhanced), 13)
        # Lv.75 +15: 23 + 10 = 33
        lv75 = {"level": 75, "enhance": 15, "substats": [{"type": "EffectivenessPercent", "value": 10}]}
        self.assertEqual(ingame_equipment_score(lv75), 33)

    def test_gear_list_substats_score_lock_and_sort(self):
        from src import gear_catalog_sync as cat_sync
        cat_sync.set_overlay({})
        self.addCleanup(cat_sync.set_overlay, None)
        root = ge.tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        panel = ge.GearList(root)
        export = {
            "heroes": [{"id": 12, "code": "c1144", "name": "Abigail", "g": 5, "z": 3}],
            "items": [
                {
                    "id": 1, "code": "e1j6w", "gear": "Weapon", "rank": "Heroic",
                    "set": "HitSet", "level": 85, "enhance": 12, "l": False,
                    "storage": False, "ingameEquippedId": "undefined",
                    "main": {"type": "Attack", "value": 500},
                    "substats": [
                        {"type": "AttackPercent", "value": 8},
                        {"type": "Speed", "value": 10},
                        {"type": "EffectivenessPercent", "value": 7, "modified": True},
                    ],
                },
                {
                    "id": 2, "code": "ecd6h_u", "gear": "Helmet", "rank": "Epic",
                    "set": "SpeedSet", "level": 90, "enhance": 15, "l": True,
                    "storage": False, "ingameEquippedId": "12",
                    "main": {"type": "Health", "value": 2835},
                    "substats": [
                        {"type": "AttackPercent", "value": 8},
                        {"type": "Attack", "value": 39},
                        {"type": "Speed", "value": 22},
                        {"type": "CriticalHitChancePercent", "value": 11},
                        {"type": "CriticalHitDamagePercent", "value": 8},
                        {"type": "HealthPercent", "value": 6},
                        {"type": "Health", "value": 170},
                        {"type": "DefensePercent", "value": 5},
                        {"type": "Defense", "value": 31},
                        {"type": "EffectivenessPercent", "value": 4},
                        {"type": "EffectResistancePercent", "value": 3},
                    ],
                },
            ],
        }
        with patch.object(ge.i18n, "get_language", return_value="ko"):
            panel.show(export, True)
        table = panel.table
        rows = table.get_children()
        self.assertEqual(table.set(rows[0], "rank"), "영웅")
        self.assertEqual(table.set(rows[0], "main_stat"), "공격력")
        self.assertEqual(table.set(rows[0], "main_val"), "500")
        self.assertEqual(table.set(rows[0], "eff"), "7*")
        self.assertEqual(table.set(rows[0], "locked"), "")
        self.assertEqual(table.set(rows[1], "rank"), "전설")
        self.assertEqual(table.set(rows[1], "locked"), "🔒")
        for col, expected in [
            ("att_p", "8"), ("att", "39"), ("spd", "22"), ("cri", "11"), ("cdmg", "8"),
            ("hp_p", "6"), ("hp", "170"), ("def_p", "5"), ("def", "31"), ("eff", "4"), ("res", "3"),
        ]:
            self.assertEqual(table.set(rows[1], col), expected, col)
        # Click score header: descending first, then ascending.
        panel._sort_by("score")
        self.assertEqual([table.set(r, "id") for r in table.get_children()], ["2", "1"])
        self.assertIn("▼", table.heading("score", "text"))
        panel._sort_by("score")
        self.assertEqual([table.set(r, "id") for r in table.get_children()], ["1", "2"])
        self.assertIn("▲", table.heading("score", "text"))
        # Click spd header: descending first.
        panel._sort_by("spd")
        self.assertEqual([table.set(r, "id") for r in table.get_children()], ["2", "1"])

    def test_manual_mode_supports_stove_and_prelaunch_and_rejects_multi(self):
        # 1) player_entries matches HD-Player.exe, EpicSeven.exe, epic7.exe and ignores stove.exe
        tasklist_out = (
            '"STOVE.exe","1000","Console","1","50,000 K"\r\n'
            '"HD-Player.exe","2000","Console","1","500,000 K"\r\n'
            '"EpicSeven.exe","3000","Console","1","900,000 K"\r\n'
            '"epic7.exe","4000","Console","1","900,000 K"\r\n'
        ).encode("ascii")
        with patch.object(ge.subprocess, "run", return_value=Mock(stdout=tasklist_out)):
            self.assertEqual(
                ge.player_entries(),
                [(2000, "hd-player.exe"), (3000, "epicseven.exe"), (4000, "epic7.exe")],
            )
            self.assertEqual(ge.players(), [2000, 3000, 4000])

        # 2) players() == [] -> capture(None, ...)
        cancel = threading.Event()
        post = Mock()
        with patch.multiple(ge, admin=lambda: True, credentials=Mock(), refresh_catalog=Mock(), players=lambda: []), \
                patch.object(ge.gear_pktmon, "capture", side_effect=lambda *a, **kw: cancel.set()) as cap:
            ge.collect(None, (None, False, None), threading.Event(), cancel, post)
        self.assertIsNone(cap.call_args.args[0])

        # 3) Single epicseven.exe PID -> capture(None, ...) for relaunch safety
        cancel2 = threading.Event()
        post2 = Mock()
        with patch.multiple(ge, admin=lambda: True, credentials=Mock(), refresh_catalog=Mock(), players=lambda: [3000]), \
                patch.object(ge.gear_pktmon, "process_exe_name", return_value="epicseven.exe"), \
                patch.object(ge.gear_pktmon, "capture", side_effect=lambda *a, **kw: cancel2.set()) as cap2:
            ge.collect(None, (None, False, None), threading.Event(), cancel2, post2)
        self.assertIsNone(cap2.call_args.args[0])

        # 4) Single hd-player.exe PID -> capture(2000, ...)
        cancel3 = threading.Event()
        post3 = Mock()
        with patch.multiple(ge, admin=lambda: True, credentials=Mock(), refresh_catalog=Mock(), players=lambda: [2000]), \
                patch.object(ge.gear_pktmon, "process_exe_name", return_value="hd-player.exe"), \
                patch.object(ge.gear_pktmon, "capture", side_effect=lambda *a, **kw: cancel3.set()) as cap3:
            ge.collect(None, (None, False, None), threading.Event(), cancel3, post3)
        self.assertEqual(cap3.call_args.args[0], 2000)

        # 5) 2+ game PIDs -> post("player", None) and no capture
        post4 = Mock()
        with patch.multiple(ge, admin=lambda: True, credentials=Mock(), refresh_catalog=Mock(), players=lambda: [2000, 3000]), \
                patch.object(ge.gear_pktmon, "capture") as cap4:
            ge.collect(None, (None, False, None), threading.Event(), threading.Event(), post4)
        cap4.assert_not_called()
        self.assertEqual(post4.call_args_list, [call("player", None), call("done", None)])

    def test_wait_seconds_is_120(self):
        self.assertEqual(ge.gear_pktmon.WAIT_SECONDS, 120)
        self.assertIn("2분", ge.ERRORS["no_packets"][0])
        self.assertIn("120", ge.ERRORS["no_packets"][1])

    def test_load_export_valid_and_invalid(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            # Valid with storage
            p_full = base / "full.json"
            doc_full = {
                "heroes": [{"id": 1, "code": "c1144", "name": "Abigail"}],
                "items": [
                    {"id": 10, "gear": "Weapon", "set": "SpeedSet", "rank": "Epic", "level": 90,
                     "enhance": 15, "main": {"type": "Attack", "value": 525}, "storage": True},
                ],
            }
            p_full.write_text(json.dumps(doc_full), encoding="utf-8")
            loaded, included = ge.load_export(p_full)
            self.assertTrue(included)
            self.assertEqual(len(loaded["items"]), 1)

            # Valid without storage
            p_inv = base / "inv.json"
            doc_inv = {
                "heroes": [{"id": 1, "code": "c1144", "name": "Abigail"}],
                "items": [
                    {"id": 10, "gear": "Weapon", "set": "SpeedSet", "rank": "Epic", "level": 90,
                     "enhance": 15, "main": {"type": "Attack", "value": 525}, "storage": False},
                ],
            }
            p_inv.write_text(json.dumps(doc_inv), encoding="utf-8")
            _, included_inv = ge.load_export(p_inv)
            self.assertFalse(included_inv)

            # Valid Fribbels-style JSON (UTF-8 BOM, no code, locked: True)
            p_frib = base / "fribbels.json"
            doc_frib = {
                "heroes": [{"id": 7, "name": "Ras"}],
                "items": [
                    {"id": 20, "gear": "Ring", "set": "HitSet", "locked": True,
                     "main": {"type": "HealthPercent", "value": 60}},
                ],
            }
            p_frib.write_bytes(b"\xef\xbb\xbf" + json.dumps(doc_frib).encode("utf-8"))
            loaded_frib, included_frib = ge.load_export(p_frib)
            self.assertFalse(included_frib)
            self.assertEqual(loaded_frib["heroes"][0]["name"], "Ras")

            # Invalid cases
            for name, content in (
                ("bad_json.json", "{not json"),
                ("missing_keys.json", json.dumps({"items": []})),
                ("bad_main.json", json.dumps({
                    "heroes": [{"id": 1, "name": "Ras"}],
                    "items": [{"gear": "Weapon", "set": "SpeedSet", "main": {"type": "Attack", "value": True}}],
                })),
            ):
                bad = base / name
                bad.write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError, msg=name):
                    ge.load_export(bad)
            with self.assertRaises(OSError):
                ge.load_export(base / "does_not_exist.json")

    def test_gear_tab_load_json_and_row_dividers(self):
        root = ge.tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        tab = ge.GearTab(Mock(notebook=ge.ttk.Notebook(root), sessions=[]))
        self.assertIsInstance(tab.gear_list.table, ge.VirtualGearTable)
        self.assertNotIn("Gear.cellborder", ge.ttk.Style(root).element_names())

        doc = {
            "heroes": [{"id": 7, "name": "Ras"}],
            "items": [
                {"id": 1, "gear": "Weapon", "set": "SpeedSet", "rank": "Heroic", "level": 85,
                 "enhance": 12, "locked": False, "ingameEquippedId": "undefined",
                 "main": {"type": "Attack", "value": 500},
                 "substats": [{"type": "Speed", "value": 4}]},
                {"id": 2, "gear": "Helmet", "set": "HitSet", "rank": "Epic", "level": 90,
                 "enhance": 15, "locked": True, "ingameEquippedId": "7",
                 "main": {"type": "Health", "value": 2835},
                 "substats": [{"type": "Speed", "value": 20}]},
                {"id": 3, "gear": "Ring", "set": "DefenseSet", "rank": "Rare", "level": 75,
                 "enhance": 9, "l": True, "ingameEquippedId": "undefined",
                 "main": {"type": "DefensePercent", "value": 40},
                 "substats": [{"type": "Speed", "value": 8}]},
            ],
        }
        with tempfile.TemporaryDirectory() as d:
            good = Path(d) / "saved.json"
            good.write_text(json.dumps(doc), encoding="utf-8")
            bad = Path(d) / "broken.json"
            bad.write_text("[]", encoding="utf-8")

            # Cancel does nothing
            with patch.object(ge.filedialog, "askopenfilename", return_value=""), \
                 patch.object(ge.messagebox, "showerror") as err:
                tab.load_json()
                err.assert_not_called()
            self.assertEqual(tab.gear_list.table.get_children(""), ())

            # Bad file shows error dialog
            with patch.object(ge.filedialog, "askopenfilename", return_value=str(bad)), \
                 patch.object(ge.messagebox, "showerror") as err:
                tab.load_json()
                err.assert_called_once()

            # Valid file loads rows, updates status, and applies alternating row tags
            with patch.object(ge.filedialog, "askopenfilename", return_value=str(good)):
                tab.load_json()
            rows = tab.gear_list.table.get_children("")
            self.assertEqual(len(rows), 3)
            self.assertIn("saved.json", tab.status.get())
            self.assertIn("3", tab.status.get())
            self.assertEqual(
                [tab.gear_list.table.item(r, "tags") for r in rows],
                [("even",), ("odd",), ("even",)],
            )
            self.assertEqual(tab.gear_list.table.set(rows[1], "locked"), "🔒")
            self.assertEqual(tab.gear_list.table.set(rows[2], "locked"), "🔒")

            # Re-applies alternating stripes after sorting (scores: id2=66, id3=29, id1=25)
            tab.gear_list._sort_by("score")
            sorted_rows = tab.gear_list.table.get_children("")
            self.assertEqual([tab.gear_list.table.set(r, "id") for r in sorted_rows], ["2", "3", "1"])
            self.assertEqual(
                [tab.gear_list.table.item(r, "tags") for r in sorted_rows],
                [("even",), ("odd",), ("even",)],
            )

            # Scroll & selection work cleanly
            tab.gear_list.table.yview("moveto", 0.5)
            tab.gear_list.table.xview("moveto", 0.5)
            tab.gear_list.table.selection_set(sorted_rows[1])
            self.assertEqual(tab.gear_list.table.selection(), (sorted_rows[1],))

            # Clear empties rows
            tab.gear_list.clear()
            self.assertEqual(tab.gear_list.table.get_children(""), ())

            # Virtual pool stays capped even with 200 items
            many = {
                "heroes": [{"id": 7, "name": "Ras"}],
                "items": [
                    {"id": i, "gear": "Weapon", "set": "SpeedSet", "rank": "Epic", "level": 90,
                     "enhance": 15, "ingameEquippedId": "7",
                     "main": {"type": "Attack", "value": 525},
                     "substats": [{"type": "Speed", "value": 4}]}
                    for i in range(200)
                ],
            }
            tab.gear_list.show(many, False)
            self.assertEqual(len(tab.gear_list.table.get_children("")), 200)
            self.assertLess(len(tab.gear_list.table._rects), 60)

            # Ring-buffer wheel scrolling updates _top_row cleanly
            tab.gear_list._sort_by("id")
            tab.gear_list.table.yview("scroll", 3, "units")
            tab.gear_list.table._render()
            self.assertEqual(tab.gear_list.table._top_row, 3)
            tab.gear_list.table.yview("scroll", -3, "units")
            tab.gear_list.table._render()
            self.assertEqual(tab.gear_list.table._top_row, 0)

            # Language switch preserves sort column, direction, and scroll position
            tab.gear_list.table.yview("moveto", 0.25)
            tab.gear_list.table._render()
            saved_top = tab.gear_list.table._top_row
            saved_sort = (tab.gear_list._sort_col, tab.gear_list._sort_desc)
            with patch.object(ge.i18n, "get_language", return_value="en"):
                tab.translate()
            self.assertEqual((tab.gear_list._sort_col, tab.gear_list._sort_desc), saved_sort)
            self.assertEqual(tab.gear_list.table._top_row, saved_top)

            # register_btn is disabled during active start() and re-enabled on idle()
            with patch.object(ge, "busy", return_value=False), \
                 patch.object(ge.threading, "Thread") as th:
                tab.start()
                th.return_value.start.assert_called_once()
            self.assertTrue(tab.register_btn.instate(["disabled"]))
            tab.idle()
            self.assertTrue(tab.register_btn.instate(["!disabled"]))

            # Unfinished optimizer button must not be exposed on GearTab
            self.assertFalse(hasattr(tab, "open_optimizer"))

    def test_generalized_gear_resolution_and_op_fallback(self):
        from src.gear_catalog import GEAR
        from src.gear_format import _infer_slot_from_code, optimizer_export, resolve_gear, summarize_skipped

        # 1) Slot inference matches 100% of static GEAR catalog codes.
        for code, (slot, _level) in GEAR.items():
            self.assertEqual(_infer_slot_from_code(code), slot, code)

        # 2) All 29 previously skipped codes from data/test resolve with 0 skipped items.
        sample_29 = [
            ("ecg5w", "set_max_hp", "att", 88, ("weapon", 70)),
            ("ecs28n", "set_max_hp", "max_hp_rate", 0.13, ("neck", 88)),
            ("ecs28w", "set_speed", "att", 103, ("weapon", 88)),
            ("eeu1a", "set_max_hp", "def", 57, ("armor", 80)),
            ("eeu1b", "set_max_hp", "max_hp_rate", 0.12, ("boot", 80)),
            ("eeu1w", "set_max_hp", "att", 95, ("weapon", 80)),
            ("eeu2b", "set_cri_dmg", "att_rate", 0.12, ("boot", 80)),
            ("eeu2h", "set_cri_dmg", "max_hp", 513, ("helm", 80)),
            ("eeu2r", "set_cri_dmg", "att_rate", 0.12, ("ring", 80)),
            ("eeu2w", "set_cri_dmg", "att", 95, ("weapon", 80)),
            ("espb6b", "set_cri_dmg", "att_rate", 0.12, ("boot", 85)),
            ("espb_cd6r2_u", "set_cri_dmg", "max_hp_rate", 0.13, ("ring", 90)),
            ("espb_ct6a2", "set_counter", "def", 60, ("armor", 85)),
            ("espd_pe6b", "set_penetrate", "speed", 8, ("boot", 85)),
            ("espd_to6r", "set_torrent", "att_rate", 0.12, ("ring", 85)),
            ("espq6n", "set_immune", "def_rate", 0.12, ("neck", 85)),
            ("etu10a", "set_cri_dmg", "def", 52, ("armor", 70)),
            ("etu10b", "set_cri_dmg", "att_rate", 0.1, ("boot", 70)),
            ("etu9n", "set_cri_dmg", "cri_dmg", 0.11, ("neck", 70)),
            ("eus5a", "set_vampire", "def", 52, ("armor", 71)),
            ("eus6b", "set_vampire", "att_rate", 0.12, ("boot", 85)),
            ("eus6n", "set_vampire", "att_rate", 0.12, ("neck", 85)),
            ("eus6r", "set_vampire", "att_rate", 0.12, ("ring", 85)),
            ("evu6a", "set_cri_dmg", "def", 57, ("armor", 80)),
            ("evu6b", "set_max_hp", "speed", 8, ("boot", 80)),
            ("evu6h", "set_cri_dmg", "max_hp", 513, ("helm", 80)),
            ("evu6n", "set_max_hp", "max_hp_rate", 0.12, ("neck", 80)),
            ("evu6r", "set_cri_dmg", "att_rate", 0.12, ("ring", 80)),
            ("evu6w", "set_cri_dmg", "att", 95, ("weapon", 80)),
        ]
        doc = {
            "units": [[{"code": "c1144", "id": 12, "g": 5, "z": 3}]],
            "data": [
                {"code": code, "id": idx, "g": 5, "f": f_set, "op": [[stat, base]]}
                for idx, (code, f_set, stat, base, _exp) in enumerate(sample_29, start=1)
            ],
        }
        exported = optimizer_export(doc)
        self.assertEqual(len(exported["items"]), 29)
        for item, (code, _f_set, _stat, _base, (exp_slot, exp_level)) in zip(exported["items"], sample_29):
            self.assertEqual((item["type"], item["level"]), (exp_slot, exp_level), code)
        self.assertEqual(summarize_skipped(doc)["skipped_items_total"], 0)

        # 3) Unseen future codes resolve via op-aware fallback, while without ops ecs99w stays None.
        self.assertIsNone(resolve_gear("ecs99w"))
        self.assertEqual(resolve_gear("ecs99w", [["att", 103]]), ("weapon", 88))
        self.assertEqual(resolve_gear("enew6r_u", [["att_rate", 0.13]]), ("ring", 90))
        self.assertEqual(resolve_gear("eevent7h", [["max_hp", 513]]), ("helm", 80))
        self.assertEqual(resolve_gear("eboss5a", [["def", 52]]), ("armor", 70))

        # 4) Invalid slot/main-stat pair and invalid suffix are still rejected as unknown_code.
        self.assertIsNone(resolve_gear("enew6w", [["speed", 8]]))
        self.assertIsNone(resolve_gear("efuture_99x", [["att", 95]]))
        bad_doc = {
            "units": [[{"code": "c1144", "id": 12, "g": 5, "z": 3}]],
            "data": [
                {"code": "enew6w", "id": 1, "g": 5, "f": "set_speed", "op": [["speed", 8]]},
                {"code": "efuture_99x", "id": 2, "g": 5, "f": "set_speed", "op": [["att", 95]]},
            ],
        }
        skipped = summarize_skipped(bad_doc)
        self.assertEqual(skipped["skipped_items_total"], 2)
        self.assertEqual(skipped["by_reason"], {"unknown_code": 2})
