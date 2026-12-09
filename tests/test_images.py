"""Tests for raster optimization and inline data-URI externalization (Task 7)."""

import base64
import io
import os

import pytest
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


# --- review round 1 regressions (F1-F5) --------------------------------------


def test_under_threshold_but_over_pixel_cap_is_downscaled(tmp_path, cfg):
    """F1: a sparse 4000x3000 PNG under 100 KB must still hit the 1600 cap."""
    src_dir = tmp_path / "img"
    src_dir.mkdir()
    p = src_dir / "sparse.png"
    Image.new("RGB", (4000, 3000), "white").save(p, "PNG", compress_level=9)
    assert p.stat().st_size < 100 * 1024
    manifest = optimize_images(src_dir, tmp_path / "out", cfg)
    assert manifest == {"sparse.png": "sparse.jpg"}
    im = Image.open(tmp_path / "out/sparse.jpg")
    assert max(im.size) == cfg.image_max_edge


@pytest.mark.parametrize(
    "name", ["tbl_tab.png", "t_tab_3.png", "img_tab.png.png", "PAGE_TAB.PNG"]
)
def test_tab_glob_copied_verbatim(tmp_path, png_factory, cfg, name):
    """F2: binding glob ``_tab*.png`` on the basename, case-insensitive."""
    src_dir = tmp_path / "img"
    src_dir.mkdir()
    png_factory(src_dir / name, 400, 300)
    manifest = optimize_images(src_dir, tmp_path / "out", cfg)
    assert manifest == {name: name}
    assert (tmp_path / "out" / name).read_bytes() == (src_dir / name).read_bytes()


def test_tab_like_name_not_matched_is_transcoded(tmp_path, png_factory, cfg):
    src_dir = tmp_path / "img"
    src_dir.mkdir()
    png_factory(src_dir / "tab_mid.png", 400, 300)  # no ``_tab`` substring
    manifest = optimize_images(src_dir, tmp_path / "out", cfg)
    assert manifest == {"tab_mid.png": "tab_mid.jpg"}


def test_stem_collision_deduplicated(tmp_path, png_factory, cfg):
    """F3: z.png + z.jpg must not silently clobber each other's z.jpg output."""
    src_dir = tmp_path / "img"
    src_dir.mkdir()
    png_factory(src_dir / "z.png", 400, 300)
    Image.frombytes("RGB", (400, 300), os.urandom(400 * 300 * 3)).save(
        src_dir / "z.jpg", "JPEG", quality=95
    )
    assert (src_dir / "z.jpg").stat().st_size > 100 * 1024
    out = tmp_path / "out"
    manifest = optimize_images(src_dir, out, cfg)
    assert sorted(p.name for p in out.iterdir()) == ["z-1.jpg", "z.jpg"]
    # z.jpg sorts first: it wins the plain name, z.png gets the -1 suffix.
    assert manifest == {"z.jpg": "z.jpg", "z.png": "z-1.jpg"}
    for new in manifest.values():
        assert (out / new).exists()
    assert (out / "z.jpg").read_bytes() != (out / "z-1.jpg").read_bytes()


def test_externalize_counter_continues_across_calls(tmp_path):
    """F4: a second call into the same dir must not overwrite inline-00."""
    buf = io.BytesIO()
    Image.new("RGB", (10, 10), "red").save(buf, "PNG")
    uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    html = f'<p><img src="{uri}"/></p>'
    out = tmp_path / "img"
    html1, n1 = externalize_data_uris(html, out)
    html2, n2 = externalize_data_uris(html, out)
    assert (n1, n2) == (1, 1)
    assert 'src="inline-00.png"' in html1 and 'src="inline-01.png"' in html2
    assert (out / "inline-00.png").exists() and (out / "inline-01.png").exists()


def test_valid_base64_non_image_dropped(tmp_path):
    """F5: valid base64 that is not an image must not produce a fake inline file."""
    payload = base64.b64encode(b"hello, definitely not image bytes").decode()
    html = f'<p><img src="data:image/png;base64,{payload}"/></p>'
    out, n = externalize_data_uris(html, tmp_path)
    assert n == 0 and "data:" not in out and "<img" in out
    assert list(tmp_path.glob("inline-*")) == []


def test_gif_and_webp_still_externalize(tmp_path):
    """F5 must not break mixed-format passthrough (reviewer-verified case)."""
    gif_buf, webp_buf = io.BytesIO(), io.BytesIO()
    Image.new("RGB", (6, 6), "green").save(gif_buf, "GIF")
    Image.new("RGB", (6, 6), "green").save(webp_buf, "WEBP")
    gif_uri = "data:image/gif;base64," + base64.b64encode(gif_buf.getvalue()).decode()
    webp_uri = "data:image/webp;base64," + base64.b64encode(webp_buf.getvalue()).decode()
    html = f'<p><img src="{gif_uri}"/><img src="{webp_uri}"/></p>'
    out, n = externalize_data_uris(html, tmp_path)
    assert n == 2
    assert 'src="inline-00.gif"' in out and 'src="inline-01.webp"' in out
    assert (tmp_path / "inline-00.gif").read_bytes() == gif_buf.getvalue()
    assert (tmp_path / "inline-01.webp").read_bytes() == webp_buf.getvalue()
