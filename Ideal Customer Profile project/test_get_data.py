"""
test_get_data.py
Offline unit tests for live snapshot discovery, safe downloads, UTF-8 / strict
column-count filtering, and atomic manifest persistence.
"""

import csv
import io
import os
import zipfile

import pytest

import get_data
import manifest


SAMPLE_INDEX_HTML = """
<html><body>
  <h2>Company data as one file:</h2>
  <ul>
    <li><a href="BasicCompanyDataAsOneFile-2026-11-01.zip">Old (465Mb)</a></li>
    <li><a href="BasicCompanyDataAsOneFile-2026-12-13.zip">Latest (470Mb)</a></li>
  </ul>
  <ul>
    <li><a href="BasicCompanyData-2026-12-13-part1_7.zip">Part 1</a></li>
  </ul>
</body></html>
"""


def _make_register_zip(zip_path, header, rows):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    for row in rows:
        writer.writerow(row)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("BasicCompanyDataAsOneFile-2026-12-13.csv", buf.getvalue().encode("utf-8"))


# --- Snapshot discovery ----------------------------------------------------

def test_parse_latest_snapshot_html_picks_newest_date():
    ref = get_data.parse_latest_snapshot_html(SAMPLE_INDEX_HTML)
    assert ref.snapshot_date == "2026-12-13"
    assert ref.filename == "BasicCompanyDataAsOneFile-2026-12-13.zip"
    assert ref.url == "https://download.companieshouse.gov.uk/BasicCompanyDataAsOneFile-2026-12-13.zip"


def test_parse_latest_snapshot_html_raises_when_missing():
    with pytest.raises(ValueError, match="BasicCompanyDataAsOneFile"):
        get_data.parse_latest_snapshot_html("<html><body>No links here</body></html>")


def test_resolve_snapshot_specific_date():
    ref = get_data.resolve_snapshot("2026-12-13")
    assert ref.snapshot_date == "2026-12-13"
    assert ref.filename == "BasicCompanyDataAsOneFile-2026-12-13.zip"
    assert ref.url.endswith("BasicCompanyDataAsOneFile-2026-12-13.zip")


def test_resolve_snapshot_rejects_bad_date():
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        get_data.resolve_snapshot("13/12/2026")


# --- Atomic download & integrity checks ------------------------------------

class _FakeResponse:
    def __init__(self, payload, headers=None, status_code=200):
        self._payload = payload
        self.headers = headers or {}
        self.status_code = status_code

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size=1024):
        for start in range(0, len(self._payload), chunk_size):
            yield self._payload[start:start + chunk_size]


class _FakeSession:
    def __init__(self, response):
        self._response = response

    def get(self, url, stream=False, timeout=None):
        return self._response


def test_download_publishes_atomically_and_returns_sha256(tmp_path):
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as archive:
        archive.writestr("sample.csv", "a,b\n1,2\n")
    payload = zip_buf.getvalue()

    dest = tmp_path / "snapshot.zip"
    session = _FakeSession(
        _FakeResponse(payload, headers={"Content-Length": str(len(payload)), "ETag": '"abc-1"'})
    )
    info = get_data.download("https://example.test/snapshot.zip", str(dest), session=session)

    assert dest.exists()
    assert info.cached is False
    assert info.size_bytes == len(payload)
    assert info.etag == '"abc-1"'
    assert info.sha256 == get_data.sha256_file(str(dest))


def test_download_rejects_truncated_response_without_leaving_partial_file(tmp_path):
    dest = tmp_path / "snapshot.zip"
    session = _FakeSession(
        _FakeResponse(b"partial", headers={"Content-Length": "9999"})
    )
    with pytest.raises(IOError, match="Truncated download"):
        get_data.download("https://example.test/snapshot.zip", str(dest), session=session)

    assert not dest.exists()
    assert list(tmp_path.iterdir()) == []


# --- UTF-8 decoding & strict column-count filtering ------------------------

