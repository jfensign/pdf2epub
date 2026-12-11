"""CLI tests: argument parsing, convert exit codes, and serve wiring.

The pipeline and the service loop are tested where they live; these tests pin
only the CLI contract from the plan: ``convert SRC [-o OUT]`` and ``serve``,
exit codes, and that ``serve`` goes through ``Service.startup``/``run_forever``
without blocking the test.
"""

import pytest

from pdf2epub import cli
from pdf2epub.cli import build_parser
from pdf2epub.pipeline import ConvertResult


def test_parser_convert():
    ns = build_parser().parse_args(["convert", "/x/a.pdf", "-o", "/y/a.epub"])
    assert ns.cmd == "convert" and ns.src == "/x/a.pdf" and ns.out == "/y/a.epub"


def test_parser_convert_out_optional():
    ns = build_parser().parse_args(["convert", "/x/a.pdf"])
    assert ns.cmd == "convert" and ns.out is None


def test_parser_serve_and_version():
    assert build_parser().parse_args(["serve"]).cmd == "serve"
    with pytest.raises(SystemExit) as excinfo:
        build_parser().parse_args(["--version"])
    assert excinfo.value.code == 0


def test_convert_invokes_pipeline(tmp_path, monkeypatch, cfg_env):
    src = tmp_path / "a.pdf"
    src.write_bytes(b"%PDF fake")
    monkeypatch.setattr(
        cli, "convert_file", lambda s, c, page_range=None: ConvertResult(True, tmp_path / "a.epub", [], None)
    )
    (tmp_path / "a.epub").write_bytes(b"EPUB")
    assert cli.main(["convert", str(src), "-o", str(tmp_path / "out.epub")]) == 0
    assert (tmp_path / "out.epub").read_bytes() == b"EPUB"


def test_convert_without_out_publishes_to_library(tmp_path, monkeypatch, cfg_env):
    src = tmp_path / "a.pdf"
    src.write_bytes(b"%PDF fake")
    published = cfg_env / "library" / "a-abc.epub"
    published.parent.mkdir(parents=True, exist_ok=True)
    published.write_bytes(b"EPUB")
    monkeypatch.setattr(cli, "convert_file", lambda s, c, page_range=None: ConvertResult(True, published, [], None))
    assert cli.main(["convert", str(src)]) == 0


def test_convert_failure_exit_1(tmp_path, monkeypatch, cfg_env):
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    monkeypatch.setattr(
        cli, "convert_file", lambda s, c, page_range=None: ConvertResult(False, None, [], None)
    )
    assert cli.main(["convert", str(src)]) == 1


def test_serve_starts_service_without_blocking(tmp_path, monkeypatch, cfg_env):
    calls = []

    class FakeService:
        def __init__(self, cfg, queue):
            calls.append(("init", cfg, queue))

        def startup(self):
            calls.append(("startup",))

        def run_forever(self, poll_seconds=1.0):
            calls.append(("run_forever", poll_seconds))

    monkeypatch.setattr(cli, "Service", FakeService)
    assert cli.main(["serve"]) == 0
    assert [c[0] for c in calls] == ["init", "run_forever"]
    assert calls[-1][1] > 0  # a real poll interval, not None


def test_serve_keyboard_interrupt_exit_130(tmp_path, monkeypatch, cfg_env):
    class FakeService:
        def __init__(self, cfg, queue):
            pass

        def run_forever(self, poll_seconds=1.0):
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, "Service", FakeService)
    assert cli.main(["serve"]) == 130


def test_convert_directory_is_failsoft(tmp_path, monkeypatch, capsys):
    for n in ("b.pdf", "a.pdf", "notes.txt"):
        (tmp_path / n).write_bytes(b"%PDF-1.4 fake")
    calls = []
    def fake(src, cfg, page_range=None):
        calls.append(src.name)
        return ConvertResult(ok=src.name != "b.pdf", epub=None, reports=[], quarantine=None)
    monkeypatch.setattr(cli, "convert_file", fake)
    rc = cli.main(["convert", str(tmp_path)])
    assert rc == 1                       # b.pdf failed
    assert calls == ["a.pdf", "b.pdf"]   # sorted, non-recursive, .txt ignored
    assert "1 ok, 1 failed" in capsys.readouterr().out


def test_convert_directory_rejects_out(tmp_path):
    out = tmp_path / "out" / "x.epub"
    assert cli.main(["convert", str(tmp_path), "-o", str(out)]) == 2
    assert not out.exists()  # rejected before any write


def test_convert_empty_directory(tmp_path, capsys):
    assert cli.main(["convert", str(tmp_path)]) == 2  # nothing to do
