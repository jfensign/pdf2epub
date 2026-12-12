"""Tests for the docling extraction worker and its supervisor (Task 8).

Unit tests stub ``subprocess.run`` or fake the docling modules, so they run on a
host without docling installed. The real conversion is an integration test that
only runs inside the extraction image (Task 16).
"""

import json
import subprocess
import sys
import types
from dataclasses import replace
from pathlib import Path

import pytest

from pdf2epub import worker
from pdf2epub.extract import Intermediate, WorkerError, WorkerTimeout, run_worker
from pdf2epub.models import Route

# --- supervisor: extract.run_worker -----------------------------------------


def test_run_worker_builds_cmd(tmp_path, cfg, monkeypatch):
    calls = {}

    def fake_run(cmd, timeout=None, **kw):
        calls["cmd"] = cmd
        calls["timeout"] = timeout
        out = Path(cmd[cmd.index("--out") + 1])
        (out / "images").mkdir(parents=True)
        (out / "document.html").write_text("<div/>")
        (out / "intermediate.json").write_text(
            '{"html":"document.html","images":"images","pages":1,"chars":10,'
            '"tables":0,"figures":0}'
        )
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    inter = run_worker(Path("/x/a.pdf"), Route.LAYOUT, True, cfg, tmp_path)
    assert "--force-ocr" in calls["cmd"] and calls["timeout"] == cfg.job_timeout_seconds
    assert inter.html_path.name == "document.html" and inter.meta["pages"] == 1


def test_run_worker_argv_and_out_dir(tmp_path, cfg, monkeypatch):
    calls = {}

    def fake_run(cmd, timeout=None, **kw):
        calls["cmd"] = cmd
        out = Path(cmd[cmd.index("--out") + 1])
        (out / "images").mkdir(parents=True, exist_ok=True)
        (out / "document.html").write_text("<p>x</p>")
        (out / "intermediate.json").write_text(
            '{"html":"document.html","images":"images","pages":2,"chars":1,'
            '"tables":0,"figures":0}'
        )
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    inter = run_worker(Path("/x/a.pdf"), Route.LAYOUT, False, cfg, tmp_path / "job1")
    cmd = calls["cmd"]
    assert cmd[:4] == [sys.executable, "-m", "pdf2epub.worker", "--pdf"]
    assert cmd[cmd.index("--route") + 1] == "layout"
    assert cmd[cmd.index("--device") + 1] == cfg.device
    assert "--force-ocr" not in cmd
    assert Path(cmd[cmd.index("--out") + 1]) == tmp_path / "job1" / "extract"
    assert inter.images_dir.name == "images"


def test_run_worker_passes_page_range(cfg, monkeypatch, tmp_path):
    calls = {}

    def fake_run(cmd, timeout=None, **kw):
        calls["cmd"] = cmd
        out = Path(cmd[cmd.index("--out") + 1])
        (out / "images").mkdir(parents=True, exist_ok=True)
        (out / "document.html").write_text("<p>ok</p>")
        (out / "intermediate.json").write_text('{"pages": 1, "chars": 10}')
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    run_worker(
        Path("/x/a.pdf"), Route.TEXT, False, cfg, tmp_path, page_range=(10, 25)
    )
    cmd = calls["cmd"]
    assert cmd[cmd.index("--start-page") + 1] == "10"
    assert cmd[cmd.index("--end-page") + 1] == "25"


def test_run_worker_omits_page_flags_by_default(cfg, monkeypatch, tmp_path):
    calls = {}

    def fake_run(cmd, timeout=None, **kw):
        calls["cmd"] = cmd
        out = Path(cmd[cmd.index("--out") + 1])
        (out / "images").mkdir(parents=True, exist_ok=True)
        (out / "document.html").write_text("<p>ok</p>")
        (out / "intermediate.json").write_text('{"pages": 1, "chars": 10}')
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    run_worker(Path("/x/a.pdf"), Route.TEXT, False, cfg, tmp_path)
    assert "--start-page" not in calls["cmd"] and "--end-page" not in calls["cmd"]


def test_run_worker_timeout(cfg, monkeypatch, tmp_path):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired(["x"], 1)

    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(WorkerTimeout):
        run_worker(Path("/x/a.pdf"), Route.TEXT, False, cfg, tmp_path)


