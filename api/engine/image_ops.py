import argparse
import io

import pillow_heif
import pymupdf
from PIL import Image, ImageOps

from ocr_pdf import add_text_layer
from user_error import UserError, run

# Register HEIF opener with Pillow for Apple iPhone HEIC/HEIF photos
pillow_heif.register_heif_opener()

A4 = (595.28, 841.89)

def open_upright(path, number):
    """Open a picture the way it is displayed, turned by its EXIF orientation."""
    try:
        im = Image.open(path)
        im.load()
    except Exception as e:
        raise UserError(
            "picture_unreadable", f"Gambar nomor {number} rusak atau formatnya tidak didukung.", number=number) from e
    return im, ImageOps.exif_transpose(im)

def picture_bytes(path, number):
    """
    Encode a picture for a PDF and return it with its size. Photos keep their
    own pixels; only what a PDF cannot hold as it is gets converted.
    """
    source, im = open_upright(path, number)
    if source.format == "JPEG" and source.mode in ("RGB", "L") and im.size == source.size \
            and source.getexif().get(0x0112, 1) == 1:
        with open(path, "rb") as f:
            return f.read(), im.size

    if im.mode.startswith(("I", "F")):
        # 16 bits per channel; convert() would clip nearly everything to white
        low, high = (0, 65535) if im.mode.startswith("I") else im.getextrema()
        scale = 255 / ((high - low) or 1)
        im = im.convert("F").point(lambda v: v * scale - low * scale).convert("L")
    if im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info:
        im = im.convert("RGBA")
        paper = Image.new("RGB", im.size, (255, 255, 255))
        paper.paste(im, mask=im.getchannel("A"))
        im = paper
    elif im.mode not in ("RGB", "L"):
        im = im.convert("RGB")

    out = io.BytesIO()
    if source.format == "PNG" or source.format in ("GIF", "BMP"):
        im.save(out, "PNG", optimize=False)
    else:
        im.save(out, "JPEG", quality=95, subsampling=0)
    return out.getvalue(), im.size

def images_to_pdf(input_files, output_path, orientation="auto", margin=18, ocr=False, lang="ind+eng"):
    """One A4 page per picture, centered and as large as the margin allows."""
    with pymupdf.open() as doc:
        for number, path in enumerate(input_files, start=1):
            data, (width, height) = picture_bytes(path, number)
            landscape = orientation == "landscape" or (orientation == "auto" and width > height)
            page_width, page_height = A4[::-1] if landscape else A4
            page = doc.new_page(width=page_width, height=page_height)
            page.insert_image(page.rect + (margin, margin, -margin, -margin), stream=data, keep_proportion=True)
        if ocr:
            add_text_layer(doc, lang)
        doc.save(output_path, garbage=3, deflate=True)

def compress_image(input_path, output_path, quality=80):
    im = Image.open(input_path)
    im = ImageOps.exif_transpose(im)
    fmt = (im.format or "JPEG").upper()

    if fmt in ("JPEG", "JPG"):
        im = im.convert("RGB")
        im.save(output_path, "JPEG", quality=quality, optimize=True)
    elif fmt == "PNG":
        # Optimize PNG palette
        if im.mode in ("RGBA", "RGB"):
            im = im.convert("P", palette=Image.ADAPTIVE, colors=256)
        im.save(output_path, "PNG", optimize=True)
    elif fmt == "WEBP":
        im.save(output_path, "WEBP", quality=quality, method=6)
    else:
        im.convert("RGB").save(output_path, "JPEG", quality=quality, optimize=True)

def main():
    parser = argparse.ArgumentParser(description="Image Operations Engine")
    subparsers = parser.add_subparsers(dest="command")

    # images-to-pdf
    i2p = subparsers.add_parser("images-to-pdf")
    i2p.add_argument("--output", required=True)
    i2p.add_argument("--orientation", default="auto", choices=["auto", "portrait", "landscape"])
    i2p.add_argument("--margin", type=int, default=18)
    i2p.add_argument("--ocr", action="store_true", help="Embed OCR searchable text layer")
    i2p.add_argument("--lang", default="ind+eng", help="OCR language")
    i2p.add_argument("inputs", nargs="+")

    # compress-image
    comp = subparsers.add_parser("compress-image")
    comp.add_argument("--input", required=True)
    comp.add_argument("--output", required=True)
    comp.add_argument("--quality", type=int, default=80)

    args = parser.parse_args()

    if args.command == "images-to-pdf":
        images_to_pdf(args.inputs, args.output, orientation=args.orientation, margin=args.margin, ocr=args.ocr, lang=args.lang)
        print("SUCCESS")
    elif args.command == "compress-image":
        compress_image(args.input, args.output, args.quality)
        print("SUCCESS")
    else:
        parser.print_help()


if __name__ == "__main__":
    run(main)
