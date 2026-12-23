import argparse
import os
import shutil
import subprocess

import pymupdf

def find_bin(name):
    # Check standard paths
    for p in [f"/opt/homebrew/bin/{name}", f"/usr/local/bin/{name}", f"/usr/bin/{name}"]:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which(name)

# Ghostscript draws every page again, which takes minutes for thousands of pages
MAX_GHOSTSCRIPT_PAGES = 1000

def is_form_or_long(input_path):
    with pymupdf.open(input_path) as doc:
        return bool(doc.is_form_pdf) or len(doc) > MAX_GHOSTSCRIPT_PAGES

def compress_in_place(input_path, output_path, level):
    """Shrink pictures and unused data, but leave fields, links and text as they are."""
    dpi, quality = (96, 60) if level == "strong" else (150, 75)
    with pymupdf.open(input_path) as doc:
        doc.rewrite_images(dpi_threshold=dpi + 10, dpi_target=dpi, quality=quality)
        doc.save(output_path, garbage=3, deflate=True, use_objstms=1)

def compress_pdf(input_path, output_path, level="basic"):
    gs = find_bin("gs")
    qpdf = find_bin("qpdf")

    original_size = os.path.getsize(input_path)
    temp_gs = output_path + ".gs.tmp"

    if is_form_or_long(input_path):
        # Ghostscript would draw the fields onto the page, so nobody could fill them in
        compress_in_place(input_path, temp_gs, level)
        target_file = temp_gs
    elif gs:
        # Ghostscript settings with sandbox protection (-dSAFER)
        if level == "strong":
            pdf_settings = "/screen"
            res = "96"
            mono_res = "150"
        else: # basic
            pdf_settings = "/ebook"
            res = "150"
            mono_res = "300"

        cmd = [
            gs,
            "-sDEVICE=pdfwrite",
            "-dSAFER",
            "-dCompatibilityLevel=1.5",
            f"-dPDFSETTINGS={pdf_settings}",
            # /screen and /ebook would otherwise turn pages to match their text
            "-dAutoRotatePages=/None",
            "-dNOPAUSE",
            "-dQUIET",
            "-dBATCH",
            "-dColorImageDownsampleType=/Bicubic",
            f"-dColorImageResolution={res}",
            "-dGrayImageDownsampleType=/Bicubic",
            f"-dGrayImageResolution={res}",
            "-dMonoImageDownsampleType=/Bicubic",
            f"-dMonoImageResolution={mono_res}",
            "-dDetectDuplicateImages=true",
            "-dCompressFonts=true",
            "-dSubsetFonts=true",
            "-dDoThumbnails=false",
            f"-sOutputFile={temp_gs}",
            input_path
        ]

        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if res.returncode == 0 and os.path.isfile(temp_gs) and os.path.getsize(temp_gs) > 0:
            target_file = temp_gs
        else:
            target_file = input_path
    else:
        # Fallback to PyMuPDF deflate
        try:
            doc = pymupdf.open(input_path)
            doc.save(temp_gs, garbage=4, deflate=True, clean=True)
            doc.close()
            target_file = temp_gs
        except Exception:
            target_file = input_path

    # Secondary optimization via QPDF (linearization & object streams)
    if qpdf and os.path.isfile(target_file):
        cmd_qpdf = [
            qpdf,
            "--linearize",
            "--object-streams=generate",
            target_file,
            output_path
        ]
        res_qpdf = subprocess.run(cmd_qpdf, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if res_qpdf.returncode != 0:
            shutil.copyfile(target_file, output_path)
    else:
        shutil.copyfile(target_file, output_path)

    # Cleanup temp
    if os.path.exists(temp_gs):
        try:
            os.remove(temp_gs)
        except OSError:
            pass

    # Safety check: if compression actually increased file size (e.g. already compressed vector), keep original
    if os.path.exists(output_path):
        new_size = os.path.getsize(output_path)
        if new_size > original_size:
            shutil.copyfile(input_path, output_path)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Smallpdf-grade PDF Compressor")
    parser.add_argument("input", help="Path to input PDF")
    parser.add_argument("output", help="Path to output PDF")
    parser.add_argument("--level", choices=["basic", "strong"], default="basic", help="Compression level")
    args = parser.parse_args()

    compress_pdf(args.input, args.output, args.level)
    print("SUCCESS")
