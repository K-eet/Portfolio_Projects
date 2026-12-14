import csv
import json
from decimal import Decimal
from hashlib import sha256
from itertools import islice
from pathlib import Path

import pytest

import config


PROJECT = Path(__file__).resolve().parent
NOTEBOOK = PROJECT / "4. outbound_emails.ipynb"


def expected_draft(row):
    name = row["CompanyName"]
    entity = f"{name} (company no. {row['CompanyNumber']})"
    if row["MortgagesOutstanding"]:
        count = int(Decimal(row["MortgagesOutstanding"]))
        charge = "charge" if count == 1 else "charges"
        opening = (
            f"In the Companies House snapshot I reviewed, {entity} has "
            f"{count} outstanding {charge} registered."
        )
    else:
        opening = f"I'm reaching out to {entity}."
    return (
        f"Subject: A site sourcing question for {name}\n\n"
        f"Hi [name],\n\n{opening}\n\n"
        "Would you be open to a 15-minute call about how you track potential development sites?\n\n"
        "[signature]"
    )


@pytest.mark.parametrize("use_fixture", [False, True], ids=["committed-csv", "changed-csv"])
def test_outreach_notebook_renders_the_csv_legal_entities(use_fixture, tmp_path, monkeypatch, capsys):
    output_dir = tmp_path if use_fixture else PROJECT / config.OUTPUT_DIR
    ranked_csv = output_dir / f"top_{config.TOP_N}.csv"
    if use_fixture:
        ranked_csv.write_text(
            "CompanyName,CompanyNumber,MortgagesOutstanding,GroupCompanies\n"
            "Changed Name Ltd,00000012,1,72\n"
            "Second Ltd,00000023,0,19\n"
            "Third Ltd,00000034,,80\n"
            "Not A Top Row Ltd,00000045,3,27\n",
            encoding="utf-8",
        )
    monkeypatch.setattr(config, "OUTPUT_DIR", str(output_dir))

    namespace = {}
    for cell in json.loads(NOTEBOOK.read_text(encoding="utf-8"))["cells"]:
        if cell["cell_type"] == "code":
            exec(compile("".join(cell["source"]), str(NOTEBOOK), "exec"), namespace)

    with ranked_csv.open(newline="", encoding="utf-8") as stream:
        rows = list(islice(csv.DictReader(stream), 3))
    actual = capsys.readouterr().out
    provenance = f"Saved previews use {ranked_csv.name}, SHA-256: {sha256(ranked_csv.read_bytes()).hexdigest()}"
    drafts = "\n\n---\n\n".join(expected_draft(row) for row in rows)
    assert actual == f"{provenance}\n{drafts}\n"