def test_filter_archive_preserves_utf8_and_skips_short_and_long_rows(tmp_path):
    # Include leading spaces on some header fields, matching Companies House CSVs.
    header = [f" {col}" if i % 3 == 0 else col for i, col in enumerate(get_data.WANTED_COLUMNS)]

    def make_row(name, status="Active", postcode="SW1A 1AA", sic="41100 - Development of building projects"):
        values = {col: "" for col in get_data.WANTED_COLUMNS}
        values["CompanyName"] = name
        values["CompanyNumber"] = "12345678"
        values["CompanyStatus"] = status
        values["RegAddress.PostCode"] = postcode
        values["SICCode.SicText_1"] = sic
        return [values[col] for col in get_data.WANTED_COLUMNS]

    valid_utf8 = make_row("DÔME CRÉATIVE ATTACHÉ LTD")
    wrong_city = make_row("MANCHESTER DEV LTD", postcode="M1 4BT")
    short_row = valid_utf8[:-2]                    # too few fields (would shift/pad in pandas)
    long_row = valid_utf8 + ["unexpected_extra"]   # too many fields

    zip_path = tmp_path / "register.zip"
    out_csv = tmp_path / "segment.csv"
    _make_register_zip(zip_path, header, [valid_utf8, wrong_city, short_row, long_row])

    stats = get_data.filter_archive(str(zip_path), str(out_csv))

    assert stats == {
        "companies_scanned": 2,
        "bad_rows_skipped": 2,
        "segment_companies": 1,
    }
    with open(out_csv, "r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1
    assert rows[0]["CompanyName"] == "DÔME CRÉATIVE ATTACHÉ LTD"


# --- Manifest round-trip ---------------------------------------------------

def test_manifest_save_and_load_round_trip(tmp_path):
    path = tmp_path / "outputs" / "manifest.json"
    data = manifest.build_manifest(
        snapshot_date="2026-12-13",
        source_file="BasicCompanyDataAsOneFile-2026-12-13.zip",
        source_url="https://download.companieshouse.gov.uk/BasicCompanyDataAsOneFile-2026-12-13.zip",
        source_sha256="deadbeef",
        source_etag='"etag-1"',
        source_size_bytes=493139254,
        refreshed_at="2026-12-14T04:15:00Z",
        counts={"companies_scanned": 5696486, "accounts_ranked": 137000},
    )
    manifest.save_manifest(data, str(path))
    loaded = manifest.load_manifest(str(path))
    assert loaded == data
    assert loaded["schema_version"] == manifest.SCHEMA_VERSION


def test_atomic_output_path_cleans_up_temp_file_on_error(tmp_path):
    target = tmp_path / "target.json"
    with pytest.raises(RuntimeError, match="boom"):
        with manifest.atomic_output_path(str(target)) as tmp_file:
            with open(tmp_file, "w", encoding="utf-8") as handle:
                handle.write("partial")
            raise RuntimeError("boom")
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


def test_pipeline_resolve_snapshot_date_uses_segment_meta(tmp_path):
    from datetime import date
    import pipeline

    meta_path = tmp_path / "segment_meta.json"
    manifest.save_manifest({"snapshot_date": "2026-12-13"}, str(meta_path))
    assert pipeline.resolve_snapshot_date(str(meta_path)) == date(2026, 12, 13)


def _make_corrupt_crc_zip_bytes():
    """Return ZIP bytes whose signature/central directory pass is_zipfile() but fail CRC."""
    buf = io.BytesIO()
    payload = (",".join(get_data.WANTED_COLUMNS) + "\n").encode("utf-8")
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("BasicCompanyDataAsOneFile-2026-12-13.csv", payload)
    raw = bytearray(buf.getvalue())
    idx = raw.index(b"CompanyName")
    raw[idx] ^= 0x01
    return bytes(raw)


def test_download_rejects_bad_crc_and_recovers_corrupt_cache(tmp_path):
    good_zip = tmp_path / "good.zip"
    _make_register_zip(good_zip, get_data.WANTED_COLUMNS, [])
    good_bytes = good_zip.read_bytes()
    corrupt_bytes = _make_corrupt_crc_zip_bytes()
    assert zipfile.is_zipfile(io.BytesIO(corrupt_bytes))

    dest = tmp_path / "cached.zip"
    dest.write_bytes(good_bytes)
    segment_csv = tmp_path / "segment.csv"
    segment_csv.write_text("prior-segment", encoding="utf-8")

    # 1. Downloading a corrupt-CRC archive must fail without overwriting the prior cache or segment.
    bad_session = _FakeSession(
        _FakeResponse(corrupt_bytes, headers={"Content-Length": str(len(corrupt_bytes))})
    )
    with pytest.raises(zipfile.BadZipFile):
        get_data.download(
            "https://example.test/corrupt.zip",
            str(dest),
            session=bad_session,
            force=True,
            max_attempts=1,
        )
    assert dest.read_bytes() == good_bytes
    assert segment_csv.read_text(encoding="utf-8") == "prior-segment"

    # 2. If an existing cached file has a bad CRC, download() must detect it and re-download.
    dest.write_bytes(corrupt_bytes)
    good_session = _FakeSession(
        _FakeResponse(good_bytes, headers={"Content-Length": str(len(good_bytes)), "ETag": '"ok"'})
    )
    info = get_data.download(
        "https://example.test/good.zip",
        str(dest),
        session=good_session,
        sleep=lambda _s: None,
    )
    assert info.cached is False
    assert dest.read_bytes() == good_bytes


class _FlakyStreamResponse:
    def __init__(self, chunks, *, fail_after_chunks=None, headers=None):
        self._chunks = chunks
        self._fail_after_chunks = fail_after_chunks
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size=1024):
        import requests

        for idx, chunk in enumerate(self._chunks):
            if self._fail_after_chunks is not None and idx == self._fail_after_chunks:
                raise requests.exceptions.ChunkedEncodingError("connection dropped mid-body")
            yield chunk


class _SequencedSession:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0

    def get(self, url, **kwargs):
        self.calls += 1
        return self._responses.pop(0)