def test_run_worker_error_reports_stderr_tail(cfg, monkeypatch, tmp_path):
    def fake_run(cmd, timeout=None, **kw):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="x" * 5000 + "OOM")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(WorkerError) as excinfo:
        run_worker(Path("/x/a.pdf"), Route.LAYOUT, False, cfg, tmp_path)
    message = str(excinfo.value)
    assert message.endswith("OOM")
    assert len(message.split(": ", 1)[1]) <= 2000  # only the stderr tail is carried


def test_run_worker_empty_output_is_error(cfg, monkeypatch, tmp_path):
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, timeout=None, **kw: subprocess.CompletedProcess(cmd, 0)
    )
    with pytest.raises(WorkerError):
        run_worker(Path("/x/a.pdf"), Route.TEXT, False, cfg, tmp_path)


def test_run_worker_carries_stderr_tail_on_success(cfg, monkeypatch, tmp_path):
    """Exit 0 with complaints (docling ``PARTIAL_SUCCESS``) must not be silence."""
    out = tmp_path / "extract"

    def fake_run(cmd, timeout=None, **kw):
        out.mkdir(parents=True, exist_ok=True)
        (out / "document.html").write_text("<p>ok</p>")
        (out / "intermediate.json").write_text('{"pages": 1, "chars": 10}')
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="y" * 5000 + "PARTIAL_SUCCESS")

    monkeypatch.setattr(subprocess, "run", fake_run)
    inter = run_worker(Path("/x/a.pdf"), Route.TEXT, False, cfg, tmp_path)
    assert inter.meta["warnings"].endswith("PARTIAL_SUCCESS")
    assert len(inter.meta["warnings"]) <= 2000  # same tail bound as the failure path


def test_run_worker_success_without_stderr_has_no_warnings(cfg, monkeypatch, tmp_path):
    out = tmp_path / "extract"

    def fake_run(cmd, timeout=None, **kw):
        out.mkdir(parents=True, exist_ok=True)
        (out / "document.html").write_text("<p>ok</p>")
        (out / "intermediate.json").write_text('{"pages": 1, "chars": 10}')
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="   ")

    monkeypatch.setattr(subprocess, "run", fake_run)
    inter = run_worker(Path("/x/a.pdf"), Route.TEXT, False, cfg, tmp_path)
    assert "warnings" not in inter.meta


# --- worker CLI: pdf2epub.worker.main ---------------------------------------


def _fake_extraction(monkeypatch, pages=3, chars=42, tables=1, figures=2):
    """Stand in for the docling call: write the artifacts the real worker leaves."""
    seen = {}

    def fake(pdf, route, force_ocr, device, out_dir, page_range=None):
        seen.update(
            pdf=pdf,
            route=route,
            force_ocr=force_ocr,
            device=device,
            out=out_dir,
            page_range=page_range,
        )
        (out_dir / "images").mkdir(parents=True, exist_ok=True)
        (out_dir / "document.html").write_text("<p>committee</p>")
        return Intermediate(
            html_path=out_dir / "document.html",
            images_dir=out_dir / "images",
            meta={"pages": pages, "chars": chars, "tables": tables, "figures": figures},
        )

    monkeypatch.setattr(worker, "run_extraction", fake)
    return seen


def test_worker_cli_writes_intermediate(tmp_path, monkeypatch):
    out = tmp_path / "extract"
    seen = _fake_extraction(monkeypatch)
    rc = worker.main(
        ["--pdf", "/x/a.pdf", "--route", "layout", "--device", "cpu", "--out", str(out)]
    )
    assert rc == 0
    assert seen["route"] is Route.LAYOUT and seen["force_ocr"] is False
    assert seen["out"] == out and out.is_dir()
    payload = json.loads((out / "intermediate.json").read_text())
    assert payload == {
        "html": "document.html",
        "images": "images",
        "pages": 3,
        "chars": 42,
        "tables": 1,
        "figures": 2,
    }
    assert list(payload) == ["html", "images", "pages", "chars", "tables", "figures"]


def test_worker_cli_accepts_scan_route_and_force_ocr(tmp_path, monkeypatch):
    seen = _fake_extraction(monkeypatch, tables=0)
    rc = worker.main(
        [
            "--pdf",
            "/x/a.pdf",
            "--route",
            "scan",
            "--force-ocr",
            "--device",
            "cuda",
            "--out",
            str(tmp_path / "extract"),
        ]
    )
    assert rc == 0
    assert seen["route"] is Route.SCAN and seen["force_ocr"] is True


