import tkinter as tk
import unittest
import tempfile
from pathlib import Path
from src.log_split_view import LogSplitView
from types import SimpleNamespace
from unittest.mock import patch

from src.gui import SecretShopGUI, SessionView


class SmallWindowTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        runtime_patch = patch('src.gui.get_runtime_root', return_value=Path(self.temp.name))
        runtime_patch.start()
        self.addCleanup(runtime_patch.stop)
        settings_patch = patch.object(
            SessionView,
            '_session_settings_path',
            return_value=Path(self.temp.name) / 'session-settings.json',
        )
        settings_patch.start()
        self.addCleanup(settings_patch.stop)
        preset_patch = patch.object(
            SessionView,
            '_chaos_preset_path',
            return_value=Path(self.temp.name) / 'exploration-presets.json',
        )
        preset_patch.start()
        self.addCleanup(preset_patch.stop)
        self.root = tk.Tk()
        self.callback_errors = []
        self.root.report_callback_exception = lambda *error: self.callback_errors.append(error)
        self.addCleanup(self._close)
        with patch.object(SecretShopGUI, '_setup_logging'), patch.object(SecretShopGUI, '_start_settings_update'), patch.object(SecretShopGUI, '_start_release_check'):
            self.app = SecretShopGUI(self.root)
        self.root.geometry('800x600')
        self.root.update()
        self.session = self.app.sessions[0]

    def _close(self):
        self.root.destroy()
        self.assertFalse(self.callback_errors, self.callback_errors)

    def test_every_mode_and_log_can_be_reached_in_small_window(self):
        session = self.session
        self.assertEqual(
            [session.mode_notebook.tab(tab, 'text') for tab in session.mode_notebook.tabs()],
            ['비밀상점', '펭귄', '자동 탐사', '이벤트'],
        )
        for tab in (session.shop_tab, session.penguin_tab, session.chaos_tab, session.event_tab):
            with self.subTest(tab=tab):
                session.mode_notebook.select(tab)
                self.root.update()
                area = session.frame.options
                if tab == session.event_tab:
                    self.assertTrue(session.event_bag_interval_entry.winfo_viewable())
                    self.assertTrue(session.event_auto_fever_checkbox.winfo_viewable())
                    self.assertTrue(session.event_start_btn.winfo_viewable())
                else:
                    self.assertGreater(area.content.winfo_height(), area.canvas.winfo_height())
                area.canvas.yview_moveto(1)
                self.root.update()
                self.assertAlmostEqual(area.canvas.yview()[1], 1, places=2)
                bottom = session.log_text.winfo_rooty() + session.log_text.winfo_height()
                self.assertLessEqual(bottom, session.frame.winfo_rooty() + session.frame.winfo_height())
                self.assertGreaterEqual(session.log_frame.winfo_rooty(), area.winfo_rooty() + area.winfo_height())
                area.canvas.xview_moveto(1)
                self.assertAlmostEqual(area.canvas.xview()[1], 1, places=2)

    def test_wheel_routes_only_active_session_without_changing_combo(self):
        area = self.session.frame.options
        combo = self.session.chaos_hero_combos['knight']
        value = combo.get()
        other = self.app.sessions[1].frame.options.canvas.yview()
        area.canvas.yview_moveto(0)
        self.assertEqual(area._wheel(SimpleNamespace(widget=combo, delta=-120, state=0, num=None)), 'break')
        self.assertGreater(area.canvas.yview()[0], 0)
        self.assertEqual(combo.get(), value)
        self.assertEqual(self.app.sessions[1].frame.options.canvas.yview(), other)

    def test_connection_header_stays_fixed_while_functions_scroll(self):
        session = self.session
        area = session.frame.options
        self.assertIs(session.connection_frame.master, session.frame.header)
        self.assertNotIn(area._tag, session.scan_btn.bindtags())
        self.assertNotIn(area._tag, session.stove_resize_btn.bindtags())
        header_position = session.connection_frame.winfo_rooty()
        log_position = session.log_frame.winfo_rooty()
        area.canvas.yview_moveto(0)
        self.root.update()
        function_position = session.mode_notebook.winfo_rooty()
        session.start_btn.event_generate('<MouseWheel>', delta=-120)
        self.root.update()
        self.assertGreater(area.canvas.yview()[0], 0)
        self.assertLess(session.mode_notebook.winfo_rooty(), function_position)
        self.assertEqual(session.connection_frame.winfo_rooty(), header_position)
        self.assertEqual(session.log_frame.winfo_rooty(), log_position)
        self.assertLessEqual(session.connection_frame.winfo_rooty() + session.connection_frame.winfo_height(), area.winfo_rooty())

    def test_log_expansion_keeps_connection_header_visible(self):
        session = self.session
        height = session.connection_frame.winfo_height()
        session._toggle_log()
        self.root.update()
        self.assertTrue(session.connection_frame.winfo_ismapped())
        self.assertFalse(session.frame.options.winfo_ismapped())
        self.assertEqual(session.connection_frame.winfo_height(), height)
        self.assertGreaterEqual(session.log_frame.winfo_rooty(), session.connection_frame.winfo_rooty() + height)

    def test_log_wheel_and_keyboard_focus(self):
        area = self.session.frame.options
        text = self.session.log_text
        text.configure(state='normal')
        text.insert('end', '\n'.join(str(i) for i in range(150)))
        text.yview_moveto(.3)
        self.root.update()
        before = area.canvas.yview()
        self.assertNotIn(area._tag, text.bindtags())
        text.event_generate('<MouseWheel>', delta=-120)
        self.root.update()
        self.assertEqual(area.canvas.yview(), before)
        area.canvas.yview_moveto(0)
        self.session.mode_notebook.select(self.session.chaos_tab)
        self.root.update()
        area._focus(SimpleNamespace(widget=self.session.chaos_target_clears_entry))
        self.root.update()
        self.assertGreater(area.canvas.yview()[0], 0)
        self.assertGreaterEqual(self.session.chaos_target_clears_entry.winfo_rooty(), area.canvas.winfo_rooty())

    def test_selected_tab_height_releases_space_for_logs(self):
        session = self.session
        heights = []
        log_height = session.log_frame.winfo_height()
        for tab in (session.chaos_tab, session.penguin_tab):
            session.mode_notebook.select(tab)
            self.root.update()
            self.assertEqual(int(session.mode_notebook.cget('height')), tab.winfo_reqheight())
            heights.append(session.mode_notebook.winfo_height())
            self.assertEqual(session.log_frame.winfo_height(), log_height)
        self.assertGreater(max(heights), min(heights))

    def test_tab_switch_starts_at_top_and_notebook_focus_does_not_scroll_down(self):
        session = self.session
        area = session.frame.options
        area.canvas.yview_moveto(1)
        self.root.update()
        self.assertGreater(area.canvas.yview()[0], 0)
        session.mode_notebook.select(session.chaos_tab)
        self.root.update()
        self.assertEqual(area.canvas.yview()[0], 0)
        session.mode_notebook.focus_force()
        self.root.update()
        self.assertEqual(area.canvas.yview()[0], 0)
        area.canvas.yview_moveto(.4)
        self.root.update()
        position = area.canvas.yview()[0]
        session._resize_mode_tab()
        self.root.update()
        self.assertAlmostEqual(area.canvas.yview()[0], position, places=2)

    def test_focus_on_tall_tab_container_keeps_tab_strip_visible(self):
        session = self.session
        area = session.frame.options
        for tab in (session.shop_tab, session.chaos_tab):
            with self.subTest(tab=tab):
                session.mode_notebook.select(tab)
                self.root.update()
                area.canvas.yview_moveto(0)
                tab.focus_force()
                self.root.update()
                self.assertEqual(area.canvas.yview()[0], 0)

    def test_tab_switching_does_not_squish_buttons(self):
        session = self.session
        # Cycle through smaller tabs and back to chaos tab
        for tab in (session.penguin_tab, session.shop_tab, session.event_tab, session.chaos_tab):
            session.mode_notebook.select(tab)
            self.root.update()
        # Ensure chaos_start_btn and controls frame are not vertically compressed
        self.assertGreaterEqual(session.chaos_start_btn.winfo_height(), 28)
        self.assertEqual(session.chaos_start_btn.winfo_height(), session.chaos_start_btn.winfo_reqheight())
        self.assertGreaterEqual(float(session.frame.options.canvas.itemcget(session.frame.options.window, 'height')), session.frame.options.content.winfo_reqheight())


    def test_drag_height_survives_restart_and_keeps_sessions_separate(self):
        frame = self.session.frame
        frame._dragging = True
        frame.panes.sashpos(0, frame.panes.winfo_height() - 285)
        self.root.update()
        frame._finish_drag()
        saved = frame.log_height
        self.assertGreater(saved, 260)
        self.root.update()
        reloaded = LogSplitView(self.root, frame.settings_path, 'session_1')
        other = LogSplitView(self.root, frame.settings_path, 'session_2')
        self.assertEqual(reloaded.log_height, saved)
        self.assertEqual(other.log_height, 220)
        self.root.geometry('800x720'); self.root.update()
        self.assertAlmostEqual(frame.log.winfo_height(), saved, delta=5)
        reloaded.destroy(); other.destroy()

    def test_expand_and_restore_keep_original_height(self):
        frame = self.session.frame
        before = frame.log.winfo_height()
        self.session._toggle_log(); self.root.update()
        self.assertFalse(frame.options.winfo_ismapped())
        self.assertGreater(frame.log.winfo_height(), before)
        reloaded = LogSplitView(self.root, frame.settings_path, 'session_1')
        self.assertTrue(reloaded.expanded)
        reloaded.destroy()
        self.session._toggle_log(); self.root.update()
        self.assertTrue(frame.options.winfo_ismapped())
        self.assertAlmostEqual(frame.log.winfo_height(), before, delta=5)

    def test_mouse_drag_saves_new_height(self):
        frame = self.session.frame
        panes = frame.panes
        start = panes.sashpos(0) + 2
        before = frame.log_height
        panes.event_generate('<ButtonPress-1>', x=100, y=start)
        panes.event_generate('<B1-Motion>', x=100, y=start-45)
        self.root.update()
        panes.event_generate('<ButtonRelease-1>', x=100, y=start-45)
        self.root.update()
        self.assertGreater(frame.log_height, before + 20)
        self.assertTrue(frame.settings_path.is_file())

    def test_bad_saved_layout_falls_back_and_large_height_is_clamped(self):
        path = Path(self.temp.name) / 'invalid.json'
        path.write_text('broken', encoding='utf-8')
        frame = LogSplitView(self.root, path, 'session_1')
        self.assertEqual(frame.log_height, 220)
        frame.destroy()
        frame = self.session.frame
        frame.log_height = 9000
        frame._apply_height(); self.root.update()
        self.assertGreaterEqual(frame.options.winfo_height(), 95)
        self.assertGreaterEqual(frame.log.winfo_height(), 95)

    def test_github_button_with_icon_and_shop_resume_flow(self):
        self.assertFalse(hasattr(self.app, 'gear_tab'))
        self.assertIs(self.app.github_button.master, self.app.header_actions)
        self.assertIsNotNone(self.app.github_icon_image)
        self.assertEqual(self.app.github_button.cget('text'), 'GitHub')
        with patch('src.gui.webbrowser.open', return_value=True) as open_mock:
            self.app._open_github_page()
        open_mock.assert_called_once_with('https://github.com/pelierze/EAB')

        session = self.session
        session.adb_controller = object()
        session._record_shop_resume_state(100, 1, False, {'status': 'failed', 'completed_runs': 17})
        session._update_continue_shop_button(running=False)
        self.assertEqual(str(session.continue_shop_btn.cget('state')), 'normal')
        self.assertIn('83', session.continue_shop_btn.cget('text'))

        with patch.object(session, '_start_bot') as start_mock:
            session._continue_shop_bot()
        self.assertEqual(session.refresh_count_entry.get(), '83')
        self.assertEqual(session.sky_stone_budget_entry.get(), '249')
        start_mock.assert_called_once()

    def test_per_tab_completion_sound_checkboxes_persist_and_gate_playback(self):
        session = self.session
        for mode in ('shop', 'penguin', 'chaos', 'event'):
            session._ensure_tab_built(mode)
        self.root.update()

        vars_by_tab = {
            'shop': session.shop_sound_var,
            'penguin': session.penguin_sound_var,
            'chaos': session.chaos_sound_var,
            'event': session.event_sound_var,
        }
        for tab_id, var in vars_by_tab.items():
            self.assertTrue(var.get(), f'{tab_id} sound should default to enabled')

        vars_by_tab['penguin'].set(False)
        vars_by_tab['event'].set(False)
        saved = {tab_id: session._collect_tab_settings(tab_id) for tab_id in vars_by_tab}
        self.assertTrue(saved['shop']['play_sound'])
        self.assertFalse(saved['penguin']['play_sound'])
        self.assertTrue(saved['chaos']['play_sound'])
        self.assertFalse(saved['event']['play_sound'])

        for var in vars_by_tab.values():
            var.set(True)
        session._apply_session_settings_dict(saved)
        self.assertTrue(vars_by_tab['shop'].get())
        self.assertFalse(vars_by_tab['penguin'].get())
        self.assertTrue(vars_by_tab['chaos'].get())
        self.assertFalse(vars_by_tab['event'].get())

        with patch('src.gui.winsound.Beep', create=True) as beep, \
                patch.object(session.root, 'bell') as bell:
            session._play_complete_sound('penguin')
            session._play_stopped_sound('event')
            beep.assert_not_called()
            bell.assert_not_called()

            session._play_complete_sound('shop')
            session._play_stopped_sound('chaos')
            self.assertEqual(beep.call_count, 3)
            bell.assert_not_called()


if __name__ == '__main__': unittest.main()
