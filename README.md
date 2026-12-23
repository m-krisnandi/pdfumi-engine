# PDFumi conversion engine

The code that [PDFumi](https://pdfumi.com) uses to convert, compress and read documents on its server.
This is the source of the version that is running now. Third-party programs and their licenses are listed
at [pdfumi.com/en/licenses](https://pdfumi.com/en/licenses).

- `api/engine/`: PDF to Word, Excel and pictures, compression and OCR. Python scripts that use PyMuPDF, pdf2docx,
  Ghostscript, OCRmyPDF, Tesseract, QPDF and Poppler. Each script is a command line program: run it with `--help`.
- `converter/`: Word and Excel to PDF with x2t from ONLYOFFICE Docs, used unmodified. A small server on a Unix socket.

`converter/word_fonts.py` makes renamed copies of Noto CJK (OFL-1.1) and the IPA Fonts (IPA Font License 1.0) when the
image is built. No font files are part of this repository. To use the original fonts instead, remove the `fonts` stage
and the `COPY --from=fonts` line from `converter/Dockerfile`.

## Run

`api/engine/Dockerfile` and `converter/Dockerfile` build both parts:

```bash
docker build -t pdfumi-engine api/engine
docker run --rm pdfumi-engine python test_engine.py

docker build -t pdfumi-converter converter
```

## License

Copyright (C) 2026 Muhamad Krisnandi. Licensed under the GNU Affero General Public License, version 3 (see `LICENSE`).
