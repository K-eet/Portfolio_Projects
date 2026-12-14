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
