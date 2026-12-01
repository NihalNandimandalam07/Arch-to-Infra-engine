"""Tests for diagram type detection and normalisation (src/ingest/preprocess.py)."""

import io
import os

import pytest
from PIL import Image

from ingest import preprocess
from ingest.preprocess import Rejected, detect_media_type, normalize

EDGE = 1568


def image_bytes(fmt: str, size=(800, 600), mode="RGB", color=(255, 255, 255), **save) -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, format=fmt, **save)
    return buf.getvalue()


def decode(png: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(png))
    img.load()
    return img


# --- type detection -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (image_bytes("PNG"), "image/png"),
        (image_bytes("JPEG"), "image/jpeg"),
        (image_bytes("PDF"), "application/pdf"),
    ],
    ids=["png", "jpeg", "pdf"],
)
def test_detects_real_type(data, expected):
    assert detect_media_type(data) == expected


@pytest.mark.parametrize(
    "data",
    [image_bytes("GIF"), b"<svg xmlns='http://www.w3.org/2000/svg'/>", b"", b"MZ\x90\x00"],
    ids=["gif", "svg", "empty", "exe"],
)
def test_rejects_other_types(data):
    with pytest.raises(Rejected) as exc:
        detect_media_type(data)
    assert exc.value.code == "unsupported_file_type"


# --- images ---------------------------------------------------------------------------------


def test_png_output_is_rgb_png_with_same_size_when_small():
    out = normalize(image_bytes("PNG", (800, 600)), EDGE)
    img = decode(out.png)
    assert (img.format, img.mode, img.size) == ("PNG", "RGB", (800, 600))
    assert (out.media_type, out.width, out.height, out.page_count) == ("image/png", 800, 600, None)


def test_large_image_is_scaled_down_keeping_aspect_ratio():
    out = normalize(image_bytes("PNG", (4000, 2000)), EDGE)
    assert (out.width, out.height) == (EDGE, EDGE // 2)


def test_small_image_is_not_scaled_up():
    out = normalize(image_bytes("JPEG", (300, 200)), EDGE)
    assert (out.width, out.height) == (300, 200)


def test_transparent_background_becomes_white():
    out = normalize(image_bytes("PNG", (10, 10), mode="RGBA", color=(0, 0, 0, 0)), EDGE)
    assert decode(out.png).getpixel((5, 5)) == (255, 255, 255)


def test_jpeg_exif_rotation_is_applied():
    exif = Image.Exif()
    exif[0x0112] = 6  # "rotate 90° clockwise" (portrait photo of a landscape diagram)
    out = normalize(image_bytes("JPEG", (400, 300), exif=exif.tobytes()), EDGE)
    assert (out.width, out.height) == (300, 400)


def test_truncated_image_is_rejected():
    data = image_bytes("PNG", (800, 600))
    with pytest.raises(Rejected) as exc:
        normalize(data[:60], EDGE)
    assert exc.value.code == "invalid_image"


def test_png_bytes_cannot_be_decoded_as_another_format():
    # A file that starts like a PNG but isn't one is rejected, never decoded by another parser.
    with pytest.raises(Rejected) as exc:
        normalize(preprocess.PNG_MAGIC + image_bytes("GIF"), EDGE)
    assert exc.value.code == "invalid_image"


def test_decompression_bomb_is_rejected(monkeypatch):
    monkeypatch.setattr(preprocess, "MAX_PIXELS", 10_000)
    with pytest.raises(Rejected) as exc:
        normalize(image_bytes("PNG", (300, 300)), EDGE)  # 90,000 px > 2 x limit
    assert exc.value.code == "image_too_large"


def test_output_is_shrunk_to_fit_the_model_size_limit(monkeypatch):
    monkeypatch.setattr(preprocess, "MAX_OUTPUT_BYTES", 50_000)
    noisy = Image.frombytes("RGB", (600, 600), os.urandom(600 * 600 * 3))  # incompressible
    buf = io.BytesIO()
    noisy.save(buf, format="PNG")
    out = normalize(buf.getvalue(), EDGE)
    assert len(out.png) <= 50_000
    assert out.width < 600


# --- PDFs -----------------------------------------------------------------------------------


def test_pdf_first_page_is_rendered_and_pages_counted():
    pages = [Image.new("RGB", (612, 792), "white"), Image.new("RGB", (612, 792), "white")]
    buf = io.BytesIO()
    pages[0].save(buf, format="PDF", save_all=True, append_images=pages[1:], resolution=72)
    out = normalize(buf.getvalue(), EDGE)
    assert out.media_type == "application/pdf"
    assert out.page_count == 2
    assert out.height == EDGE  # portrait page rendered so the long edge hits the target
    assert decode(out.png).mode == "RGB"


def test_corrupt_pdf_is_rejected():
    with pytest.raises(Rejected) as exc:
        normalize(b"%PDF-1.7\nthis is not a pdf", EDGE)
    assert exc.value.code == "invalid_pdf"
