"""
test_rebuild.py
Offline end-to-end tests for rebuild.py (latest discovery, --snapshot,
--skip-if-unchanged via ETag and SHA-256, immutable generation atomic pointer
switch, artifact/volume validation gates, missing/corrupt artifact recovery,
and standalone pipeline manifest metadata).
"""

import csv
import io
import json
import os
import zipfile

import pandas as pd
import pytest

import get_data
import manifest
import pipeline
import publish
import rebuild


INDEX_HTML = """
<html><body>
  <ul><li><a href="BasicCompanyDataAsOneFile-2026-12-13.zip">Latest</a></li></ul>
</body></html>
"""


def _make_row(
    name,
    number,
    *,
    postcode="W1S 1BJ",
    sic="41100 - Development of building projects",
    inc_date="01/03/2020",
    category="FULL",
    charges="3",
):
    row = {col: "" for col in get_data.WANTED_COLUMNS}
    row["CompanyName"] = name
    row["CompanyNumber"] = number
    row["RegAddress.AddressLine1"] = "10 Hanover Square"
    row["RegAddress.PostTown"] = "LONDON"
    row["RegAddress.PostCode"] = postcode
    row["CompanyStatus"] = "Active"
    row["IncorporationDate"] = inc_date
    row["Accounts.NextDueDate"] = "01/06/2027"
    row["Accounts.AccountCategory"] = category
    row["ConfStmtNextDueDate"] = "01/06/2027"
    row["Mortgages.NumMortCharges"] = charges
    row["Mortgages.NumMortOutstanding"] = charges
    row["SICCode.SicText_1"] = sic
    return [row[col] for col in get_data.WANTED_COLUMNS]


def _zip_from_rows(rows, filename="BasicCompanyDataAsOneFile-2026-12-13.csv"):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(get_data.WANTED_COLUMNS)
    for row in rows:
        writer.writerow(row)
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(filename, buf.getvalue().encode("utf-8"))
    return zbuf.getvalue()


def _build_sample_zip_bytes():
    return _zip_from_rows([
        _make_row("DÔME DEVELOPMENTS LTD", "10000001"),
        _make_row("DÔME SITE 2 LTD", "10000002", inc_date="01/03/2021", charges="1"),
        _make_row("MANCHESTER BUILDERS LTD", "10000003", postcode="M1 4BT"),
        ["short", "malformed", "row"],
    ])


def _build_multi_account_zip_bytes(count=10):
    valid_inward = "ABDEFGHJLNPQRSTUWXYZ"
    rows = [
        _make_row(
            f"LONDON DEV {i:02d} LTD",
            f"2000{i:04d}",
            postcode=f"SW1A {(i % 9) + 1}A{valid_inward[i % len(valid_inward)]}",
        )
        for i in range(1, count + 1)
    ]
    return _zip_from_rows(rows)


class _FakeResponse:
    def __init__(self, payload=b"", text="", headers=None, status_code=200):
        self._payload = payload
        self.text = text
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
        for i in range(0, len(self._payload), chunk_size):
            yield self._payload[i:i + chunk_size]


class _FakeSession:
    def __init__(self, zip_bytes, etag='"etag-dec"'):
        self.zip_bytes = zip_bytes
        self.etag = etag
        self.download_calls = 0

    def get(self, url, stream=False, timeout=None):
        if url.endswith("en_output.html"):
            return _FakeResponse(text=INDEX_HTML)
        self.download_calls += 1
        return _FakeResponse(
            payload=self.zip_bytes,
            headers={"Content-Length": str(len(self.zip_bytes)), "ETag": self.etag},
        )

    def head(self, url, timeout=None, allow_redirects=True):
        return _FakeResponse(
            headers={"Content-Length": str(len(self.zip_bytes)), "ETag": self.etag}
        )


def _rebuild_kwargs(tmp_path, session):
    return dict(
        raw_dir=str(tmp_path / "data"),
        segment_csv=str(tmp_path / "data" / "segment.csv"),
        segment_meta_path=str(tmp_path / "data" / "segment_meta.json"),
        output_dir=str(tmp_path / "outputs"),
        manifest_path=str(tmp_path / "outputs" / "manifest.json"),
        session=session,
    )


def test_rebuild_latest_writes_immutable_generation_and_pointer_manifest(tmp_path):
    zip_bytes = _build_sample_zip_bytes()
    session = _FakeSession(zip_bytes)

    result = rebuild.rebuild(
        snapshot_date=None,
        skip_if_unchanged=False,
        **_rebuild_kwargs(tmp_path, session),
    )

    assert result["skipped"] is False
    pub, paths = manifest.load_published_generation(str(tmp_path / "outputs" / "manifest.json"))
    assert pub["schema_version"] == 1
    assert pub["snapshot_date"] == "2026-12-13"
    assert pub["scored_as_of"] == "2026-12-13"
    assert pub["source_file"] == "BasicCompanyDataAsOneFile-2026-12-13.zip"
    assert pub["source_etag"] == '"etag-dec"'
    assert pub["generation"].startswith("2026-12-13-")
    assert pub["counts"] == {
        "companies_scanned": 3,
        "bad_rows_skipped": 1,
        "segment_companies": 2,
        "scored_companies": 2,
        "undated_skipped": 0,
        "exact_duplicates_dropped": 0,
        "groups_collapsed": 1,
        "accounts_ranked": 1,
        "distinct_scores": 1,
    }

    assert os.path.isfile(paths["scored_csv"])
    assert os.path.isfile(paths["top_csv"])
    assert os.path.isfile(paths["chart_png"]) and os.path.getsize(paths["chart_png"]) > 1000

    ranked = pd.read_csv(paths["scored_csv"])
    assert list(ranked["CompanyName"]) == ["DÔME DEVELOPMENTS LTD"]
    assert int(ranked.iloc[0]["GroupCompanies"]) == 2


