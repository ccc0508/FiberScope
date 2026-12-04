"""Unit tests for backend/extraction_page_worker.py resource cleanup and retry logic."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import extraction_page_worker as worker


class _FakePilImage:
    def __init__(self, *, fail_save=False):
        self.fail_save = fail_save
        self.closed = False

    def save(self, path):
        Path(path).write_bytes(b'partial-png')
        if self.fail_save:
            raise OSError('disk full')

    def close(self):
        self.closed = True


class _FakeBitmap:
    def __init__(self, pil_image):
        self.pil_image = pil_image
        self.closed = False

    def to_pil(self):
        return self.pil_image

    def close(self):
        self.closed = True


class _FakePage:
    def __init__(self, width=600, height=800, *, bitmap=None):
        self._width = width
        self._height = height
        self._bitmap = bitmap
        self.closed = False

    def get_width(self):
        return self._width

    def get_height(self):
        return self._height

    def render(self, scale=1.5):
        return self._bitmap

    def close(self):
        self.closed = True


class _FakePdf:
    def __init__(self, pages):
        self._pages = pages
        self.closed = False

    def __len__(self):
        return len(self._pages)

    def __getitem__(self, index):
        return self._pages[index]

    def close(self):
        self.closed = True


def _install_fake_pdfium(monkeypatch, pdf):
    fake_module = SimpleNamespace(PdfDocument=lambda _path: pdf)
    monkeypatch.setitem(sys.modules, 'pypdfium2', fake_module)


def test_render_page_closes_handles_on_invalid_page(monkeypatch, tmp_path):
    pdf = _FakePdf([_FakePage()])
    _install_fake_pdfium(monkeypatch, pdf)
    with pytest.raises(ValueError, match='invalid_page'):
        worker.render_page(tmp_path / 'a.pdf', 2, tmp_path / 'out.png')
    assert pdf.closed is True


def test_render_page_closes_handles_on_unsupported_page_size(monkeypatch, tmp_path):
    page = _FakePage(width=4000, height=800)
    pdf = _FakePdf([page])
    _install_fake_pdfium(monkeypatch, pdf)
    with pytest.raises(ValueError, match='unsupported_page_size'):
        worker.render_page(tmp_path / 'a.pdf', 1, tmp_path / 'out.png')
    assert page.closed is True
    assert pdf.closed is True


def test_render_page_cleans_up_temp_file_and_handles_on_save_error(monkeypatch, tmp_path):
    pil = _FakePilImage(fail_save=True)
    bitmap = _FakeBitmap(pil)
    page = _FakePage(bitmap=bitmap)
    pdf = _FakePdf([page])
    _install_fake_pdfium(monkeypatch, pdf)
    output = tmp_path / 'out' / 'page-1.png'
    with pytest.raises(OSError, match='disk full'):
        worker.render_page(tmp_path / 'a.pdf', 1, output)
    assert pil.closed and bitmap.closed and page.closed and pdf.closed
    assert list(output.parent.glob('*.png')) == []


def test_replace_with_retry_recovers_from_transient_permission_error(monkeypatch, tmp_path):
    temp = tmp_path / 'temp.png'
    output = tmp_path / 'page-1.png'
    temp.write_bytes(b'\x89PNG-body')
    attempts = []
    real_replace = Path.replace

    def flaky_replace(self, target):
        attempts.append((self, target))
        if len(attempts) < 3:
            raise PermissionError('transient windows file lock')
        return real_replace(self, target)

    monkeypatch.setattr(Path, 'replace', flaky_replace)
    monkeypatch.setattr(worker, 'sleep', lambda _s: None)
    worker.replace_with_retry(temp, output, attempts=4, base_delay=0.001)
    assert len(attempts) == 3
    assert output.read_bytes() == b'\x89PNG-body'
    assert not temp.exists()


def test_render_page_handles_concurrent_output_on_permission_error_and_removes_temp(monkeypatch, tmp_path):
    pil = _FakePilImage(fail_save=False)
    bitmap = _FakeBitmap(pil)
    page = _FakePage(bitmap=bitmap)
    pdf = _FakePdf([page])
    _install_fake_pdfium(monkeypatch, pdf)
    output = tmp_path / 'page-1.png'
    output.write_bytes(b'\x89PNG-existing-concurrent-render')

    def locked_replace(self, target):
        raise PermissionError('target open by FileResponse')

    monkeypatch.setattr(Path, 'replace', locked_replace)
    worker.render_page(tmp_path / 'a.pdf', 1, output)
    assert pil.closed and bitmap.closed and page.closed and pdf.closed
    assert output.read_bytes() == b'\x89PNG-existing-concurrent-render'
    assert [p.name for p in tmp_path.glob('*.png')] == ['page-1.png']


def test_render_page_end_to_end_with_real_pypdfium2(tmp_path):
    import pypdfium2 as pdfium

    pdf_path = tmp_path / 'sample.pdf'
    doc = pdfium.PdfDocument.new()
    try:
        doc.new_page(200, 200)
        doc.save(str(pdf_path))
    finally:
        doc.close()
    output = tmp_path / 'rendered' / 'page-1.png'
    worker.render_page(pdf_path, 1, output)
    assert output.is_file() and output.read_bytes().startswith(b'\x89PNG')
    assert [p.name for p in output.parent.glob('*.png')] == ['page-1.png']
