"""Run in this folder, with olefile installed: python3 -m unittest"""
import contextlib
import socket
import stat
import tempfile
import threading
import unittest
from pathlib import Path

import server


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(self.folder.cleanup)
        self.path = self.folder.name + "/s"
        self.server = server.Server(self.path, server.Handler)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def x2t(self, script):
        path = Path(self.folder.name) / "x2t"
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
        server.X2T = str(path)

    def ask(self, header, content=b""):
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(20)
            client.connect(self.path)
            client.sendall(header + content)
            # macOS refuses this when the server has already answered and gone
            with contextlib.suppress(OSError):
                client.shutdown(socket.SHUT_WR)
            return client.makefile("rb").read()

    def test_returns_the_pdf(self):
        self.x2t('out=$(sed -n "s/.*<m_sFileTo>\\(.*\\)<.m_sFileTo>.*/\\1/p" "$1"); printf %%PDF > "$out"')
        self.assertEqual(self.ask(b"docx 3\n", b"abc"), b"OK 4\n%PDF")

    def test_explains_why_there_is_no_pdf(self):
        for code, word in ((91, b"PASSWORD"), (89, b"DAMAGED"), (93, b"TOO_BIG"), (1, b"FAILED"), (0, b"FAILED")):
            with self.subTest(code):
                self.x2t(f"exit {code}")
                self.assertEqual(self.ask(b"xlsx 3\n", b"abc"), word + b"\n")

    def test_recognises_a_password_x2t_calls_damaged(self):
        self.x2t("exit 89")
        file = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + "EncryptedPackage".encode("utf-16le")
        self.assertEqual(self.ask(b"docx %d\n" % len(file), file), b"PASSWORD\n")

    def test_a_pptx_that_is_no_zip_is_damaged(self):
        self.x2t("exit 88")
        self.assertEqual(self.ask(b"pptx 3\n", b"abc"), b"DAMAGED\n")

    def test_says_when_x2t_crashes_on_an_old_file(self):
        self.x2t("kill -ABRT $$")
        for kind, word in ((b"doc", b"OLD_FORMAT\n"), (b"xls", b"OLD_FORMAT\n"), (b"docx", b"FAILED\n")):
            with self.subTest(kind):
                self.assertEqual(self.ask(kind + b" 3\n", b"abc"), word)

    def test_repairs_a_doc_that_ends_with_a_table_and_tries_again(self):
        # Like x2t: crashes on the file as it was, and copies the repaired one
        broken = Path(__file__).with_name("testdata") / "ends-with-table.doc"
        self.x2t(f'''from=$(sed -n "s/.*<m_sFileFrom>\\(.*\\)<.m_sFileFrom>.*/\\1/p" "$1")
out=$(sed -n "s/.*<m_sFileTo>\\(.*\\)<.m_sFileTo>.*/\\1/p" "$1")
cmp -s "$from" "{broken}" && kill -ABRT $$; printf %%PDF > "$out"''')
        self.assertEqual(self.ask(b"doc %d\n" % broken.stat().st_size, broken.read_bytes()), b"OK 4\n%PDF")

    def test_ends_a_conversion_that_takes_too_long(self):
        self.x2t("sleep 30")
        self.addCleanup(setattr, server, "TIMEOUT", server.TIMEOUT)
        server.TIMEOUT = 1
        self.assertEqual(self.ask(b"docx 3\n", b"abc"), b"TOO_BIG\n")

    def test_refuses_other_requests(self):
        for header in (b"exe 3\n", b"docx x\n", b"docx 999999999999\n", b"\n"):
            self.assertEqual(self.ask(header), b"FAILED\n", header)

    def test_answers_the_health_check(self):
        self.assertEqual(self.ask(b"ping\n"), b"OK 0\n")


if __name__ == "__main__":
    unittest.main()