def test_rebuild_skip_if_unchanged_skips_download_on_matching_etag(tmp_path):
    session = _FakeSession(_build_sample_zip_bytes(), etag='"etag-same"')
    kwargs = _rebuild_kwargs(tmp_path, session)

    first = rebuild.rebuild(snapshot_date="2026-12-13", skip_if_unchanged=True, **kwargs)
    assert first["skipped"] is False
    assert session.download_calls == 1

    second = rebuild.rebuild(snapshot_date="2026-12-13", skip_if_unchanged=True, **kwargs)
    assert second["skipped"] is True
    assert session.download_calls == 1


def test_rebuild_skip_if_unchanged_skips_on_matching_sha256_without_etag(tmp_path):
    session = _FakeSession(_build_sample_zip_bytes(), etag=None)
    kwargs = _rebuild_kwargs(tmp_path, session)

    first = rebuild.rebuild(snapshot_date="2026-12-13", skip_if_unchanged=True, **kwargs)
    assert first["skipped"] is False

    second = rebuild.rebuild(snapshot_date="2026-12-13", skip_if_unchanged=True, **kwargs)
    assert second["skipped"] is True


def test_rebuild_skip_if_unchanged_rebuilds_when_artifact_missing_or_corrupted(tmp_path):
    session = _FakeSession(_build_sample_zip_bytes(), etag='"etag-same"')
    kwargs = _rebuild_kwargs(tmp_path, session)
    manifest_path = kwargs["manifest_path"]

    first = rebuild.rebuild(snapshot_date="2026-12-13", skip_if_unchanged=True, **kwargs)
    assert first["skipped"] is False
    _, paths = manifest.load_published_generation(manifest_path)

    # Delete the published ranking CSV -> skip must NOT trigger.
    os.remove(paths["scored_csv"])
    second = rebuild.rebuild(snapshot_date="2026-12-13", skip_if_unchanged=True, **kwargs)
    assert second["skipped"] is False
    _, paths2 = manifest.load_published_generation(manifest_path)
    assert os.path.isfile(paths2["scored_csv"])

    # Corrupt the published ranking CSV -> skip must NOT trigger even without ETag.
    session.etag = None
    with open(paths2["scored_csv"], "wb") as handle:
        handle.write(b"corrupted-bytes")
    third = rebuild.rebuild(snapshot_date="2026-12-13", skip_if_unchanged=True, **kwargs)
    assert third["skipped"] is False
    _, paths3 = manifest.load_published_generation(manifest_path)
    assert list(pd.read_csv(paths3["scored_csv"])["CompanyName"]) == ["DÔME DEVELOPMENTS LTD"]


def test_rebuild_redownloads_when_remote_etag_changes_for_cached_filename(tmp_path):
    session = _FakeSession(_build_sample_zip_bytes(), etag='"etag-v1"')
    kwargs = _rebuild_kwargs(tmp_path, session)

    first = rebuild.rebuild(snapshot_date="2026-12-13", skip_if_unchanged=True, **kwargs)
    assert first["skipped"] is False
    assert session.download_calls == 1

    # Simulate Companies House replacing the same-named archive with new bytes & ETag.
    session.zip_bytes = _zip_from_rows([
        _make_row("REPLACED ARCHIVE LTD", "99999999", postcode="SW1A 1AA"),
        _make_row("MANCHESTER 1 LTD", "99999998", postcode="M1 4BT"),
        _make_row("MANCHESTER 2 LTD", "99999997", postcode="M1 4BT"),
    ])
    session.etag = '"etag-v2"'

    second = rebuild.rebuild(snapshot_date="2026-12-13", skip_if_unchanged=True, **kwargs)
    assert second["skipped"] is False
    assert session.download_calls == 2
    assert second["manifest"]["source_etag"] == '"etag-v2"'
    _, paths = manifest.load_published_generation(kwargs["manifest_path"])
    assert list(pd.read_csv(paths["scored_csv"])["CompanyName"]) == ["REPLACED ARCHIVE LTD"]


def test_rebuild_rejects_empty_and_partial_sources_leaving_prior_generation_intact(tmp_path):
    session = _FakeSession(_build_multi_account_zip_bytes(10), etag='"etag-10"')
    kwargs = _rebuild_kwargs(tmp_path, session)
    manifest_path = kwargs["manifest_path"]

    first = rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)
    first_gen = first["manifest"]["generation"]

    # 1. Header-only ZIP must raise a clear ValueError (never KeyError: 'Score').
    session.zip_bytes = _zip_from_rows([])
    session.etag = '"etag-empty"'
    with pytest.raises(ValueError, match="0 eligible"):
        rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)
    assert manifest.load_manifest(manifest_path)["generation"] == first_gen

    # 2. Valid-but-partial 1-row ZIP must be rejected by the volume plausibility gate.
    session.zip_bytes = _zip_from_rows([_make_row("ONLY ONE LTD", "30000001")])
    session.etag = '"etag-partial"'
    with pytest.raises(ValueError, match="Implausible volume change"):
        rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)
    pub, paths = manifest.load_published_generation(manifest_path)
    assert pub["generation"] == first_gen
    assert len(pd.read_csv(paths["scored_csv"])) == 10

    # 3. Explicit override allows the intentional volume change.
    overridden = rebuild.rebuild(
        snapshot_date="2026-12-13",
        allow_volume_change=True,
        **kwargs,
    )
    assert overridden["manifest"]["counts"]["accounts_ranked"] == 1


