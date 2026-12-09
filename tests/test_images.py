"""Tests for raster optimization and inline data-URI externalization (Task 7)."""

import base64
import io

from PIL import Image
from pdf2epub.images import apply_manifest, externalize_data_uris, optimize_images


def test_downscale_and_recompress(tmp_path, png_factory, cfg):
    src_dir = tmp_path / "img"
    src_dir.mkdir()
    png_factory(src_dir / "big.png", 3000, 2000)
    manifest = optimize_images(src_dir, tmp_path / "out", cfg)
    assert manifest == {"big.png": "big.jpg"}
    im = Image.open(tmp_path / "out/big.jpg")
    assert max(im.size) == cfg.image_max_edge and im.format == "JPEG"


def test_table_crop_copied(tmp_path, png_factory, cfg):
    src_dir = tmp_path / "img"
    src_dir.mkdir()
    png_factory(src_dir / "tbl_tab.png", 400, 300)
    manifest = optimize_images(src_dir, tmp_path / "out", cfg)
    assert manifest == {"tbl_tab.png": "tbl_tab.png"}
    assert (tmp_path / "out/tbl_tab.png").read_bytes() == (
        src_dir / "tbl_tab.png"
    ).read_bytes()


def test_externalize_data_uris(tmp_path, png_factory):
    buf = io.BytesIO()
    Image.new("RGB", (10, 10), "red").save(buf, "PNG")
    uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    html = f'<div><p><img src="{uri}"/></p></div>'
    out, n = externalize_data_uris(html, tmp_path)
    assert n == 1 and "data:image" not in out and 'src="inline-00.png"' in out
    assert (tmp_path / "inline-00.png").exists()


def test_apply_manifest():
    html = '<div><p><img src="big.png"/><img src="keep.png"/></p></div>'
    out = apply_manifest(html, {"big.png": "big.jpg"})
    assert 'src="big.jpg"' in out and 'src="keep.png"' in out


# --- adjudicated behaviours beyond the brief's four tests -------------------


def test_keep_below_threshold_copied_unchanged(tmp_path, png_factory, cfg):
    """Spec 7.6: images already under keep_below_kb are copied, not transcoded."""
    src_dir = tmp_path / "img"
    src_dir.mkdir()
    png_factory(src_dir / "small.png", 50, 40)  # noise 50x40 ~ 6 KB < 100 KB
    assert (src_dir / "small.png").stat().st_size < 100 * 1024
    manifest = optimize_images(src_dir, tmp_path / "out", cfg)
    assert manifest == {"small.png": "small.png"}
    assert (tmp_path / "out/small.png").read_bytes() == (src_dir / "small.png").read_bytes()


def test_only_downscale_never_enlarges(tmp_path, png_factory, cfg):
    src_dir = tmp_path / "img"
    src_dir.mkdir()
    # Large enough in bytes to clear keep_below_kb, small enough in pixels.
    png_factory(src_dir / "mid.png", 700, 500)
    assert (src_dir / "mid.png").stat().st_size > 100 * 1024
    manifest = optimize_images(src_dir, tmp_path / "out", cfg)
    assert manifest == {"mid.png": "mid.jpg"}
    im = Image.open(tmp_path / "out/mid.jpg")
    assert im.size == (700, 500) and im.format == "JPEG"


def test_rgba_flattened_on_white(tmp_path, png_factory, cfg):
    src_dir = tmp_path / "img"
    src_dir.mkdir()
    png_factory(src_dir / "alpha.png", 2000, 1000, mode="RGBA")
    manifest = optimize_images(src_dir, tmp_path / "out", cfg)
    assert manifest == {"alpha.png": "alpha.jpg"}
    im = Image.open(tmp_path / "out/alpha.jpg")
    assert im.mode == "RGB" and max(im.size) == cfg.image_max_edge


def test_decompression_bomb_copied_unchanged(tmp_path, png_factory, cfg, monkeypatch):
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    src_dir = tmp_path / "img"
    src_dir.mkdir()
    png_factory(src_dir / "bomb.png", 400, 300)  # 120_000 px > 2 * 100 -> bomb error
    manifest = optimize_images(src_dir, tmp_path / "out", cfg)
    assert manifest == {"bomb.png": "bomb.png"}
    assert (tmp_path / "out/bomb.png").read_bytes() == (src_dir / "bomb.png").read_bytes()


def test_non_image_data_uri_src_dropped(tmp_path):
    html = (
        '<p><img src="data:font/woff2;base64,AAAA"/>'
        '<img src="data:image/svg+xml,%3Csvg/%3E"/></p>'
    )
    out, n = externalize_data_uris(html, tmp_path)
    assert n == 0 and "data:" not in out and "<img" in out


def test_externalize_multiple_uris_numbered(tmp_path):
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), "blue").save(buf, "PNG")
    uri = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    html = f'<p><img src="{uri}"/><img src="{uri}"/></p>'
    out, n = externalize_data_uris(html, tmp_path)
    assert n == 2
    assert 'src="inline-00.jpg"' in out and 'src="inline-01.jpg"' in out
    assert (tmp_path / "inline-00.jpg").exists() and (tmp_path / "inline-01.jpg").exists()
