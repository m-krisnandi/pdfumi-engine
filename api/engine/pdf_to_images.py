import sys
import os
import shutil
import subprocess
import argparse
import zipfile
import tempfile

def find_bin(name):
    for p in [f"/opt/homebrew/bin/{name}", f"/usr/local/bin/{name}", f"/usr/bin/{name}"]:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which(name)

def pdf_to_images(input_path, output_zip_path, fmt="jpg", dpi=200):
    pdftoppm = find_bin("pdftoppm")
    fmt = fmt.lower()
    if fmt == "jpeg":
        fmt = "jpg"

    with tempfile.TemporaryDirectory() as tmpdir:
        generated_files = []

        if pdftoppm:
            prefix = os.path.join(tmpdir, "page")
            flag = "-jpeg" if fmt == "jpg" else "-png"
            cmd = [
                pdftoppm,
                flag,
                "-r", str(dpi),
                input_path,
                prefix
            ]
            subprocess.run(cmd, check=True)

            # Collect files
            for fname in sorted(os.listdir(tmpdir)):
                if fname.startswith("page") and (fname.endswith(".jpg") or fname.endswith(".png") or fname.endswith(".jpeg")):
                    generated_files.append(os.path.join(tmpdir, fname))
        else:
            # Fallback to PyMuPDF
            import pymupdf
            doc = pymupdf.open(input_path)
            zoom = dpi / 72.0
            mat = pymupdf.Matrix(zoom, zoom)
            for i, page in enumerate(doc):
                pix = page.get_pixmap(matrix=mat, alpha=(fmt == "png"))
                out_name = os.path.join(tmpdir, f"page-{i+1:03d}.{fmt}")
                pix.save(out_name)
                generated_files.append(out_name)
            doc.close()

        # Pictures are compressed already
        digits = max(3, len(str(len(generated_files))))
        with zipfile.ZipFile(output_zip_path, "w", zipfile.ZIP_STORED) as zf:
            for i, fpath in enumerate(generated_files):
                ext = os.path.splitext(fpath)[1]
                zf.write(fpath, f"page-{i+1:0{digits}d}{ext}")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="PDF to Images (ZIP)")
    parser.add_argument("input", help="Path to input PDF")
    parser.add_argument("output", help="Path to output ZIP")
    parser.add_argument("--format", choices=["jpg", "png", "jpeg"], default="jpg")
    parser.add_argument("--dpi", type=int, default=200)
    args = parser.parse_args()

    pdf_to_images(args.input, args.output, args.format, args.dpi)
    print("SUCCESS")