def test_rebuild_interruption_during_pointer_switch_leaves_prior_generation_intact(tmp_path, monkeypatch):
    session = _FakeSession(_build_sample_zip_bytes(), etag='"etag-v1"')
    kwargs = _rebuild_kwargs(tmp_path, session)
    manifest_path = kwargs["manifest_path"]
    out_dir = tmp_path / "outputs"

    first = rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)
    first_gen = first["manifest"]["generation"]
    _, first_paths = manifest.load_published_generation(manifest_path)

    session.zip_bytes = _zip_from_rows([
        _make_row("NEW GENERATION LTD", "88888881", postcode="SW1A 1AA"),
        _make_row("MANCHESTER 1 LTD", "88888882", postcode="M1 4BT"),
        _make_row("MANCHESTER 2 LTD", "88888883", postcode="M1 4BT"),
    ])
    session.etag = '"etag-v2"'

    real_replace = os.replace

    def _fail_pointer_replace(src, dst):
        if os.path.abspath(dst) == os.path.abspath(manifest_path):
            raise OSError("simulated crash during atomic pointer switch")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _fail_pointer_replace)

    with pytest.raises(OSError, match="simulated crash"):
        rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)

    # Prior pointer AND every artifact in the prior generation remain untouched; uncommitted gen cleaned up.
    pub, paths = manifest.load_published_generation(manifest_path)
    assert pub["generation"] == first_gen
    assert pub["source_etag"] == '"etag-v1"'
    assert paths == first_paths
    assert list(pd.read_csv(paths["scored_csv"])["CompanyName"]) == ["DÔME DEVELOPMENTS LTD"]
    assert os.listdir(out_dir / "generations") == [first_gen]


def test_standalone_pipeline_as_of_override_preserves_source_snapshot_date(tmp_path):
    seg_csv = tmp_path / "segment.csv"
    seg_meta = tmp_path / "segment_meta.json"
    out_dir = tmp_path / "outputs"
    manifest_path = out_dir / "manifest.json"

    row = _make_row("NOVEMBER DEV LTD", "20000001", postcode="SW1A 1AA")
    pd.DataFrame([dict(zip(get_data.WANTED_COLUMNS, row))]).to_csv(seg_csv, index=False)
    manifest.save_manifest(
        manifest.build_manifest(
            snapshot_date="2026-12-13",
            source_file="BasicCompanyDataAsOneFile-2026-12-13.zip",
            source_url="https://example.test/dec.zip",
            source_sha256="decsha",
            source_etag='"etag-dec"',
            source_size_bytes=90,
            counts={"companies_scanned": 5696486, "bad_rows_skipped": 3, "segment_companies": 1},
        ),
        str(seg_meta),
    )

    pipeline.run(
        segment_csv=str(seg_csv),
        output_dir=str(out_dir),
        as_of="2027-01-01",
        meta_path=str(seg_meta),
        manifest_path=str(manifest_path),
    )

    updated = manifest.load_manifest(str(manifest_path))
    assert updated["snapshot_date"] == "2026-12-13"
    assert updated["scored_as_of"] == "2027-01-01"
    assert updated["source_file"] == "BasicCompanyDataAsOneFile-2026-12-13.zip"
    assert updated["source_sha256"] is None
    assert updated["source_etag"] is None
    assert updated["counts"]["accounts_ranked"] == 1


def test_prune_old_generations_preserves_newer_live_manifest(tmp_path):
    out_dir = tmp_path / "outputs"
    gen_root = out_dir / "generations"
    old_gen = gen_root / "2026-11-01-aaaa1111"
    mine_gen = gen_root / "2026-12-13-bbbb2222"
    newer_gen = gen_root / "2026-12-13-cccc3333"
    for d in (old_gen, mine_gen, newer_gen):
        d.mkdir(parents=True)

    manifest_path = out_dir / "manifest.json"
    manifest.save_manifest(
        manifest.build_manifest(
            snapshot_date="2026-12-13",
            source_file="f.zip",
            source_url="https://example.test/f.zip",
            source_sha256="cccc3333",
            source_size_bytes=10,
            counts={},
            generation="2026-12-13-cccc3333",
        ),
        str(manifest_path),
    )

    publish.prune_old_generations(
        str(out_dir),
        "2026-12-13-bbbb2222",
        manifest_path=str(manifest_path),
        retain=1,
    )

    assert not old_gen.exists()
    assert mine_gen.exists()
    assert newer_gen.exists()


def test_rebuild_allows_undated_company_and_mirrors_convenience_artifacts(tmp_path):
    zip_bytes = _zip_from_rows([
        _make_row("DATED DEV LTD", "30000001", postcode="W1S 1BJ", inc_date="01/03/2020"),
        _make_row("UNDATED DEV LTD", "30000002", postcode="SW6 5BP", inc_date=""),
    ])
    session = _FakeSession(
        zip_bytes,
        etag='"etag-undated"',
    )
    out_dir = tmp_path / "outputs"
    manifest_path = out_dir / "manifest.json"

    res = rebuild.rebuild(
        raw_dir=str(tmp_path / "data"),
        segment_csv=str(tmp_path / "data/segment.csv"),
        segment_meta_path=str(tmp_path / "data/segment_meta.json"),
        output_dir=str(out_dir),
        manifest_path=str(manifest_path),
        session=session,
    )

    counts = res["manifest"]["counts"]
    assert counts["segment_companies"] == 2
    assert counts["scored_companies"] == 1
    assert counts["undated_skipped"] == 1
    assert counts["accounts_ranked"] == 1
    assert (out_dir / "top_25.csv").is_file()
    assert (out_dir / "segment_age.png").is_file()
    assert not (out_dir / "scored_segment.csv.gz").exists()


