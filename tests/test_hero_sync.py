import json
import unittest
from unittest.mock import patch

from tools.hero_sync import sync


class HeroDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.rows = {f"h{i}": dict(_id=f"h{i}", id=f"c{i:04}", name=f"Hero {i}",
                                   rarity=5, role="warrior", attribute="fire", zodiac="",
                                   tags=[0], sex=2) for i in range(397)}

    def test_names_and_incomplete_metadata(self):
        data = sync.directory(json.dumps(self.rows), {"h1": "영웅"})
        self.assertEqual(data["c0001"]["name_ko"], "영웅")
        self.assertNotIn("name_ko", data["c0002"])
        self.assertNotIn("zodiac", data["c0002"])
        self.assertNotIn("base_stats", data["c0001"])

    def test_bad_data(self):
        for fields in ({"id": "c0002"}, {"name": ""}, {"id": "bad"}, {"rarity": True},
                       {"tags": ["0"]}, {"role": None}, {"_id": "mismatch"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                sync.directory(json.dumps({**self.rows, "h1": {**self.rows["h1"], **fields}}), {})
        del self.rows["h1"]
        with self.assertRaises(ValueError):
            sync.directory(json.dumps(self.rows), {})
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            sync.directory('{"a":1,"a":2}', {})

    def test_read_static_locale(self):
        with patch.object(sync, "fetch", side_effect=[
            '<script src="js/index.abcdef12.js"></script>',
            '9:"locales/ko-heroes-json",9:"12ab34cd"',
            """t.exports=JSON.parse('{"h1":"영웅"}')""",
        ]) as get:
            self.assertEqual(sync.korean_names(), {"h1": "영웅"})
            self.assertEqual(get.call_args.args[0], "js/locales/ko-heroes-json.12ab34cd.js")

    def test_unexpected_script(self):
        with patch.object(sync, "fetch", return_value='<script src="https://example.org/index.js">'):
            with self.assertRaises(ValueError):
                sync.korean_names()

    def test_translation_failure_keeps_metadata(self):
        with patch.object(sync, "fetch", side_effect=[json.dumps(self.rows), OSError()]), \
                patch.object(sync.subprocess, "run") as run:
            sync.main()
            payload = run.call_args.kwargs["input"].split("'")[1]
            data = json.loads(bytes.fromhex(payload))
            self.assertEqual(len(data), 397)
            self.assertNotIn("name_ko", data["c0001"])
