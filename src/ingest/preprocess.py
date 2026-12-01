"""Pure file handling for Ingest: detect the real file type, render, normalise. No AWS calls.

Uploaded diagrams are untrusted input, so:
- the type comes from the file's first bytes (magic bytes), never from its name;
- Pillow may only decode the one format detected, and refuses images over MAX_PIXELS
  (decompression bombs);
- PDFs are rendered with PDFium (pypdfium2), page 1 only, at a bounded scale;
- the output is always a fresh RGB PNG, so nothing from the original file (metadata,
  extra frames, embedded content) reaches the model.
"""

import io
from dataclasses import dataclass

import pypdfium2 as pdfium
from PIL import Image, ImageOps

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"
PDF_MAGIC = b"%PDF-"

MAX_PIXELS = 50_000_000  # decoded size limit for source images (e.g. ~7000 x 7000)
MAX_PDF_SCALE = 4.0  # at most 288 dpi when rendering a PDF page
MAX_OUTPUT_BYTES = 3_750_000  # Bedrock Converse limit for one image


class Rejected(Exception):  # noqa: N818 - a domain outcome, not a programming error
    """The upload is not acceptable. `code` is stored on the job as the failure reason."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Normalized:
    png: bytes
    media_type: str  # detected type of the original
    width: int
    height: int
    page_count: int | None  # PDFs only


def detect_media_type(data: bytes) -> str:
    if data.startswith(PNG_MAGIC):
        return "image/png"
    if data.startswith(JPEG_MAGIC):
        return "image/jpeg"
    if data.startswith(PDF_MAGIC):
        return "application/pdf"
    raise Rejected("unsupported_file_type", "file is not a PNG, JPEG or PDF")


def normalize(data: bytes, max_long_edge: int) -> Normalized:
    """Return the diagram as an RGB PNG whose longest side is at most `max_long_edge`."""
    media_type = detect_media_type(data)
    page_count = None
    if media_type == "application/pdf":
        image, page_count = _render_pdf(data, max_long_edge)
    else:
        image = _decode_image(data, "PNG" if media_type == "image/png" else "JPEG")

    image = _to_rgb(image)
    image.thumbnail((max_long_edge, max_long_edge), Image.Resampling.LANCZOS)
    png, (width, height) = _encode_png(image)
    return Normalized(png, media_type, width, height, page_count)


def _decode_image(data: bytes, fmt: str) -> Image.Image:
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    try:
        # verify() checks structure without decoding; a verified image must be reopened to use it.
        with Image.open(io.BytesIO(data), formats=[fmt]) as probe:
            probe.verify()
        image = Image.open(io.BytesIO(data), formats=[fmt])
        image.load()
    except Image.DecompressionBombError as exc:
        raise Rejected("image_too_large", f"image exceeds {MAX_PIXELS} pixels") from exc
    except Exception as exc:
        raise Rejected("invalid_image", f"could not read the {fmt} image: {exc}") from exc
    return ImageOps.exif_transpose(image)  # honour camera rotation in JPEG photos of diagrams


def _render_pdf(data: bytes, max_long_edge: int) -> tuple[Image.Image, int]:
    try:
        pdf = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        # Includes password-protected PDFs.
        raise Rejected("invalid_pdf", f"could not open the PDF: {exc}") from exc
    try:
        page_count = len(pdf)
        if page_count == 0:
            raise Rejected("invalid_pdf", "the PDF has no pages")
        page = pdf[0]
        width_pt, height_pt = page.get_size()
        if min(width_pt, height_pt) <= 0:
            raise Rejected("invalid_pdf", "page 1 has no size")
        # 1 PDF point = 1 pixel at scale 1. Render at the size we need, capped.
        scale = min(max_long_edge / max(width_pt, height_pt), MAX_PDF_SCALE)
        if width_pt * height_pt * scale * scale > MAX_PIXELS:
            raise Rejected("image_too_large", "page 1 is too large to render")
        image = page.render(scale=scale, fill_color=(255, 255, 255, 255)).to_pil()
        return image, page_count
    finally:
        pdf.close()


def _to_rgb(image: Image.Image) -> Image.Image:
    """Flatten transparency onto white (diagrams are drawn on white) and drop palettes/alpha."""
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def _encode_png(image: Image.Image) -> tuple[bytes, tuple[int, int]]:
    """Encode as PNG, shrinking until it fits the model's per-image size limit.

    Returns the PNG and its final (width, height), which may be smaller than the input's.
    """
    while True:
        buf = io.BytesIO()
        image.save(buf, format="PNG", optimize=True)
        if buf.tell() <= MAX_OUTPUT_BYTES:
            return buf.getvalue(), image.size
        new_size = (max(1, int(image.width * 0.85)), max(1, int(image.height * 0.85)))
        image = image.resize(new_size, Image.Resampling.LANCZOS)