def test_validate_only_fails_when_previous_manifest_is_missing(tmp_path, monkeypatch):
    out_dir = tmp_path / "outputs"
    manifest_path = out_dir / "manifest.json"
    monkeypatch.setattr(rebuild.config, "OUTPUT_DIR", str(out_dir))
    monkeypatch.setattr(rebuild.config, "MANIFEST_PATH", str(manifest_path))

    with pytest.raises(FileNotFoundError, match="Previous manifest not found"):
        rebuild.main(["--validate-only", "--previous-manifest", str(tmp_path / "missing.json")])


def test_skip_if_unchanged_repairs_stale_flat_mirrors_after_interrupted_copy(tmp_path, monkeypatch):
    session = _FakeSession(_build_sample_zip_bytes(), etag='"etag-v1"')
    kwargs = _rebuild_kwargs(tmp_path, session)
    out_dir = tmp_path / "outputs"

    rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)
    assert "DÔME DEVELOPMENTS LTD" in (out_dir / "top_25.csv").read_text(encoding="utf-8")

    # Publish v2, simulating an interruption right after the pointer switch before mirroring.
    session.zip_bytes = _zip_from_rows([
        _make_row("UPDATED DEV LTD", "90000001"),
        _make_row("UPDATED DEV 2 LTD", "90000002", postcode="W1S 1BJ"),
        _make_row("MANCHESTER LTD", "90000003", postcode="M1 4BT"),
    ])
    session.etag = '"etag-v2"'
    real_mirror = publish.mirror_convenience_artifacts

    def _fail_mirror(*args, **kwargs):
        raise OSError("simulated crash during flat mirror copy")

    monkeypatch.setattr(publish, "mirror_convenience_artifacts", _fail_mirror)
    with pytest.raises(OSError, match="simulated crash during flat mirror copy"):
        rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)

    # Flat mirror is still stale; strict mirror validation catches it.
    v2_manifest = manifest.load_manifest(kwargs["manifest_path"])
    with pytest.raises(ValueError, match="does not match active generation"):
        rebuild.validate_generation(v2_manifest, output_dir=str(out_dir), check_mirrors=True)

    # Next --skip-if-unchanged run repairs the stale flat mirrors before returning.
    monkeypatch.setattr(publish, "mirror_convenience_artifacts", real_mirror)
    res = rebuild.rebuild(snapshot_date="2026-12-13", skip_if_unchanged=True, **kwargs)
    assert res["skipped"] is True
    assert "UPDATED DEV LTD" in (out_dir / "top_25.csv").read_text(encoding="utf-8")
    rebuild.validate_generation(v2_manifest, output_dir=str(out_dir), check_mirrors=True)


def test_previous_generation_remains_readable_after_new_publish(tmp_path):
    session = _FakeSession(_build_sample_zip_bytes(), etag='"etag-gen1"')
    kwargs = _rebuild_kwargs(tmp_path, session)

    rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)
    pub1, paths1 = manifest.load_published_generation(kwargs["manifest_path"])

    # Publish gen 2, gen 3, and gen 4; RETAINED_GENERATIONS=3 keeps gen 2, 3, 4
    # (so a reader pinned to gen 2 survives two newer rebuilds) and prunes gen 1.
    pinned = {}
    for idx, label in ((2, "SECOND GEN LTD"), (3, "THIRD GEN LTD"), (4, "FOURTH GEN LTD")):
        session.zip_bytes = _zip_from_rows([
            _make_row(label, f"9000000{idx}"),
            _make_row(f"{label} B", f"9000001{idx}", postcode="W1S 1BJ"),
            _make_row("MANCHESTER LTD", f"9000002{idx}", postcode="M1 4BT"),
        ])
        session.etag = f'"etag-gen{idx}"'
        rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)
        pub, paths = manifest.load_published_generation(kwargs["manifest_path"])
        pinned[idx] = (pub["generation"], paths["scored_csv"])

    assert not os.path.exists(paths1["scored_csv"])
    assert os.path.isfile(pinned[2][1])
    assert os.path.isfile(pinned[3][1])
    assert os.path.isfile(pinned[4][1])
    assert "SECOND GEN LTD" in list(pd.read_csv(pinned[2][1])["CompanyName"])


def test_concurrent_rebuilds_do_not_mix_november_rows_into_december_manifest(tmp_path, monkeypatch):
    dec_zip = _zip_from_rows([_make_row("A DEV LTD", "50000001", postcode="W1S 1BJ")])
    nov_zip = _zip_from_rows([_make_row("B DEV LTD", "50000002", postcode="SW6 5BP")])

    dec_session = _FakeSession(dec_zip, etag='"etag-dec-A"')
    nov_session = _FakeSession(nov_zip, etag='"etag-nov-B"')
    dec_kwargs = _rebuild_kwargs(tmp_path, dec_session)
    nov_kwargs = _rebuild_kwargs(tmp_path, nov_session)

    real_pipeline_run = pipeline.run
    interleaved = {"done": False}

    def _interleaving_pipeline_run(*args, **kwargs):
        if not interleaved["done"]:
            interleaved["done"] = True
            rebuild.rebuild(snapshot_date="2026-11-01", **nov_kwargs)
        return real_pipeline_run(*args, **kwargs)

    monkeypatch.setattr(pipeline, "run", _interleaving_pipeline_run)

    dec_result = rebuild.rebuild(snapshot_date="2026-12-13", **dec_kwargs)
    dec_manifest = dec_result["manifest"]
    assert dec_manifest["snapshot_date"] == "2026-12-13"
    assert dec_manifest["source_etag"] == '"etag-dec-A"'
    dec_scored_csv = os.path.join(
        dec_kwargs["output_dir"], dec_manifest["artifacts"]["scored_csv"]["path"]
    )
    assert list(pd.read_csv(dec_scored_csv)["CompanyName"]) == ["A DEV LTD"]