def test_worker_cli_passes_page_range(tmp_path, monkeypatch):
    seen = _fake_extraction(monkeypatch)
    rc = worker.main(
        [
            "--pdf", "/x/a.pdf", "--route", "text", "--device", "cpu",
            "--start-page", "10", "--end-page", "25", "--out", str(tmp_path / "extract"),
        ]
    )
    assert rc == 0
    assert seen["page_range"] == (10, 25)


def test_worker_cli_default_page_range_is_none(tmp_path, monkeypatch):
    seen = _fake_extraction(monkeypatch)
    rc = worker.main(
        ["--pdf", "/x/a.pdf", "--route", "text", "--out", str(tmp_path / "extract")]
    )
    assert rc == 0
    assert seen["page_range"] is None


def test_worker_cli_rejects_unknown_route(tmp_path):
    with pytest.raises(SystemExit) as excinfo:
        worker.main(
            ["--pdf", "/x/a.pdf", "--route", "bogus", "--out", str(tmp_path / "extract")]
        )
    assert excinfo.value.code == 2


def test_worker_cli_failure_exits_1(tmp_path, monkeypatch, capsys):
    def boom(pdf, route, force_ocr, device, out_dir, page_range=None):
        raise RuntimeError("docling exploded")

    monkeypatch.setattr(worker, "run_extraction", boom)
    rc = worker.main(
        ["--pdf", "/x/a.pdf", "--route", "text", "--out", str(tmp_path / "extract")]
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert "Traceback" in err and "docling exploded" in err


# --- worker internals: import boundary, docling option mapping --------------


def test_worker_imports_without_docling():
    code = (
        "import sys; import pdf2epub.worker, pdf2epub.extract;"
        "assert 'docling' not in sys.modules, sys.modules['docling']"
    )
    src = Path(__file__).resolve().parents[1] / "src"
    done = subprocess.run(
        [sys.executable, "-c", code], check=False, env={"PYTHONPATH": str(src)}
    )
    assert done.returncode == 0


def test_resolve_device_falls_back_to_cpu(monkeypatch):
    monkeypatch.setitem(sys.modules, "torch", None)  # -> import torch raises ImportError
    assert worker.resolve_device(None) == "cpu"
    assert worker.resolve_device("auto") == "cpu"
    assert worker.resolve_device("cuda") == "cuda"  # an explicit choice is respected


def test_resolve_device_prefers_cuda_then_mps(monkeypatch):
    fake = types.ModuleType("torch")
    attrs = {
        "cuda": types.SimpleNamespace(is_available=lambda: False),
        "backends": types.SimpleNamespace(
            mps=types.SimpleNamespace(is_available=lambda: True)
        ),
    }
    for key, value in attrs.items():
        setattr(fake, key, value)
    monkeypatch.setitem(sys.modules, "torch", fake)
    assert worker.resolve_device("auto") == "mps"


def _install_fake_docling(monkeypatch, *, with_do_layout, with_picture_images=True):
    """Register just enough fake docling modules for ``worker.pipeline_options``."""

    class AcceleratorOptions:
        def __init__(self, device=None, **kw):
            self.device = device

    class PdfPipelineOptions:
        def __init__(self, **kw):
            self.__dict__.update(kw)
            self.accelerator_options = AcceleratorOptions(device="cpu")
            if with_do_layout:
                self.do_layout = True
            if with_picture_images:
                # docling >= 2.x: field exists and defaults to dropping bitmaps.
                self.generate_picture_images = False

    def module(name, **attrs):
        mod = types.ModuleType(name)
        for key, value in attrs.items():
            setattr(mod, key, value)
        return mod

    pipeline = module(
        "docling.datamodel.pipeline_options",
        PdfPipelineOptions=PdfPipelineOptions,
        AcceleratorOptions=AcceleratorOptions,  # older docling re-export
    )
    accel = module("docling.datamodel.accelerator_options", AcceleratorOptions=AcceleratorOptions)
    for name, mod in (
        ("docling", module("docling")),
        ("docling.datamodel", module("docling.datamodel")),
        ("docling.datamodel.pipeline_options", pipeline),
        ("docling.datamodel.accelerator_options", accel),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    return PdfPipelineOptions
    for name, mod in (
        ("docling", types.ModuleType("docling")),
        ("docling.datamodel", types.ModuleType("docling.datamodel")),
        ("docling.datamodel.pipeline_options", pipeline),
        ("docling.datamodel.accelerator_options", accel),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    return PdfPipelineOptions


@pytest.mark.parametrize(
    "route,force_ocr,do_ocr,do_tables",
    [
        (Route.TEXT, False, False, False),
        (Route.TEXT, True, True, False),
        (Route.LAYOUT, False, False, True),
        (Route.SCAN, False, True, False),
    ],
)
def test_pipeline_options_route_mapping(monkeypatch, route, force_ocr, do_ocr, do_tables):
    _install_fake_docling(monkeypatch, with_do_layout=False)
    opts = worker.pipeline_options(route, force_ocr, "cuda")
    assert (opts.do_ocr, opts.do_table_structure) == (do_ocr, do_tables)
    assert opts.accelerator_options.device == "cuda"


def test_pipeline_options_sets_do_layout_only_when_supported(monkeypatch):
    def layout_option(route):
        # ``do_layout`` only exists on newer docling, so the fake sets it
        # dynamically; read it through getattr to keep the checker off the fake.
        return getattr(worker.pipeline_options(route, False, "cpu"), "do_layout", None)

    _install_fake_docling(monkeypatch, with_do_layout=True)
    assert layout_option(Route.LAYOUT) is True
    assert layout_option(Route.TEXT) is False
    _install_fake_docling(monkeypatch, with_do_layout=False)
    assert layout_option(Route.LAYOUT) is None


def test_pipeline_options_enable_picture_images_when_supported(monkeypatch):
    _install_fake_docling(monkeypatch, with_do_layout=False)
    opts = worker.pipeline_options(Route.TEXT, False, "cpu")
    assert opts.generate_picture_images is True


def test_pipeline_options_skip_picture_images_when_unsupported(monkeypatch):
    _install_fake_docling(monkeypatch, with_do_layout=False, with_picture_images=False)
    opts = worker.pipeline_options(Route.TEXT, False, "cpu")
    assert not hasattr(opts, "generate_picture_images")


# --- worker internals: intermediate metadata and image fallback -------------


class _FakeDoc:
    """Stand-in for DoclingDocument: only the shapes ``worker`` reads."""

    def __init__(self, pages, tables, pictures, items=()):
        self.pages = pages
        self.tables = tables
        self.pictures = pictures
        self._items = list(items)

    def iterate_items(self, **kw):
        return list(self._items)


def test_intermediate_meta_counts():
    doc = _FakeDoc(pages={1: object(), 2: object()}, tables=[object()], pictures=[])
    meta = worker.intermediate_meta("<h1>a&amp;b</h1><p>cd</p><p>ef</p>", doc)
    assert meta == {"pages": 2, "chars": 9, "tables": 1, "figures": 0}


def test_intermediate_meta_accepts_docling_dict_shapes():
    meta = worker.intermediate_meta("<p>x</p>", _FakeDoc(pages={}, tables={}, pictures={}))
    assert meta["pages"] == 0 and meta["tables"] == 0 and meta["figures"] == 0


def test_write_images_fallback_writes_pngs(tmp_path, png_factory):
    class _Img:
        def __init__(self, path):
            self._path = path

        def save(self, target, **kw):
            from PIL import Image

            Image.open(self._path).save(target, **kw)

    class _Item:
        def __init__(self, path):
            self._path = path

        def get_image(self, doc=None):
            return _Img(self._path)

    png = tmp_path / "seed.png"
    png_factory(png, 40, 30)
    doc = _FakeDoc(pages={}, tables=[], pictures=[], items=[(_Item(png), 0), (object(), 0)])
    images_dir = tmp_path / "images"
    assert worker.write_images(doc, images_dir) == 1
    written = sorted(p.name for p in images_dir.iterdir())
    assert len(written) == 1 and written[0].endswith(".png")


@pytest.mark.integration
def test_real_extraction(make_text_pdf, cfg, tmp_path):  # docling installed, CPU
    pytest.importorskip("docling")
    pdf = make_text_pdf(tmp_path / "e.pdf", text="committee " * 40)
    inter = run_worker(pdf, Route.TEXT, False, replace(cfg, device="cpu"), tmp_path / "work")
    assert "committee" in inter.html_path.read_text()
    assert inter.meta["pages"] >= 1 and inter.meta["chars"] > 0
    assert inter.images_dir.is_dir()
