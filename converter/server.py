"""Converts Office files to PDF with x2t, over a Unix socket, so the container needs no network.

Request:  "<docx|doc|xlsx|xls|pptx> <size>\n" + file, or "ping\n"
Response: "OK <size>\n" + PDF, or one word: PASSWORD, DAMAGED, OLD_FORMAT, TOO_BIG, BUSY, FAILED
"""
import os
import resource
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

import old_sheet
import old_word
import pdf_letters
import sheet_pages
import slides
import word_pages

SOCKET = os.environ.get("OFFICE_SOCKET", "/run/office/office.sock")
ROOT = os.environ.get("D", "/var/www/onlyoffice/documentserver")
X2T = os.environ.get("X2T", ROOT + "/server/FileConverter/bin/x2t")
TIMEOUT = int(os.environ.get("OFFICE_TIMEOUT_SECONDS", "60"))
QUEUE_TIMEOUT = int(os.environ.get("OFFICE_QUEUE_SECONDS", "50"))
MAX_INPUT = 200 * 1024 * 1024
MAX_OUTPUT = 500 * 1024 * 1024
slots = threading.BoundedSemaphore(int(os.environ.get("OFFICE_CONCURRENCY", "2")))

# x2t exit codes: https://github.com/ONLYOFFICE/core/blob/master/Common/OfficeFileErrorDescription.h
PASSWORD = {90, 91}
TOO_BIG = {93, 94, 96}
DAMAGED = {80, 82, 84, 86, 89, 95}

PDF, XLSX = 513, 257  # Numbers of formats in x2t
XLS_TIMEOUT = 20
PARAMS = """<?xml version="1.0" encoding="utf-8"?><TaskQueueDataConvert>
<m_sFileFrom>{src}</m_sFileFrom><m_sFileTo>{out}</m_sFileTo><m_nFormatTo>{kind}</m_nFormatTo>
<m_bIsNoBase64>true</m_bIsNoBase64><m_sFontDir>/usr/share/fonts</m_sFontDir>
<m_sAllFontsPath>{root}/server/FileConverter/bin/AllFonts.js</m_sAllFontsPath>
<m_sThemeDir>{root}/sdkjs/slide/themes</m_sThemeDir><m_sTempDir>{tmp}</m_sTempDir>{extra}</TaskQueueDataConvert>"""
# Like Excel's "fit all columns on one page"
SHEET = ('<m_sJsonParams>{"spreadsheetLayout":{"ignorePrintArea":false,"fitToWidth":1,"fitToHeight":0}}'
         "</m_sJsonParams>")


def limit_child():
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_OUTPUT, MAX_OUTPUT))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # When the container runs out of memory, end this conversion and keep the server
    oom = Path("/proc/self/oom_score_adj")
    if oom.exists():
        oom.write_text("1000")


def is_encrypted(source: Path):
    """Word and Excel put a file with a password in an old-style container, which x2t only calls damaged."""
    data = source.read_bytes()
    return data.startswith(b"\xd0\xcf\x11\xe0") and "EncryptedPackage".encode("utf-16le") in data


def convert(source: Path, work: Path):
    """The PDF's path, or the word that says why there is none."""
    if is_encrypted(source):
        return "PASSWORD"
    output, temp = work / "out.pdf", work / "tmp"
    temp.mkdir()
    if source.suffix == ".doc":
        old_word.align_right_to_left(source)
    extra = SHEET if source.suffix.startswith(".xls") else ""
    turned = word_pages.prepare(source) if source.suffix == ".docx" else []
    if source.suffix == ".xlsx":
        sheet_pages.prepare(source)
    if source.suffix == ".pptx":
        if not zipfile.is_zipfile(source):
            return "DAMAGED"  # x2t blames its settings
        slides.prepare(source)
    if source.suffix == ".xls":
        prepared = old_sheet.to_xlsx(source, lambda target: run_x2t(source, target, temp, work, kind=XLSX, timeout=XLS_TIMEOUT))
        source = prepared or source
    code = run_x2t(source, output, temp, work, extra)
    if code == -signal.SIGABRT and source.suffix == ".doc" and old_word.add_last_paragraph(source):
        print("added the last paragraph to a .doc", flush=True)
        code = run_x2t(source, output, temp, work)
    if code == 0 and output.is_file() and output.stat().st_size:
        pdf_letters.correct(output)
        word_pages.finish(output, turned)
        return output
    print(f"x2t {source.suffix} {source.stat().st_size} bytes: {code}", flush=True)
    if code in PASSWORD:
        return "PASSWORD"
    if code in TOO_BIG or code == "timeout" or code == -signal.SIGKILL:
        return "TOO_BIG"
    # Old files that Word did not make can still crash x2t
    if source.suffix in (".doc", ".xls") and isinstance(code, int) and code < 0:
        return "OLD_FORMAT"
    return "DAMAGED" if code in DAMAGED else "FAILED"


def run_x2t(source: Path, output: Path, temp: Path, work: Path, extra="", kind=PDF, timeout=None):
    """The exit code, or "timeout"."""
    params = work / "params.xml"
    params.write_text(PARAMS.format(src=source, out=output, root=ROOT, tmp=temp, extra=extra, kind=kind))
    with open(work / "log", "wb") as log:
        process = subprocess.Popen([X2T, str(params)], stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=work,
                                   start_new_session=True, preexec_fn=limit_child)
        try:
            code = process.wait(timeout or TIMEOUT)
        except subprocess.TimeoutExpired:
            code = "timeout"
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
    return code


class Handler(socketserver.StreamRequestHandler):
    timeout = 120

    def handle(self):
        kind, _, size = self.rfile.readline(64).decode("ascii", "replace").strip().partition(" ")
        if kind == "ping":
            self.wfile.write(b"OK 0\n")
            return
        if kind not in ("docx", "doc", "xlsx", "xls", "pptx") or not size.isdigit() or int(size) > MAX_INPUT:
            self.wfile.write(b"FAILED\n")
            return
        with tempfile.TemporaryDirectory(prefix="office-", ignore_cleanup_errors=True) as folder:
            source = Path(folder) / f"source.{kind}"
            left = int(size)
            with open(source, "wb") as file:
                while left:
                    chunk = self.rfile.read(min(left, 1 << 20))
                    if not chunk:
                        return
                    file.write(chunk)
                    left -= len(chunk)
            if not slots.acquire(timeout=QUEUE_TIMEOUT):
                self.wfile.write(b"BUSY\n")
                return
            started = time.monotonic()
            try:
                result = convert(source, Path(folder))
            finally:
                slots.release()
            if isinstance(result, str):
                self.wfile.write(f"{result}\n".encode())
                return
            print(f"x2t .{kind} {size} bytes: ok in {time.monotonic() - started:.1f}s", flush=True)
            self.wfile.write(f"OK {result.stat().st_size}\n".encode())
            with open(result, "rb") as pdf:
                shutil.copyfileobj(pdf, self.wfile, 1 << 20)


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 64


def main():
    if sys.argv[1:] == ["ping"]:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(4)
            client.connect(SOCKET)
            client.sendall(b"ping\n")
            sys.exit(client.recv(3) != b"OK ")
    for left in Path(tempfile.gettempdir()).glob("office-*"):
        shutil.rmtree(left, ignore_errors=True)
    Path(SOCKET).unlink(missing_ok=True)
    with Server(SOCKET, Handler) as server:
        os.chmod(SOCKET, 0o600)
        print("ready", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