def test_validate_generation_rejects_wrong_top_rows_and_mismatched_distinct_scores(tmp_path):
    session = _FakeSession(_build_multi_account_zip_bytes(3), etag='"etag-3"')
    kwargs = _rebuild_kwargs(tmp_path, session)
    out_dir = tmp_path / "outputs"

    res = rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)
    pub = dict(res["manifest"])
    top_path = out_dir / pub["artifacts"]["top_csv"]["path"]

    # Tamper with top_25.csv (same row count, wrong company) and update its manifest hash/size.
    top_df = pd.read_csv(top_path, dtype=str)
    top_df.loc[0, "CompanyName"] = "WRONG COMPANY LTD"
    top_df.to_csv(top_path, index=False)
    tampered = dict(pub)
    tampered["artifacts"] = dict(pub["artifacts"])
    tampered["artifacts"]["top_csv"] = publish.artifact_record(str(top_path), str(out_dir))

    with pytest.raises(ValueError, match="Top-N CSV rows do not match"):
        rebuild.validate_generation(tampered, output_dir=str(out_dir))

    # Restore valid top_25.csv, then tamper with distinct_scores in manifest.
    scored_path = out_dir / pub["artifacts"]["scored_csv"]["path"]
    pd.read_csv(scored_path, dtype=str).head(3).to_csv(top_path, index=False)
    bad_scores = dict(pub)
    bad_scores["counts"] = {**pub["counts"], "distinct_scores": 999}
    with pytest.raises(ValueError, match="distinct_scores"):
        rebuild.validate_generation(bad_scores, output_dir=str(out_dir))


def test_validate_generation_fails_closed_on_malformed_previous_manifest(tmp_path):
    session = _FakeSession(_zip_from_rows([_make_row("ONE CO LTD", "40000001")]), etag='"etag-1"')
    kwargs = _rebuild_kwargs(tmp_path, session)
    res = rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)

    with pytest.raises(ValueError, match="Previous baseline manifest"):
        rebuild.validate_generation(
            res["manifest"],
            output_dir=kwargs["output_dir"],
            previous_manifest={"counts": {}},
        )


def test_same_date_concurrent_rebuilds_do_not_mix_zip_and_manifest(tmp_path, monkeypatch):
    zip_a = _zip_from_rows([_make_row("RUN A DEV LTD", "60000001", postcode="W1S 1BJ")])
    zip_b = _zip_from_rows([_make_row("RUN B DEV LTD", "60000002", postcode="SW6 5BP")])

    session_a = _FakeSession(zip_a, etag='"etag-same-date-A"')
    session_b = _FakeSession(zip_b, etag='"etag-same-date-B"')
    kwargs_a = _rebuild_kwargs(tmp_path, session_a)
    kwargs_b = _rebuild_kwargs(tmp_path, session_b)

    real_filter = get_data.filter_archive
    interleaved = {"done": False}

    def _interleaving_filter(zip_path, output_csv):
        if not interleaved["done"]:
            interleaved["done"] = True
            rebuild.rebuild(snapshot_date="2026-12-13", **kwargs_b)
        return real_filter(zip_path, output_csv)

    monkeypatch.setattr(get_data, "filter_archive", _interleaving_filter)

    res_a = rebuild.rebuild(snapshot_date="2026-12-13", **kwargs_a)
    man_a = res_a["manifest"]
    assert man_a["source_etag"] == '"etag-same-date-A"'
    scored_a = os.path.join(kwargs_a["output_dir"], man_a["artifacts"]["scored_csv"]["path"])
    assert list(pd.read_csv(scored_a)["CompanyName"]) == ["RUN A DEV LTD"]


def test_standalone_pipeline_publishes_validated_generation_and_rejects_missing_meta(tmp_path):
    session = _FakeSession(_build_sample_zip_bytes(), etag='"etag-standalone"')
    kwargs = _rebuild_kwargs(tmp_path, session)
    rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)

    # Standalone pipeline.run() must preserve a validated generation pointer, synced mirrors,
    # and the 3-generation retention bound across repeated weight-tuning reruns.
    for _ in range(4):
        pipeline.run(
            segment_csv=kwargs["segment_csv"],
            output_dir=kwargs["output_dir"],
            meta_path=kwargs["segment_meta_path"],
            manifest_path=kwargs["manifest_path"],
            publish_manifest=True,
        )
    pub = manifest.load_manifest(kwargs["manifest_path"])
    assert pub.get("generation")
    assert set((pub.get("artifacts") or {}).keys()) == {"scored_csv", "top_csv", "chart_png"}
    rebuild.validate_generation(pub, output_dir=kwargs["output_dir"], check_mirrors=True)
    gen_dirs = os.listdir(os.path.join(kwargs["output_dir"], "generations"))
    assert len(gen_dirs) == publish.RETAINED_GENERATIONS

    # Standalone scoring with a date before incorporation produces 0 accounts and
    # must fail validation BEFORE switching the live pointer or leaving staged dirs.
    before_gen = pub["generation"]
    before_dirs = set(os.listdir(os.path.join(kwargs["output_dir"], "generations")))
    with pytest.raises(ValueError, match="0 ranked accounts"):
        pipeline.run(
            segment_csv=kwargs["segment_csv"],
            output_dir=kwargs["output_dir"],
            as_of="1990-01-01",
            meta_path=kwargs["segment_meta_path"],
            manifest_path=kwargs["manifest_path"],
            publish_manifest=True,
        )
    assert manifest.load_manifest(kwargs["manifest_path"])["generation"] == before_gen
    assert set(os.listdir(os.path.join(kwargs["output_dir"], "generations"))) == before_dirs

    # Missing segment_meta.json must refuse to borrow provenance from the existing manifest,
    # even when --as-of is passed explicitly.
    os.unlink(kwargs["segment_meta_path"])
    with pytest.raises(ValueError, match="Segment metadata .* is missing"):
        pipeline.run(
            segment_csv=kwargs["segment_csv"],
            output_dir=kwargs["output_dir"],
            meta_path=kwargs["segment_meta_path"],
            manifest_path=kwargs["manifest_path"],
            publish_manifest=True,
        )
    with pytest.raises(ValueError, match="Segment metadata .* is missing"):
        pipeline.run(
            segment_csv=kwargs["segment_csv"],
            output_dir=kwargs["output_dir"],
            as_of="2026-12-13",
            meta_path=kwargs["segment_meta_path"],
            manifest_path=kwargs["manifest_path"],
            publish_manifest=True,
        )


