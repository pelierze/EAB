import unittest
from pathlib import Path

from build_support.release_assets import used_images
from src.chaos.bot import PartyRecruitmentBot
from src.chaos.observer import RecruitmentObserver
from src.image_matcher import read_image

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / 'images/chaos/hero_selection/raw'


class FilterPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.observer = RecruitmentObserver(ROOT)

    def frame(self, filename):
        return read_image(str(RAW / filename))

    def bot(self, hero_name):
        bot = object.__new__(PartyRecruitmentBot)
        bot.observer = self.observer
        bot.active_hero = next(hero for hero in self.observer.config['heroes'].values()
                               if hero['name'] == hero_name)
        return bot

    def test_reported_and_local_menus_reach_correct_element(self):
        for filename, hero_name, element in (
                ('knight_issue15_filter_open.png', '모험가 라스', 'fire_1'),
                ('knight_local_filter_open_live.png', '그림자 로제', 'dark_1')):
            with self.subTest(filename=filename):
                frame = self.frame(filename)
                bot = self.bot(hero_name)
                self.assertEqual(self.observer.find(frame, 'filter_panel'), (65, 65, 870, 335))
                self.assertIsNone(bot._filter_button(frame))
                self.assertEqual(bot._element_state(frame),
                                 ('unselected', *self.observer.find(frame, element)))

    def test_legacy_menu_recognizes_plain_and_selected_symbols(self):
        for filename in ('knight_filter_menu.png', 'knight_dark_filter_selected_live.png'):
            with self.subTest(filename=filename):
                frame = self.frame(filename)
                self.assertIsNone(self.observer.find(frame, 'filter_element_label'))
                self.assertIsNotNone(self.observer.find(frame, 'filter_panel'))
                self.assertIsNotNone(self.bot('그림자 로제')._element_state(frame))

    def test_closed_menus_are_not_mistaken_for_open_menus(self):
        filenames = [p.name for p in RAW.glob('*full*.png')]
        filenames += ['knight_issue14_live.png', 'knight_dark_filter.png']
        for filename in filenames:
            with self.subTest(filename=filename):
                self.assertIsNone(self.observer.find(self.frame(filename), 'filter_panel'))

    def test_borderless_panel_requires_three_aligned_elements(self):
        frame = self.frame('knight_local_filter_open_live.png')
        source = frame.copy()
        frame[:] = 0
        frame[84:107, 370:395] = source[84:107, 370:395]
        frame[110:170, 630:840] = source[110:170, 630:840]
        self.assertIsNotNone(self.observer.find(frame, 'filter_panel'))
        self.assertEqual(self.bot('그림자 로제')._element_state(frame)[0], 'unselected')
        frame[110:170, 630:700] = 0
        self.assertIsNotNone(self.observer.find(frame, 'dark_1'))
        self.assertIsNone(self.observer.find(frame, 'filter_panel'))
        self.assertIsNone(self.bot('그림자 로제')._element_state(frame))

    def test_either_arrow_is_sufficient_but_one_is_required(self):
        for y in (84, 188):
            frame = self.frame('knight_local_filter_open_live.png')
            frame[y:y+23, 360:410] = 0
            self.assertIsNotNone(self.observer.find(frame, 'filter_panel'))
            frame[60:265, 260:420] = 0
            self.assertIsNone(self.observer.find(frame, 'filter_panel'))

    def test_symbol_order_and_spacing_can_change_but_height_is_bounded(self):
        for dy in (0, 10, 11):
            with self.subTest(dy=dy):
                frame = self.frame('knight_local_filter_open_live.png')
                # Fire and dark both start at center y=140. Move dark before fire.
                frame[110:170, 700:765] = 0
                icon = frame[120:160, 778:822].copy()
                frame[110:170, 770:830] = 0
                frame[120+dy:160+dy, 435:479] = icon
                _, y, _, h = self.observer.find(frame, 'dark_1')
                self.assertEqual(y + h / 2, 140 + dy)
                self.assertEqual(self.observer.find(frame, 'filter_panel') is not None, dy <= 10)

    def test_issue18_selected_element_does_not_require_hidden_list_icon(self):
        frame = self.frame('knight_issue18_fire_selected.png')
        bot = self.bot('모험가 라스')
        self.assertIsNone(self.observer.header(frame, bot.active_hero))
        self.assertEqual(bot._element_state(frame),
                         ('selected', *self.observer.find(frame, 'fire_2')))

    def test_hidden_list_does_not_block_legacy_knight_element_check(self):
        from src.chaos.bot import KnightRecruitmentBot
        frame = self.frame('knight_local_filter_open_live.png')
        frame[400:595, 345:1280] = 0
        frame[80:400, 935:1280] = 0
        bot = object.__new__(KnightRecruitmentBot)
        bot.observer = self.observer
        self.assertIsNone(self.observer.find(frame, 'knight_header'))
        self.assertEqual(bot._element_state(frame),
                         ('unselected', *self.observer.find(frame, 'dark_1')))

    def test_panel_needs_only_icons_in_package(self):
        assets = set(used_images(ROOT))
        self.assertIn('images/chaos/hero_selection/templates/controls/filter_reset_arrow.png', assets)
        self.assertIn('images/chaos/hero_selection/templates/controls/fire_1.png', assets)
        self.assertNotIn('images/chaos/hero_selection/templates/controls/filter_panel_frame.png', assets)
        self.assertNotIn('images/chaos/hero_selection/raw/filter_element_label.png', assets)
        for filename in ('knight_issue15_filter_open.png', 'knight_local_filter_open_live.png'):
            self.assertNotIn('images/chaos/hero_selection/raw/' + filename, assets)


if __name__ == '__main__':
    unittest.main()
