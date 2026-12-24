import tempfile
import unittest
import zipfile
from pathlib import Path

import slides

P = 'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'


class SlidesTest(unittest.TestCase):
    def deck(self, *attributes):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        file = Path(folder.name) / "source.pptx"
        numbers = range(1, len(attributes) + 1)
        with zipfile.ZipFile(file, "w") as deck:
            deck.writestr("ppt/presentation.xml", f"<p:presentation {P}><p:sldIdLst>" + "".join(
                f'<p:sldId id="{255 + n}" r:id="rId{n}"/>' for n in numbers) + "</p:sldIdLst></p:presentation>")
            deck.writestr("ppt/_rels/presentation.xml.rels", "<Relationships>" + "".join(
                f'<Relationship Target="slides/slide{n}.xml" Id="rId{n}"/>' for n in numbers) + "</Relationships>")
            for n, attribute in zip(numbers, attributes):
                deck.writestr(f"ppt/slides/slide{n}.xml", f'<?xml version="1.0"?><p:sld {P}{attribute}><p:cSld/></p:sld>')
        return file

    def shown(self, file):
        with zipfile.ZipFile(file) as deck:
            self.assertIsNone(deck.testzip())
            return [n for n in range(1, 13) if f'r:id="rId{n}"' in deck.read("ppt/presentation.xml").decode()]

    def test_leaves_hidden_slides_out(self):
        file = self.deck(' show="0"', "", ' show="false"', ' show="1"', *[""] * 7)
        self.assertTrue(slides.prepare(file))
        self.assertEqual(self.shown(file), [2, 4, 5, 6, 7, 8, 9, 10, 11])

    def test_other_decks_stay_as_they_are(self):
        for attributes in (["", ""], [' show="0"', ' show="0"']):
            file = self.deck(*attributes)
            before = file.read_bytes()
            self.assertFalse(slides.prepare(file))
            self.assertEqual(file.read_bytes(), before)

    def test_damaged_file_is_left_to_x2t(self):
        file = self.deck("")
        file.write_bytes(b"PK broken")
        self.assertFalse(slides.prepare(file))
        self.assertEqual(file.read_bytes(), b"PK broken")


if __name__ == "__main__":
    unittest.main()