def test_cache_copy_race_verifies_private_copy_hash(tmp_path, monkeypatch):
    zip_a = _zip_from_rows([_make_row("RUN A DEV LTD", "61000001", postcode="W1S 1BJ")])
    zip_b = _zip_from_rows([_make_row("RUN B DEV LTD", "61000002", postcode="SW6 5BP")])

    session_a = _FakeSession(zip_a, etag='"etag-race-A"')
    kwargs_a = _rebuild_kwargs(tmp_path, session_a)
    # Prime the shared cache and manifest with Run A's ZIP and ETag.
    rebuild.rebuild(snapshot_date="2026-12-13", **kwargs_a)

    # Simulate Run B replacing the shared cache ZIP after Run A verifies it
    # (_cached_zip_matches_remote) but right before Run A copies it to its private dir.
    real_copyfile = rebuild.shutil.copyfile
    swapped = {"done": False}
    shared_zip = os.path.join(kwargs_a["raw_dir"], "BasicCompanyDataAsOneFile-2026-12-13.zip")

    def _racy_copyfile(src, dst, *args, **kwargs):
        if not swapped["done"] and os.path.abspath(src) == os.path.abspath(shared_zip):
            swapped["done"] = True
            with open(shared_zip, "wb") as fh:
                fh.write(zip_b)
        return real_copyfile(src, dst, *args, **kwargs)

    monkeypatch.setattr(rebuild.shutil, "copyfile", _racy_copyfile)

    res = rebuild.rebuild(snapshot_date="2026-12-13", skip_if_unchanged=False, **kwargs_a)
    assert swapped["done"] is True
    man = res["manifest"]
    assert man["source_etag"] == '"etag-race-A"'
    scored_path = os.path.join(kwargs_a["output_dir"], man["artifacts"]["scored_csv"]["path"])
    assert list(pd.read_csv(scored_path)["CompanyName"]) == ["RUN A DEV LTD"]


def _rehash_tampered_csvs(pub, out_dir, scored_path, top_path):
    tampered = dict(pub)
    tampered["artifacts"] = {
        **pub["artifacts"],
        "scored_csv": publish.artifact_record(str(scored_path), str(out_dir)),
        "top_csv": publish.artifact_record(str(top_path), str(out_dir)),
    }
    return tampered


def test_validate_generation_rejects_group_companies_undercount(tmp_path):
    session = _FakeSession(_build_sample_zip_bytes(), etag='"etag-group"')
    kwargs = _rebuild_kwargs(tmp_path, session)
    out_dir = tmp_path / "outputs"

    res = rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)
    pub = dict(res["manifest"])
    scored_path = out_dir / pub["artifacts"]["scored_csv"]["path"]
    top_path = out_dir / pub["artifacts"]["top_csv"]["path"]

    for path, comp in ((scored_path, "gzip"), (top_path, None)):
        df = pd.read_csv(path, dtype=str)
        assert int(df.loc[0, "GroupCompanies"]) == 2
        df.loc[0, "GroupCompanies"] = "1"
        df.to_csv(path, index=False, compression=comp)

    with pytest.raises(ValueError, match="GroupCompanies"):
        rebuild.validate_generation(_rehash_tampered_csvs(pub, out_dir, scored_path, top_path), output_dir=str(out_dir))


def test_validate_generation_rejects_fractional_group_companies(tmp_path):
    session = _FakeSession(_build_sample_zip_bytes(), etag='"etag-frac"')
    kwargs = _rebuild_kwargs(tmp_path, session)
    out_dir = tmp_path / "outputs"

    res = rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)
    pub = dict(res["manifest"])
    scored_path = out_dir / pub["artifacts"]["scored_csv"]["path"]
    top_path = out_dir / pub["artifacts"]["top_csv"]["path"]

    for path, comp in ((scored_path, "gzip"), (top_path, None)):
        df = pd.read_csv(path, dtype=str)
        df.loc[0, "GroupCompanies"] = "2.9"
        df.to_csv(path, index=False, compression=comp)

    with pytest.raises(ValueError, match="must be an integer"):
        rebuild.validate_generation(_rehash_tampered_csvs(pub, out_dir, scored_path, top_path), output_dir=str(out_dir))


def test_validate_generation_rejects_duplicate_member_ids(tmp_path):
    session = _FakeSession(_build_sample_zip_bytes(), etag='"etag-dupmem"')
    kwargs = _rebuild_kwargs(tmp_path, session)
    out_dir = tmp_path / "outputs"

    res = rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)
    pub = dict(res["manifest"])
    scored_path = out_dir / pub["artifacts"]["scored_csv"]["path"]
    top_path = out_dir / pub["artifacts"]["top_csv"]["path"]

    for path, comp in ((scored_path, "gzip"), (top_path, None)):
        df = pd.read_csv(path, dtype=str)
        rep = df.loc[0, "CompanyNumber"]
        df.loc[0, "GroupMemberCompanyNumbers"] = json.dumps([rep, rep])
        df.to_csv(path, index=False, compression=comp)

    with pytest.raises(ValueError, match="unique GroupMemberCompanyNumbers"):
        rebuild.validate_generation(_rehash_tampered_csvs(pub, out_dir, scored_path, top_path), output_dir=str(out_dir))


