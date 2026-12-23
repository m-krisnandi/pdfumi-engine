import shutil
import struct
import tempfile
import unittest
from pathlib import Path

import olefile

import old_word

DATA = Path(__file__).with_name("testdata")


class OldWordTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "a.doc"

    def use(self, name):
        shutil.copy(DATA / name, self.file)
        return self.file.read_bytes()

    def text(self):
        with olefile.OleFileIO(str(self.file)) as word:
            document = word.openstream("WordDocument").read()
        start, end = struct.unpack_from("<2I", document, 24)
        return document[start:end].decode("utf-16le")

    def test_adds_the_paragraph_after_a_table_and_keeps_the_rest(self):
        before = self.use("ends-with-table.doc")
        text = self.text()
        self.assertTrue(text.endswith("Barang 3\x07\x07"))

        self.assertTrue(old_word.add_last_paragraph(self.file))
        self.assertEqual(self.text(), text + "\r")
        self.assertEqual(len(self.file.read_bytes()), len(before))
        self.assertFalse(old_word.add_last_paragraph(self.file), "nothing is left to repair")

    def test_leaves_other_files_alone(self):
        good = self.use("ends-with-text.doc")
        table = (DATA / "ends-with-table.doc").read_bytes()
        for content in (good, table[:len(table) // 2], b"", b"abc", good[:600] + bytes(len(good) - 600)):
            with self.subTest(len(content)):
                self.file.write_bytes(content)
                self.assertFalse(old_word.add_last_paragraph(self.file))
                self.assertEqual(self.file.read_bytes(), content)

    def test_swaps_the_sides_of_right_to_left_paragraphs_only(self):
        # Five Arabic paragraphs and five Latin ones: default, left, center, right and justified
        before = self.use("right-to-left.doc")
        self.assertTrue(old_word.align_right_to_left(self.file))
        after = self.file.read_bytes()
        self.assertEqual(len(after), len(before))
        self.assertEqual(sorted((a, b) for a, b in zip(before, after) if a != b), [(0, 2), (2, 0), (2, 0)])
        self.assertTrue(old_word.align_right_to_left(self.file))
        self.assertEqual(self.file.read_bytes(), before)

        latin = self.use("ends-with-text.doc")
        self.assertFalse(old_word.align_right_to_left(self.file))
        self.assertEqual(self.file.read_bytes(), latin)

    def test_survives_damaged_right_to_left_files(self):
        good = self.use("right-to-left.doc")
        for at in range(0, len(good) - 4, 61):
            damaged = bytearray(good)
            damaged[at:at + 4] = b"\xff\xff\xff\xff"
            self.file.write_bytes(damaged)
            if not old_word.align_right_to_left(self.file):
                self.assertEqual(self.file.read_bytes(), damaged, at)

    def test_survives_damaged_files(self):
        table = self.use("ends-with-table.doc")
        for at in range(0, len(table) - 4, 37):
            damaged = bytearray(table)
            damaged[at:at + 4] = b"\xff\xff\xff\xff"
            self.file.write_bytes(damaged)
            if not old_word.add_last_paragraph(self.file):
                self.assertEqual(self.file.read_bytes(), damaged, at)


if __name__ == "__main__":
    unittest.main()