def test_download_retries_mid_body_drop_and_succeeds(tmp_path):
    good_zip = tmp_path / "good.zip"
    _make_register_zip(good_zip, get_data.WANTED_COLUMNS, [])
    good_bytes = good_zip.read_bytes()
    half = len(good_bytes) // 2

    session = _SequencedSession([
        _FlakyStreamResponse(
            [good_bytes[:half], good_bytes[half:]],
            fail_after_chunks=1,
            headers={"Content-Length": str(len(good_bytes))},
        ),
        _FlakyStreamResponse(
            [good_bytes[:half], good_bytes[half:]],
            headers={"Content-Length": str(len(good_bytes)), "ETag": '"retry-ok"'},
        ),
    ])
    sleeps = []
    dest = tmp_path / "out.zip"
    info = get_data.download(
        "https://example.test/register.zip",
        str(dest),
        session=session,
        max_attempts=3,
        backoff_seconds=0.5,
        sleep=sleeps.append,
    )
    assert session.calls == 2
    assert sleeps == [0.5]
    assert info.etag == '"retry-ok"'
    assert dest.read_bytes() == good_bytes


def test_download_raises_when_retry_budget_exhausted_leaving_cache_intact(tmp_path):
    import requests

    prior_zip = tmp_path / "prior.zip"
    _make_register_zip(prior_zip, get_data.WANTED_COLUMNS, [])
    prior_bytes = prior_zip.read_bytes()

    session = _SequencedSession([
        _FlakyStreamResponse([b"part"], fail_after_chunks=0),
        _FlakyStreamResponse([b"part"], fail_after_chunks=0),
    ])
    sleeps = []
    with pytest.raises(requests.exceptions.ChunkedEncodingError):
        get_data.download(
            "https://example.test/register.zip",
            str(prior_zip),
            session=session,
            force=True,
            max_attempts=2,
            backoff_seconds=0.25,
            sleep=sleeps.append,
        )
    assert session.calls == 2
    assert sleeps == [0.25]
    assert prior_zip.read_bytes() == prior_bytes


def test_filter_archive_rejects_invalid_utf8_leaving_prior_outputs_intact(tmp_path):
    zip_path = tmp_path / "bad_utf8.zip"
    header_bytes = (",".join(get_data.WANTED_COLUMNS) + "\n").encode("utf-8")
    bad_row_bytes = (
        b"BAD\xffNAME LTD,12345678,1 Rd,LONDON,SW1A 1AA,LTD,Active,"
        b"01/01/2020,01/01/2027,01/01/2026,FULL,01/01/2027,0,0,"
        b"41100 - Development of building projects,,,\n"
    )
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("BasicCompanyDataAsOneFile-2026-12-13.csv", header_bytes + bad_row_bytes)

    out_csv = tmp_path / "segment.csv"
    out_csv.write_text("prior-segment", encoding="utf-8")
    meta_path = tmp_path / "segment_meta.json"
    meta_path.write_text('{"snapshot_date": "2026-11-01"}', encoding="utf-8")

    with pytest.raises(UnicodeDecodeError):
        get_data.filter_archive(str(zip_path), str(out_csv))

    assert out_csv.read_text(encoding="utf-8") == "prior-segment"
    assert meta_path.read_text(encoding="utf-8") == '{"snapshot_date": "2026-11-01"}'


def test_download_recovers_from_corrupt_deflated_cache_zlib_error(tmp_path):
    import zlib

    # Create a real ZIP_DEFLATED archive and corrupt a byte in its compressed
    # body so central-directory parsing succeeds but streaming raises zlib.error.
    dest = tmp_path / "register.zip"
    payload_rows = [
        [f"DEV {i} LTD", f"1000{i:04d}"] + [""] * (len(get_data.WANTED_COLUMNS) - 2)
        for i in range(200)
    ]
    _make_register_zip(dest, get_data.WANTED_COLUMNS, payload_rows)
    good_bytes = dest.read_bytes()

    with zipfile.ZipFile(dest) as zf:
        info = zf.infolist()[0]
        header_len = 30 + len(info.filename.encode("utf-8")) + len(info.extra)
        data_offset = info.header_offset + header_len
        comp_size = info.compress_size

    corrupt = bytearray(good_bytes)
    # Flip bytes inside the deflate stream to trigger zlib.error (invalid block type).
    corrupt[data_offset] ^= 0xFF
    corrupt[data_offset + min(1, comp_size - 1)] ^= 0xFF
    dest.write_bytes(bytes(corrupt))

    with pytest.raises(zlib.error):
        get_data.validate_zip_archive(str(dest))

    session = _SequencedSession([
        _FlakyStreamResponse(
            [good_bytes],
            headers={"Content-Length": str(len(good_bytes)), "ETag": '"fresh-after-zlib"'},
        ),
    ])
    dl = get_data.download(
        "https://example.test/register.zip",
        str(dest),
        session=session,
        force=False,
    )
    assert dl.cached is False
    assert session.calls == 1
    assert dest.read_bytes() == good_bytes
    get_data.validate_zip_archive(str(dest))
