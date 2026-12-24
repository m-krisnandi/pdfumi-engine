import argparse
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor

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

# (dots per inch, JPEG loss), sharpest first. Below the last step small print
# on a scan can no longer be read
STEPS_TO_TARGET = [(150, 0.9), (130, 1.2), (115, 1.6), (100, 2.0), (90, 2.4)]

def shrink_pictures(gs, input_path, output_path, dpi, loss, mono_dpi=200):
    """Draw the file again with every picture at one resolution and JPEG strength.

    Ghostscript keeps pictures with hard edges without loss, which suits drawings and screenshots
    but can make a grainy photo several times larger. Only then all pictures are made JPEG.
    """
    run_ghostscript(gs, input_path, output_path, dpi, loss, mono_dpi)
    if not has_large_lossless_picture(output_path):
        return
    attempt = output_path + ".jpeg.tmp"
    try:
        run_ghostscript(gs, input_path, attempt, dpi, loss, mono_dpi, [
            "-dAutoFilterColorImages=false", "-dAutoFilterGrayImages=false",
            "-dColorImageFilter=/DCTEncode", "-dGrayImageFilter=/DCTEncode",
        ])
        if 0 < os.path.getsize(attempt) < os.path.getsize(output_path) * 0.7:
            shutil.copyfile(attempt, output_path)
    finally:
        if os.path.exists(attempt):
            os.remove(attempt)

def has_large_lossless_picture(path):
    with pymupdf.open(path) as doc:
        pictures = {image[0]: image[8] for page in doc for image in page.get_images()}
        return any(
            kind == "FlateDecode" and len(doc.xref_stream_raw(xref) or b"") > 100_000
            for xref, kind in pictures.items()
        )

def run_ghostscript(gs, input_path, output_path, dpi, loss, mono_dpi, extra=()):
    picture = f"<< /QFactor {loss} /Blend 1 /HSamples [2 1 1 2] /VSamples [2 1 1 2] >>"
    subprocess.run([
        gs, "-sDEVICE=pdfwrite", "-dSAFER", "-dCompatibilityLevel=1.5", "-dAutoRotatePages=/None",
        "-dNOPAUSE", "-dQUIET", "-dBATCH", "-dDetectDuplicateImages=true",
        "-dCompressFonts=true", "-dSubsetFonts=true", "-dDoThumbnails=false",
        "-dDownsampleColorImages=true", "-dDownsampleGrayImages=true", "-dDownsampleMonoImages=true",
        "-dColorImageDownsampleType=/Bicubic", "-dGrayImageDownsampleType=/Bicubic",
        "-dMonoImageDownsampleType=/Bicubic",
        "-dColorImageDownsampleThreshold=1.0", "-dGrayImageDownsampleThreshold=1.0",
        f"-dColorImageResolution={dpi}", f"-dGrayImageResolution={dpi}", f"-dMonoImageResolution={mono_dpi}",
        # Pictures that are already JPEG would otherwise be passed on as they are
        "-dPassThroughJPEGImages=false",
        *extra,
        f"-sOutputFile={output_path}",
        "-c", f"<< /ColorACSImageDict {picture} /GrayACSImageDict {picture} "
              f"/ColorImageDict {picture} /GrayImageDict {picture} >> setdistillerparams",
        "-f", input_path,
    ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)

def compress_to_target(input_path, output_path, target_bytes):
    """Make the file fit, losing no more picture quality than that takes.

    When even the last step is too big, the smallest result is returned.
    """
    compress_pdf(input_path, output_path)
    gs = find_bin("gs")
    if os.path.getsize(output_path) <= target_bytes:
        return
    if is_form_or_long(input_path) or not gs:
        compress_pdf(input_path, output_path, "strong")
        return
    with pymupdf.open(input_path) as doc:
        pages = len(doc)
    attempt = output_path + ".step.tmp"
    packed = output_path + ".packed.tmp"
    try:
        for dpi, loss in STEPS_TO_TARGET:
            shrink_pictures(gs, input_path, attempt, dpi, loss)
            with pymupdf.open(attempt) as doc:
                # Ghostscript reports success even when it drops pages it cannot read
                if len(doc) != pages:
                    return
                doc.save(packed, garbage=4, deflate=True, use_objstms=1)
            if os.path.getsize(packed) < os.path.getsize(output_path):
                shutil.copyfile(packed, output_path)
            if os.path.getsize(output_path) <= target_bytes:
                return
    except subprocess.CalledProcessError:
        return  # the ordinary compression above is still a good result
    finally:
        for path in (attempt, packed):
            if os.path.exists(path):
                os.remove(path)

def compress_both_ways(input_path, output_path):
    """Write the basic result followed by the strong one, and say where the second one starts."""
    paths = {level: f"{output_path}.{level}" for level in ("basic", "strong")}
    # Ghostscript does the work in a process of its own, so the two run at the same time
    with ThreadPoolExecutor(2) as pool:
        for job in [pool.submit(compress_pdf, input_path, path, level) for level, path in paths.items()]:
            job.result()
    size = os.path.getsize(paths["basic"])
    if os.path.getsize(paths["strong"]) >= size:
        paths["strong"] = paths["basic"]
    with open(output_path, "wb") as output:
        for path in paths.values():
            with open(path, "rb") as part:
                shutil.copyfileobj(part, output)
    print(f"NOTICE: basic={size}")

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
        dpi, loss, mono_dpi = (110, 1.3, 150) if level == "strong" else (150, 0.5, 300)
        try:
            shrink_pictures(gs, input_path, temp_gs, dpi, loss, mono_dpi)
            target_file = temp_gs if os.path.getsize(temp_gs) else input_path
        except (subprocess.CalledProcessError, OSError):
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
    parser = argparse.ArgumentParser(description="Make a PDF smaller")
    parser.add_argument("input", help="Path to input PDF")
    parser.add_argument("output", help="Path to output PDF")
    parser.add_argument("--level", choices=["basic", "strong", "both"], default="basic", help="Compression level")
    parser.add_argument("--target-kb", type=int, help="Make the file fit in this many KB if possible")
    args = parser.parse_args()

    if args.target_kb:
        compress_to_target(args.input, args.output, args.target_kb * 1024)
    elif args.level == "both":
        compress_both_ways(args.input, args.output)
    else:
        compress_pdf(args.input, args.output, args.level)
    print("SUCCESS")
