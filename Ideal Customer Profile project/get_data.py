"""
get_data.py
Discover, download and filter a Companies House bulk snapshot to the segment.

The source file is ~470MB zipped and ~2GB as CSV across ~5.7 million companies,
which is too large to commit and too slow to re-read on every iteration. This
script discovers the latest archive from the official Companies House index
page (or fetches a specific --snapshot YYYY-MM-DD), streams the CSV as UTF-8
with strict column-count validation, and atomically writes data/segment.csv.

Re-run this only when refreshing the snapshot or changing the segment
definition in config.py (SIC codes or geography). Changing the *weights* does
not require a re-run: the filter and the score are separate steps on purpose.

Usage:
    python get_data.py --latest
    python get_data.py --snapshot 2026-12-13
"""

import argparse
import csv
from dataclasses import dataclass
from datetime import date
import hashlib
import io
import os
import re
import time
from urllib.parse import urljoin
import zipfile
import zlib

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import config
from manifest import atomic_output_path, build_manifest, save_manifest
from scoring import parse_sic_code

SIC_COLUMNS = ("SICCode.SicText_1", "SICCode.SicText_2",
               "SICCode.SicText_3", "SICCode.SicText_4")

# Read only the fields used for selection, scoring or export.
WANTED_COLUMNS = [
    "CompanyName",
    "CompanyNumber",
    "RegAddress.AddressLine1",
    "RegAddress.PostTown",
    "RegAddress.PostCode",
    "CompanyStatus",
    "IncorporationDate",
    "Accounts.NextDueDate",
    "Accounts.AccountCategory",
    "ConfStmtNextDueDate",
    "Mortgages.NumMortCharges",
    "Mortgages.NumMortOutstanding",
    *SIC_COLUMNS,
]

POSTCODE_PATTERN = re.compile(
    r"(?=(?P<area>[A-Z]{1,3})[0-9])"
    r"(?:GIR0AA|[A-PR-UWYZ](?:[0-9][0-9A-HJKPSTUW]?|[A-HK-Y][0-9][0-9ABEHMNPRVWXY]?)"
    r"[0-9][ABD-HJLNP-UW-Z]{2})"
)
PROGRESS_EVERY_ROWS = 500_000
DOWNLOAD_BLOCK_SIZE = 1 << 20
SNAPSHOT_LINK_RE = re.compile(
    r'href=["\']([^"\']*BasicCompanyDataAsOneFile-(\d{4}-\d{2}-\d{2})\.zip)["\']',
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SnapshotRef:
    snapshot_date: str
    filename: str
    url: str


@dataclass(frozen=True)
class DownloadInfo:
    path: str
    sha256: str
    size_bytes: int
    etag: str | None
    cached: bool


def build_http_session():
    """Return a requests Session configured with retries for transient failures."""
    retry = Retry(
        total=4,
        connect=4,
        read=4,
        status=4,
        backoff_factor=1.0,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "HEAD"}),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session = requests.Session()
    session.headers.update({"User-Agent": "icp-ranking-rebuild/1.0"})
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def parse_latest_snapshot_html(html, base_url=config.COMPANIES_HOUSE_BASE_URL):
    """Extract the newest BasicCompanyDataAsOneFile link from the index HTML."""
    matches = SNAPSHOT_LINK_RE.findall(html)
    if not matches:
        raise ValueError(
            "Could not find a BasicCompanyDataAsOneFile-YYYY-MM-DD.zip link "
            "on the Companies House index page."
        )
    href, snapshot_date = max(matches, key=lambda pair: pair[1])
    url = urljoin(base_url, href)
    filename = os.path.basename(url)
    return SnapshotRef(snapshot_date=snapshot_date, filename=filename, url=url)


def discover_latest_snapshot(index_url=config.COMPANIES_HOUSE_INDEX_URL, session=None):
    """Fetch the official Companies House index page and return the latest ZIP."""
    http = session or build_http_session()
    response = http.get(index_url, timeout=(15, 60))
    response.raise_for_status()
    return parse_latest_snapshot_html(response.text, base_url=index_url)


def resolve_snapshot(snapshot_date=None, index_url=config.COMPANIES_HOUSE_INDEX_URL, session=None):
    """Resolve either the latest published snapshot or a specific YYYY-MM-DD date."""
    if snapshot_date is None:
        return discover_latest_snapshot(index_url=index_url, session=session)
    try:
        parsed = date.fromisoformat(snapshot_date)
    except ValueError as exc:
        raise ValueError(
            f"Invalid snapshot date {snapshot_date!r}; expected YYYY-MM-DD."
        ) from exc
    iso = parsed.isoformat()
    filename = config.BULK_FILENAME_TEMPLATE.format(snapshot_date=iso)
    return SnapshotRef(snapshot_date=iso, filename=filename, url=config.bulk_url_for(iso))


