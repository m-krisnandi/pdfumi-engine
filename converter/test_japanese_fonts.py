import unittest

from japanese_fonts import patch

TABLE = """window["__fonts_infos"] = [
["Arial",0,0,-1,-1,-1,-1,-1,-1],
["Noto Sans CJK HK",1,4,-1,-1,0,4,-1,-1],
["Noto Sans CJK JP",1,0,-1,-1,0,0,-1,-1],
["Noto Sans PhagsPa",2,0,-1,-1,-1,-1,-1,-1],
["IPAGothic",3,0,-1,-1,-1,-1,-1,-1]
];
window["__fonts_ranges"] = [
%s
];
"""


class JapaneseFontsTest(unittest.TestCase):
    def test_kanji_kana_and_punctuation_use_the_japanese_face(self):
        before = TABLE % "32,126,0,12289,12290,1,12300,12300,3,19968,40959,1,43072,43127,3,65377,65439,4"
        self.assertIn("[32,126,0,12289,12290,2,12300,12300,2,19968,40959,2,43072,43127,3,65377,65439,2]", patch(before))

    def test_the_build_stops_when_the_table_looks_different(self):
        with self.assertRaises(ValueError):
            patch((TABLE % "").replace("__fonts_ranges", "ranges"))


if __name__ == "__main__":
    unittest.main()