def test_validate_generation_isolates_member_list_and_entity_sum_guards(tmp_path):
    # 2 ranked representatives: one group of 2 + one standalone company of 1 (total 3 entities).
    rows = [
        _make_row("ALPHA DEV LTD", "70000001", postcode="W1S 1BJ"),
        _make_row("ALPHA DEV SPV LTD", "70000002", postcode="W1S 1BJ"),
        _make_row("BETA SOLO LTD", "70000003", postcode="SW6 5BP"),
    ]
    session = _FakeSession(_zip_from_rows(rows), etag='"etag-iso"')
    kwargs = _rebuild_kwargs(tmp_path, session)
    out_dir = tmp_path / "outputs"

    res = rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)
    pub = dict(res["manifest"])
    scored_path = out_dir / pub["artifacts"]["scored_csv"]["path"]
    top_path = out_dir / pub["artifacts"]["top_csv"]["path"]
    orig_df = pd.read_csv(scored_path, dtype=str)
    assert sorted(int(x) for x in orig_df["GroupCompanies"]) == [1, 2]

    # Case A: swap GroupCompanies between the two rows so the total sum stays 3
    # (only the per-row GroupMemberCompanyNumbers guard can catch this).
    swapped_df = orig_df.copy()
    swapped_df["GroupCompanies"] = list(reversed(list(orig_df["GroupCompanies"])))
    swapped_df.to_csv(scored_path, index=False, compression="gzip")
    swapped_df.to_csv(top_path, index=False)
    with pytest.raises(ValueError, match="unique GroupMemberCompanyNumbers"):
        rebuild.validate_generation(_rehash_tampered_csvs(pub, out_dir, scored_path, top_path), output_dir=str(out_dir))

    # Case B: shrink the 2-member group to 1 in BOTH GroupCompanies and GroupMemberCompanyNumbers
    # so every row reconciles with its own member list, leaving ONLY the total-entity sum guard.
    shrunk_df = orig_df.copy()
    for idx in range(len(shrunk_df)):
        if int(shrunk_df.loc[idx, "GroupCompanies"]) == 2:
            shrunk_df.loc[idx, "GroupCompanies"] = "1"
            shrunk_df.loc[idx, "GroupMemberCompanyNumbers"] = json.dumps([shrunk_df.loc[idx, "CompanyNumber"]])
    shrunk_df.to_csv(scored_path, index=False, compression="gzip")
    shrunk_df.to_csv(top_path, index=False)
    with pytest.raises(ValueError, match="GroupCompanies total"):
        rebuild.validate_generation(_rehash_tampered_csvs(pub, out_dir, scored_path, top_path), output_dir=str(out_dir))


def test_rebuild_accounts_for_nonzero_exact_duplicates_dropped(tmp_path):
    dup_row = _make_row("DUP DEV LTD", "80000001", postcode="W1S 1BJ")
    rows = [
        dup_row,
        dup_row,
        _make_row("OTHER DEV LTD", "80000002", postcode="SW6 5BP"),
    ]
    session = _FakeSession(_zip_from_rows(rows), etag='"etag-exact-dup"')
    kwargs = _rebuild_kwargs(tmp_path, session)
    out_dir = tmp_path / "outputs"

    res = rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)
    pub = res["manifest"]
    assert pub["counts"]["scored_companies"] == 3
    assert pub["counts"]["exact_duplicates_dropped"] == 1
    assert pub["counts"]["accounts_ranked"] == 2
    assert pub["counts"]["groups_collapsed"] == 0
    rebuild.validate_generation(pub, output_dir=str(out_dir))

    bad = dict(pub)
    bad["counts"] = {**pub["counts"], "exact_duplicates_dropped": 0}
    with pytest.raises(ValueError, match="Count mismatch"):
        rebuild.validate_generation(bad, output_dir=str(out_dir))


def test_pipeline_run_does_not_accept_custom_top_n(tmp_path):
    """pipeline.run() always publishes config.TOP_N and rejects custom top_n without writing files."""
    session = _FakeSession(_build_multi_account_zip_bytes(3), etag='"etag-topn"')
    kwargs = _rebuild_kwargs(tmp_path, session)
    rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)

    before_manifest = manifest.load_manifest(kwargs["manifest_path"])
    flat_scored = os.path.join(kwargs["output_dir"], "scored_segment.csv.gz")
    assert not os.path.exists(flat_scored)

    with pytest.raises(TypeError, match="top_n"):
        pipeline.run(
            segment_csv=kwargs["segment_csv"],
            output_dir=kwargs["output_dir"],
            top_n=1,
            meta_path=kwargs["segment_meta_path"],
            manifest_path=kwargs["manifest_path"],
        )

    assert not os.path.exists(flat_scored)
    assert not os.path.exists(os.path.join(kwargs["output_dir"], "top_1.csv"))
    assert manifest.load_manifest(kwargs["manifest_path"]) == before_manifest
    rebuild.validate_generation(before_manifest, output_dir=kwargs["output_dir"], check_mirrors=True)


