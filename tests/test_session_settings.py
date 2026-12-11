import json
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

from src.gui import SecretShopGUI, SessionView, TextHandler
from src.session_settings import load_session_settings_store, update_session_settings


class SessionSettingsPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings_path = Path(self.temp.name) / "user" / "session-settings.json"
        self.presets_path = Path(self.temp.name) / "user" / "exploration-presets.json"
        self.runtime_dir = Path(self.temp.name) / "runtime"

        for target, value in (
            ("src.gui.SessionView._session_settings_path", self.settings_path),
            ("src.gui.SessionView._chaos_preset_path", self.presets_path),
            ("src.gui.get_runtime_root", self.runtime_dir),
        ):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def _destroy_root(root: tk.Tk) -> None:
        try:
            root.destroy()
        except tk.TclError:
            pass

    def _new_app(self):
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(lambda r=root: self._destroy_root(r))
        with (
            patch.object(SecretShopGUI, "_setup_logging"),
            patch.object(SecretShopGUI, "_start_settings_update"),
            patch.object(SecretShopGUI, "_start_release_check"),
        ):
            app = SecretShopGUI(root)
        return root, app

    @staticmethod
    def _set_entry(entry, value: str):
        state = str(entry.cget("state"))
        if state == "disabled":
            entry.configure(state=tk.NORMAL)
        entry.delete(0, tk.END)
        entry.insert(0, value)
        if state == "disabled":
            entry.configure(state=tk.DISABLED)

    def test_all_tabs_connection_and_active_tabs_round_trip_per_session(self):
        root1, app1 = self._new_app()
        s1, s2 = app1.sessions[0], app1.sessions[1]

        # Session 1 edits across connection + all 4 tabs
        s1.backend_type_var.set("stove")
        s1._apply_backend_ui_visibility()
        self._set_entry(s1.ip_entry, "192.168.0.55")
        self._set_entry(s1.port_entry, "5565")
        s1.debug_mode_var.set(True)
        s1.mumu_mode_var.set(True)

        self._set_entry(s1.refresh_count_entry, "250")
        self._set_entry(s1.sky_stone_budget_entry, "750")
        self._set_entry(s1.buy_count_entry, "5")
        s1.friendship_point_var.set(True)
        self._set_entry(s1.mystic_medal_threshold, "91")
        self._set_entry(s1.covenant_bookmark_threshold, "93")
        self._set_entry(s1.friendship_point_threshold, "88")
        self._set_entry(s1.purchase_button_threshold, "89")
        self._set_entry(s1.buy_button_threshold, "90")
        self._set_entry(s1.refresh_button_threshold, "94")

        self._set_entry(s1.penguin_cycle_entry, "25")

        self._set_entry(s1.chaos_target_clears_entry, "4")
        s1.chaos_save_unknown.set(True)
        s1.chaos_buy_future_investment.set(False)

        self._set_entry(s1.event_bag_interval_entry, "8")
        s1.event_auto_fever_var.set(False)
        s1.event_auto_upgrade_var.set(True)
        self._set_entry(s1.event_upgrade_retry_entry, "6")
        s1.event_auto_challenge_var.set(False)
        self._set_entry(s1.event_challenge_retry_entry, "2")
        s1.mode_notebook.select(s1.event_tab)
        s1._save_session_settings()

        # Session 2 edits independently and is made the active top-level session
        self._set_entry(s2.ip_entry, "127.0.0.1")
        self._set_entry(s2.port_entry, "5575")
        self._set_entry(s2.penguin_cycle_entry, "42")
        s2.mode_notebook.select(s2.penguin_tab)
        s2._save_session_settings()
        app1.notebook.select(s2.frame)
        app1._save_active_session_tab()
        root1.update()
        root1.destroy()

        # Re-open app and assert everything was restored without calling STOVE scan/connect
        with (
            patch.object(SessionView, "_scan_stove_windows") as scan_mock,
            patch.object(SessionView, "_connect_stove") as conn_mock,
        ):
            root2, app2 = self._new_app()
            root2.update()

        scan_mock.assert_not_called()
        conn_mock.assert_not_called()

        r1, r2 = app2.sessions[0], app2.sessions[1]
        self.assertEqual(str(app2.notebook.select()), str(r2.frame))

        self.assertEqual(r1.backend_type_var.get(), "stove")
        self.assertEqual(r1.ip_entry.get(), "192.168.0.55")
        self.assertEqual(r1.port_entry.get(), "5565")
        self.assertTrue(r1.debug_mode_var.get())
        self.assertTrue(r1.mumu_mode_var.get())
        self.assertEqual(r1.refresh_count_var.get(), "250")
        self.assertEqual(r1.sky_stone_budget_var.get(), "750")
        self.assertEqual(r1.buy_count_entry.get(), "5")
        self.assertTrue(r1.friendship_point_var.get())
        self.assertEqual(r1.mystic_medal_threshold.get(), "91")
        self.assertEqual(r1.covenant_bookmark_threshold.get(), "93")
        self.assertEqual(r1.friendship_point_threshold.get(), "88")
        self.assertEqual(r1.purchase_button_threshold.get(), "89")
        self.assertEqual(r1.buy_button_threshold.get(), "90")
        self.assertEqual(r1.refresh_button_threshold.get(), "94")
        self.assertEqual(r1.penguin_cycle_entry.get(), "25")
        self.assertEqual(r1.chaos_target_clears_entry.get(), "4")
        self.assertTrue(r1.chaos_save_unknown.get())
        self.assertFalse(r1.chaos_buy_future_investment.get())
        self.assertEqual(r1.event_bag_interval_entry.get(), "8")
        self.assertFalse(r1.event_auto_fever_var.get())
        self.assertTrue(r1.event_auto_upgrade_var.get())
        self.assertEqual(r1.event_upgrade_retry_entry.get(), "6")
        self.assertFalse(r1.event_auto_challenge_var.get())
        self.assertEqual(r1.event_challenge_retry_entry.get(), "2")
        self.assertEqual(str(r1.event_challenge_retry_entry.cget("state")), "disabled")
        self.assertEqual(r1._get_active_mode_tab_id(), "event")

        self.assertEqual(r2.backend_type_var.get(), "adb")
        self.assertEqual(r2.port_entry.get(), "5575")
        self.assertEqual(r2.penguin_cycle_entry.get(), "42")
        self.assertEqual(r2._get_active_mode_tab_id(), "penguin")

    def test_disabled_inputs_preserve_saved_values_and_states_on_restore(self):
        root1, app1 = self._new_app()
        s1 = app1.sessions[0]
        self._set_entry(s1.refresh_count_entry, "180")
        self._set_entry(s1.sky_stone_budget_entry, "540")
        s1.natural_refresh_var.set(True)
        self._set_entry(s1.event_upgrade_retry_entry, "7")
        s1.event_auto_upgrade_var.set(False)
        s1._save_session_settings()
        root1.destroy()

        root2, app2 = self._new_app()
        root2.update()
        r1 = app2.sessions[0]
        self.assertTrue(r1.natural_refresh_var.get())
        self.assertEqual(r1.refresh_count_var.get(), "180")
        self.assertEqual(r1.sky_stone_budget_var.get(), "540")
        self.assertEqual(str(r1.refresh_count_entry.cget("state")), "disabled")
        self.assertEqual(str(r1.sky_stone_budget_entry.cget("state")), "disabled")
        self.assertFalse(r1.event_auto_upgrade_var.get())
        self.assertEqual(r1.event_upgrade_retry_entry.get(), "7")
        self.assertEqual(str(r1.event_upgrade_retry_entry.cget("state")), "disabled")

    def test_remote_settings_update_does_not_overwrite_saved_shop_settings(self):
        root, app = self._new_app()
        s1, s2 = app.sessions[0], app.sessions[1]
        self._set_entry(s1.refresh_count_entry, "333")
        self._set_entry(s1.buy_count_entry, "4")
        self._set_entry(s1.mystic_medal_threshold, "91")
        s1._save_session_settings()

        remote_cfg = {
            "defaults": {"refresh_count": 120, "purchase_verification_count": 2},
            "thresholds": {"mystic_medal": 97},
        }
        s1.apply_settings_update(remote_cfg)
        self.assertEqual(s1.refresh_count_entry.get(), "333")
        self.assertEqual(s1.buy_count_entry.get(), "4")
        self.assertEqual(s1.mystic_medal_threshold.get(), "91")

        # Session 2 has no saved shop settings yet, so remote defaults apply cleanly.
        s2.apply_settings_update(remote_cfg)
        self.assertEqual(s2.refresh_count_entry.get(), "120")
        self.assertEqual(s2.buy_count_entry.get(), "2")
        self.assertEqual(s2.mystic_medal_threshold.get(), "97")

    def test_atomic_save_failure_and_corrupt_json_fallback(self):
        update_session_settings(self.settings_path, "session_1", {"penguin": {"cycle_count": "15"}})
        before = self.settings_path.read_bytes()
        with patch("src.session_settings.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                update_session_settings(self.settings_path, "session_1", {"penguin": {"cycle_count": "99"}})
        self.assertEqual(self.settings_path.read_bytes(), before)
        self.assertEqual(list(self.settings_path.parent.glob("*.tmp")), [])

        self.settings_path.write_text("{corrupt", encoding="utf-8")
        self.assertEqual(load_session_settings_store(self.settings_path), {"sessions": {}})
        root, app = self._new_app()
        self.assertEqual(app.sessions[0].penguin_cycle_entry.get(), "10")

    def test_cleanup_on_close_flushes_debounced_entry_changes(self):
        root, app = self._new_app()
        s1 = app.sessions[0]
        self._set_entry(s1.event_bag_interval_entry, "12")
        s1._schedule_session_settings_save()
        self.assertIsNotNone(s1._session_settings_save_after_id)

        s1.cleanup_on_close()
        self.assertIsNone(s1._session_settings_save_after_id)
        saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["sessions"]["session_1"]["event"]["bag_interval"], "12")

    def test_lazy_startup_defers_inactive_session_and_inactive_tabs(self):
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        self.settings_path.write_text(
            json.dumps({
                "active_session": "session_1",
                "sessions": {
                    "session_1": {
                        "active_tab": "event",
                        "connection": {"backend_type": "adb", "ip": "127.0.0.1", "port": "5555"},
                    }
                },
            }),
            encoding="utf-8",
        )
        root, app = self._new_app()
        root.update()

        def count_widgets(widget):
            total = 1
            for child in widget.winfo_children():
                total += count_widgets(child)
            return total

        self.assertTrue(app.sessions[0]._ui_initialized)
        self.assertEqual(app.sessions[0]._built_tabs, {"event"})
        self.assertFalse(app.sessions[1]._ui_initialized)
        self.assertEqual(app.sessions[1]._built_tabs, set())
        self.assertLess(count_widgets(root), 160)

        # Selecting session 2 builds session 2 on demand (default shop tab only)
        app.notebook.select(app.sessions[1].frame)
        root.update()
        self.assertTrue(app.sessions[1]._ui_initialized)
        self.assertEqual(app.sessions[1]._built_tabs, {"shop"})

    def test_partial_save_preserves_unbuilt_tabs_and_skips_unchanged_writes(self):
        update_session_settings(
            self.settings_path,
            "session_1",
            {
                "active_tab": "event",
                "shop": {"refresh_count": "240", "sky_stone_budget": "720", "buy_count": "4"},
                "penguin": {"cycle_count": "33"},
                "chaos": {"target_clears": "5"},
                "event": {"bag_interval": "7", "auto_fever": False},
            },
        )
        root, app = self._new_app()
        root.update()
        s1 = app.sessions[0]
        self.assertEqual(s1._built_tabs, {"event"})

        with patch("src.gui.update_session_settings") as save_mock:
            s1._save_session_settings()
            save_mock.assert_not_called()

        self._set_entry(s1.event_bag_interval_entry, "9")
        s1._save_session_settings()
        saved = json.loads(self.settings_path.read_text(encoding="utf-8"))["sessions"]["session_1"]
        self.assertEqual(saved["event"]["bag_interval"], "9")
        self.assertEqual(saved["shop"]["refresh_count"], "240")
        self.assertEqual(saved["penguin"]["cycle_count"], "33")
        self.assertEqual(saved["chaos"]["target_clears"], "5")

    def test_text_handler_uses_adaptive_idle_and_active_poll_intervals(self):
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(lambda r=root: self._destroy_root(r))
        text = tk.Text(root)
        delays = []
        orig_after = text.after

        def spy_after(ms, func=None, *args):
            delays.append(ms)
            return orig_after(ms, func, *args) if func is not None else orig_after(ms)

        with patch.object(text, "after", side_effect=spy_after):
            handler = TextHandler(text, "세션 1")
            self.assertEqual(delays[-1], TextHandler.IDLE_POLL_MS)

            handler._drain()
            self.assertEqual(delays[-1], TextHandler.IDLE_POLL_MS)

            handler._messages.put_nowait("log line")
            handler._drain()
            self.assertEqual(delays[-1], TextHandler.ACTIVE_POLL_MS)
            handler.close()


if __name__ == "__main__":
    unittest.main()