def head_snapshot(url, session=None):
    """Issue a HEAD request so callers can check ETag / size before downloading."""
    http = session or build_http_session()
    response = http.head(url, timeout=(15, 30), allow_redirects=True)
    response.raise_for_status()
    content_length = response.headers.get("Content-Length")
    return {
        "etag": response.headers.get("ETag"),
        "content_length": int(content_length) if content_length and content_length.isdigit() else None,
        "last_modified": response.headers.get("Last-Modified"),
    }


def sha256_file(path):
    """Compute the SHA-256 hex digest of a file without loading it into memory."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(DOWNLOAD_BLOCK_SIZE)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


ARCHIVE_CORRUPTION_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, OSError)


def validate_zip_archive(path):
    """Verify that `path` is a readable ZIP containing a non-empty CSV with a valid CRC."""
    with zipfile.ZipFile(path) as archive:
        csv_names = [n for n in archive.namelist() if n.lower().endswith(".csv")]
        if not csv_names:
            raise zipfile.BadZipFile(f"No CSV file found inside {path}.")
        csv_name = csv_names[0]
        total_bytes = 0
        with archive.open(csv_name) as member:
            while True:
                block = member.read(DOWNLOAD_BLOCK_SIZE)
                if not block:
                    break
                total_bytes += len(block)
        if total_bytes == 0:
            raise zipfile.BadZipFile(f"{csv_name} inside {path} is empty.")


def _stream_download_once(http, url, tmp_path):
    """Stream `url` into `tmp_path`, returning (sha256_fingerprint, written_bytes, etag)."""
    digest = hashlib.sha256()
    written = 0
    etag = None

    with http.get(url, stream=True, timeout=(15, 120)) as response:
        response.raise_for_status()
        etag = response.headers.get("ETag")
        expected_length = response.headers.get("Content-Length")
        expected_bytes = (
            int(expected_length)
            if expected_length and expected_length.isdigit()
            else None
        )

        with open(tmp_path, "wb") as handle:
            for block in response.iter_content(chunk_size=DOWNLOAD_BLOCK_SIZE):
                if not block:
                    continue
                handle.write(block)
                digest.update(block)
                written += len(block)
                if written % (50 << 20) < DOWNLOAD_BLOCK_SIZE:
                    print(f"  {written / 1e6:,.0f} MB")

    if expected_bytes is not None and written != expected_bytes:
        raise IOError(
            f"Truncated download for {url}: got {written:,} bytes, "
            f"expected {expected_bytes:,}."
        )
    validate_zip_archive(tmp_path)
    return digest.hexdigest(), written, etag


def download(
    url,
    destination,
    session=None,
    force=False,
    max_attempts=4,
    backoff_seconds=1.0,
    sleep=time.sleep,
):
    """Stream the snapshot atomically to `destination`, validating the CSV member CRC.

    Computes a local SHA-256 fingerprint of the downloaded archive (Companies House
    does not publish an independent checksum) and retries transient mid-body drops
    with a fresh temporary file per attempt so prior cache entries stay intact.
    """
    if not force and os.path.exists(destination):
        try:
            validate_zip_archive(destination)
        except ARCHIVE_CORRUPTION_ERRORS as exc:
            print(f"Cached {destination} failed integrity check ({exc}) — re-downloading.")
        else:
            size_bytes = os.path.getsize(destination)
            print(f"Using cached {destination} ({size_bytes / 1e6:,.0f} MB)")
            return DownloadInfo(
                path=destination,
                sha256=sha256_file(destination),
                size_bytes=size_bytes,
                etag=None,
                cached=True,
            )

    http = session or build_http_session()
    print(f"Downloading {url}")
    print("~470 MB — this takes under a minute on a fast connection.")

    for attempt in range(1, max_attempts + 1):
        try:
            with atomic_output_path(destination) as tmp_path:
                fingerprint, written, etag = _stream_download_once(http, url, tmp_path)
            break
        except (requests.RequestException, IOError) as exc:
            if attempt >= max_attempts:
                raise
            delay = backoff_seconds * (2 ** (attempt - 1))
            print(
                f"Download attempt {attempt}/{max_attempts} failed ({exc}); "
                f"retrying in {delay:.1f}s..."
            )
            sleep(delay)

    print(f"Wrote {destination} ({written / 1e6:,.0f} MB, sha256={fingerprint[:12]}...)")
    return DownloadInfo(
        path=destination,
        sha256=fingerprint,
        size_bytes=written,
        etag=etag,
        cached=False,
    )


def postcode_area(postcode):
    """The letter prefix of a UK postcode: 'SW1A 1AA' -> 'SW'.

    Ignores spacing and common punctuation before checking the postcode's
    shape, not whether it exists. Returns '' for blanks and malformed values.
    """
    normalized = re.sub(r"[\s.,]+", "", str(postcode).upper())
    match = POSTCODE_PATTERN.fullmatch(normalized)
    return match["area"] if match else ""


def _is_eligible_fields(status, postcode, sic_values):
    """Single source of truth for the three segment membership gates."""
    if str(status).strip() != "Active":
        return False

    if postcode_area(postcode) not in config.LONDON_POSTCODE_AREAS:
        return False

    return any(parse_sic_code(value) in config.SIC_RELEVANCE for value in sic_values)


def is_in_segment(row):
    """Does this company belong in the target segment at all?

    Require Active register status (not verified trading), a London
    registration postcode, and at least one relevant SIC in any slot.
    """
    return _is_eligible_fields(
        row["CompanyStatus"],
        row["RegAddress.PostCode"],
        (row[column] for column in SIC_COLUMNS),
    )


def filter_archive(zip_path, output_csv=config.SEGMENT_CSV):
    """Stream the CSV inside `zip_path` as UTF-8, validate column counts, and publish `output_csv`.

    Reading with csv.reader and checking `len(row) == len(header)` rejects both
    over-long and truncated/continuation rows rather than silently shifting
    fields, and UTF-8 decoding avoids the mojibake produced by latin-1.
    """
    companies_scanned = 0
    bad_rows_skipped = 0
    kept = 0

    with zipfile.ZipFile(zip_path) as archive:
        csv_names = [n for n in archive.namelist() if n.lower().endswith(".csv")]
        if not csv_names:
            raise ValueError(f"No CSV file found inside {zip_path}.")
        csv_name = csv_names[0]
        print(f"Streaming {csv_name} ...")

        with archive.open(csv_name) as raw_handle:
            text_handle = io.TextIOWrapper(
                raw_handle, encoding="utf-8-sig", errors="strict", newline=""
            )
            reader = csv.reader(text_handle)
            try:
                raw_header = next(reader)
            except StopIteration as exc:
                raise ValueError(f"{csv_name} inside {zip_path} is empty.") from exc

            # Several header fields carry a leading space in the published file.
            header = [col.strip() for col in raw_header]
            expected_cols = len(header)
            col_index = {name: idx for idx, name in enumerate(header)}

            missing = [col for col in WANTED_COLUMNS if col not in col_index]
            if missing:
                raise ValueError(
                    f"Companies House CSV is missing expected columns: {missing}"
                )

            wanted_indices = [col_index[col] for col in WANTED_COLUMNS]
            status_idx = col_index["CompanyStatus"]
            postcode_idx = col_index["RegAddress.PostCode"]
            sic_indices = [col_index[col] for col in SIC_COLUMNS]

            with atomic_output_path(output_csv) as tmp_csv:
                with open(tmp_csv, "w", encoding="utf-8", newline="") as out_handle:
                    writer = csv.writer(out_handle)
                    writer.writerow(WANTED_COLUMNS)

                    for row in reader:
                        if len(row) != expected_cols:
                            bad_rows_skipped += 1
                            continue

                        companies_scanned += 1
                        if companies_scanned % PROGRESS_EVERY_ROWS == 0:
                            print(f"  scanned {companies_scanned:,} — kept {kept:,}")

                        if not _is_eligible_fields(
                            row[status_idx],
                            row[postcode_idx],
                            (row[i] for i in sic_indices),
                        ):
                            continue

                        writer.writerow([row[i] for i in wanted_indices])
                        kept += 1

    share = (kept / companies_scanned) if companies_scanned else 0.0
    print(
        f"\nWrote {output_csv}: {kept:,} companies from {companies_scanned:,} scanned "
        f"({share:.3%} of the register; {bad_rows_skipped:,} malformed rows skipped)"
    )
    return {
        "companies_scanned": companies_scanned,
        "bad_rows_skipped": bad_rows_skipped,
        "segment_companies": kept,
    }


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Download and filter a Companies House bulk snapshot to the target segment."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--latest",
        action="store_true",
        help="Discover and use the latest snapshot from Companies House (default).",
    )
    group.add_argument(
        "--snapshot",
        metavar="YYYY-MM-DD",
        help="Download a specific snapshot date instead of discovering the latest.",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)
    os.makedirs(config.RAW_DIR, exist_ok=True)
    session = build_http_session()
    snapshot = resolve_snapshot(args.snapshot, session=session)
    print(f"Resolved snapshot {snapshot.snapshot_date}: {snapshot.url}")

    zip_path = os.path.join(config.RAW_DIR, snapshot.filename)
    download_info = download(snapshot.url, zip_path, session=session)
    counts = filter_archive(zip_path, config.SEGMENT_CSV)
    meta = build_manifest(
        snapshot_date=snapshot.snapshot_date,
        source_file=snapshot.filename,
        source_url=snapshot.url,
        source_sha256=download_info.sha256,
        source_etag=download_info.etag,
        source_size_bytes=download_info.size_bytes,
        counts=counts,
    )
    save_manifest(meta, config.SEGMENT_META_PATH)


if __name__ == "__main__":
    main()