def test_validate_generation_rejects_member_id_repeated_across_groups(tmp_path):
    rows = [
        _make_row("ALPHA DEV LTD", "71000001", postcode="W1S 1BJ"),
        _make_row("ALPHA DEV SPV LTD", "71000002", postcode="W1S 1BJ"),
        _make_row("BETA DEV LTD", "71000003", postcode="SW6 5BP"),
        _make_row("BETA DEV SPV LTD", "71000004", postcode="SW6 5BP"),
    ]
    session = _FakeSession(_zip_from_rows(rows), etag='"etag-cross-dup"')
    kwargs = _rebuild_kwargs(tmp_path, session)
    out_dir = tmp_path / "outputs"

    res = rebuild.rebuild(snapshot_date="2026-12-13", **kwargs)
    pub = dict(res["manifest"])
    scored_path = out_dir / pub["artifacts"]["scored_csv"]["path"]
    top_path = out_dir / pub["artifacts"]["top_csv"]["path"]

    # Put a shared member ID ("71000002") into BOTH groups while keeping each row's
    # own list unique, length 2, and containing its own representative.
    df = pd.read_csv(scored_path, dtype=str)
    rep0 = df.loc[0, "CompanyNumber"]
    rep1 = df.loc[1, "CompanyNumber"]
    shared = "71000002" if "71000002" not in (rep0, rep1) else "71000004"
    df.loc[0, "GroupMemberCompanyNumbers"] = json.dumps([rep0, shared])
    df.loc[1, "GroupMemberCompanyNumbers"] = json.dumps([rep1, shared])
    df.to_csv(scored_path, index=False, compression="gzip")
    df.to_csv(top_path, index=False)

    with pytest.raises(ValueError, match="Duplicate member company number"):
        rebuild.validate_generation(
            _rehash_tampered_csvs(pub, out_dir, scored_path, top_path),
            output_dir=str(out_dir),
        )


def test_validate_only_cli_gate_blocks_one_company_candidate(tmp_path, monkeypatch):
    # Reproduce the exact gate run by .github/workflows/icp-refresh.yml before git commit/push.
    prev_session = _FakeSession(_build_multi_account_zip_bytes(10), etag='"etag-10"')
    prev_dir = tmp_path / "prev"
    prev_result = rebuild.rebuild(
        snapshot_date="2026-12-13",
        **_rebuild_kwargs(prev_dir, prev_session),
    )
    prev_manifest_path = tmp_path / "prev_manifest.json"
    manifest.save_manifest(prev_result["manifest"], str(prev_manifest_path))

    cand_session = _FakeSession(_zip_from_rows([_make_row("ONE CO LTD", "40000001")]), etag='"etag-1"')
    cand_dir = tmp_path / "cand"
    rebuild.rebuild(
        snapshot_date="2026-12-13",
        **_rebuild_kwargs(cand_dir, cand_session),
    )

    monkeypatch.setattr(rebuild.config, "OUTPUT_DIR", str(cand_dir / "outputs"))
    monkeypatch.setattr(rebuild.config, "MANIFEST_PATH", str(cand_dir / "outputs" / "manifest.json"))

    with pytest.raises(ValueError, match="Implausible volume change"):
        rebuild.main(["--validate-only", "--previous-manifest", str(prev_manifest_path)])


def test_refresh_workflow_pins_default_branch_and_fails_closed_without_baseline(tmp_path):
    import re
    import subprocess

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    refresh_yml = open(
        os.path.join(repo_root, ".github", "workflows", "icp-refresh.yml"),
        encoding="utf-8",
    ).read()
    ci_yml = open(
        os.path.join(repo_root, ".github", "workflows", "icp-ci.yml"),
        encoding="utf-8",
    ).read()

    assert "ref: ${{ github.event.repository.default_branch }}" in refresh_yml
    assert "python rebuild.py --validate-only --previous-manifest /tmp/prev_manifest.json" in refresh_yml
    assert "rm -f /tmp/prev_manifest.json" not in refresh_yml
    assert "REFRESH_PR_TOKEN" in refresh_yml
    assert "name: ICP Project CI" in ci_yml
    assert "ICP Project CI" in refresh_yml
    assert "ICP Tests" not in refresh_yml
    assert "workflow_dispatch:" in ci_yml

    # Extract and actually execute the baseline-manifest shell step in a temp git repo
    # for both (1) missing manifest and (2) committed zero-byte manifest to prove it fails closed.
    match = re.search(
        r"- name: Save baseline manifest for volume gate\s+run: \|\n((?:[ ]{10}.*\n)+)",
        refresh_yml,
    )
    assert match, "Baseline manifest step not found in icp-refresh.yml"
    step_script = "\n".join(line[10:] for line in match.group(1).splitlines())
    out_file = tmp_path / "prev_manifest.json"
    step_script = step_script.replace("/tmp/prev_manifest.json", str(out_file))

    git_repo = tmp_path / "repo"
    git_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=git_repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=git_repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=git_repo, check=True)
    (git_repo / "README.md").write_text("empty\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=git_repo, check=True)

    missing_res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step_script],
        cwd=git_repo,
        capture_output=True,
        text=True,
    )
    assert missing_res.returncode != 0, "Baseline step must fail closed when manifest is missing from HEAD"

    # Case 2: committed zero-byte manifest in HEAD must also fail closed (`test -s`).
    empty_manifest = git_repo / "Ideal Customer Profile project" / "outputs" / "manifest.json"
    empty_manifest.parent.mkdir(parents=True, exist_ok=True)
    empty_manifest.write_bytes(b"")
    subprocess.run(["git", "add", str(empty_manifest)], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "empty baseline"], cwd=git_repo, check=True)

    empty_res = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step_script],
        cwd=git_repo,
        capture_output=True,
        text=True,
    )
    assert empty_res.returncode != 0, "Baseline step must fail closed when committed manifest is empty"
