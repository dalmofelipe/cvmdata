"""Testes unitários do downloader (Phase 1)."""

from __future__ import annotations

import httpx
import pytest

from cvmdata.ingestion.downloader import (
    _should_extract,
    _stream_get,
    download_info_cad,
    download_zip,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "filename, expected",
    [
        ("itr_cia_aberta_BPA_con_2024.csv", True),
        ("dfp_cia_aberta_DMPL_ind_2021.csv", False),
        ("itr_cia_aberta_DRE_con_2022.csv", True),
        ("itr_cia_aberta_DFC_MD_con_2024.csv", False),
        ("itr_cia_aberta_composicao_capital_2024.csv", True),
        ("itr_cia_aberta_parecer_2024.csv", False),
        ("itr_cia_aberta_2024.csv", False),
        ("README.txt", False),
    ],
)
def test_should_extract(filename: str, expected: bool):
    assert _should_extract(filename) == expected


def test_extract_zip_creates_csvs(tmp_path):
    """extract_zip deve extrair CSVs do catálogo, ignorando os demais."""
    import zipfile

    from cvmdata.ingestion.downloader import extract_zip

    zip_path = tmp_path / "test.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("itr_cia_aberta_BPA_con_2024.csv", "col1\nval1")
        zf.writestr("itr_cia_aberta_composicao_capital_2024.csv", "col1\nval1")
        zf.writestr("itr_cia_aberta_parecer_2024.csv", "col1\nval1")
        zf.writestr("itr_cia_aberta_2024.csv", "col1\nval1")

    dest = tmp_path / "out"
    extracted = extract_zip(zip_path, dest)

    assert len(extracted) == 2
    assert extracted[0].name == "itr_cia_aberta_BPA_con_2024.csv"
    assert extracted[1].name == "itr_cia_aberta_composicao_capital_2024.csv"


def test_download_zip_skips_existing_file_without_force(tmp_path, monkeypatch):
    dest = tmp_path / "data.zip"
    dest.write_bytes(b"old")

    def fail_stream(*args, **kwargs):
        raise AssertionError("download should be skipped")

    monkeypatch.setattr("cvmdata.ingestion.downloader.httpx.stream", fail_stream)

    assert download_zip("https://example.test/data.zip", dest) == dest
    assert dest.read_bytes() == b"old"


def test_stream_get_retries_with_default_transport_after_ipv4_connect_error(monkeypatch):
    transports = []
    response = _FakeResponse([])
    response.closed = False

    class _FakeTransport:
        def __init__(self, local_address=None):
            self.local_address = local_address
            transports.append(local_address)

    class _FakeClient:
        def __init__(self, transport, **kwargs):
            self.transport = transport

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def build_request(self, method, url):
            return httpx.Request(method, url)

        def send(self, request, *, stream):
            if self.transport.local_address == "0.0.0.0":
                raise httpx.ConnectError("IPv4 unavailable", request=request)
            return response

    monkeypatch.setattr("cvmdata.ingestion.downloader.httpx.HTTPTransport", _FakeTransport)
    monkeypatch.setattr("cvmdata.ingestion.downloader.httpx.Client", _FakeClient)

    with _stream_get("https://example.test/archive.zip") as streamed:
        assert streamed is response

    assert transports == ["0.0.0.0", None]
    assert response.closed


class _FakeResponse:
    def __init__(self, chunks: list[bytes], error: Exception | None = None):
        self.chunks = chunks
        self.error = error
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def raise_for_status(self):
        if self.error:
            raise self.error

    def iter_bytes(self, chunk_size: int):
        yield from self.chunks

    def close(self):
        self.closed = True


def test_download_info_cad_removes_tmp_after_failure(tmp_path, monkeypatch):
    meta = tmp_path / "meta_cad_cia_aberta.txt"
    meta.write_text("previous", encoding="utf-8")
    calls = 0

    def stream(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return _FakeResponse([b"new"])
        return _FakeResponse([b"partial"], RuntimeError("network failure"))

    monkeypatch.setattr("cvmdata.ingestion.downloader._stream_get", stream)

    with pytest.raises(RuntimeError, match="network failure"):
        download_info_cad("meta-url", "csv-url", tmp_path, force=True)

    assert meta.read_text(encoding="utf-8") == "new"
    assert not (tmp_path / "cad_cia_aberta.csv.tmp").exists()
    assert not (tmp_path / "meta_cad_cia_aberta.txt.tmp").exists()
