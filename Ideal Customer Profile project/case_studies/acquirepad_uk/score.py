"""
score.py
Compute weighted scores for the Acquirepad UK target list and rank it.

The CSV holds the hand-scored evidence (0 to 3 per dimension, with sources).
This script holds the weights, checks the evidence rule, and writes the
ranking. Changing a weight is an edit here and a re-run, nothing else.

Usage:  python score.py
"""

import csv
import json
import os
import re
from datetime import date
from urllib.parse import urlparse, urlsplit

from dateutil.relativedelta import relativedelta

HERE = os.path.dirname(os.path.abspath(__file__))
TARGETS_CSV = os.path.join(HERE, "data", "uk_targets.csv")
SNAPSHOT_JSON = os.path.join(HERE, "data", "snapshot.json")
ACTIVITY_CSV = os.path.join(HERE, "data", "activity_evidence.csv")
RANKED_CSV = os.path.join(HERE, "outputs", "ranked.csv")
SOURCES_MD = os.path.join(HERE, "sources.md")

# Includes both firms tied at the current cutoff.
PAGE_TOP_N = 16

# Weights sum to 100, so a firm scoring 3 on every dimension totals 100.
# The reasoning for each is in icp.md.
WEIGHTS = {
    "segment": 20,
    "size": 5,
    "deal_flow": 15,
    "operating_breadth": 15,
    "trigger": 35,
    "warm_path": 10,
}
MAX_SCORE = 3

# Trigger is built from parts rather than scored directly: an event (0-2), plus a
# point for active capital and a point for a data, digital or innovation hire,
# capped at MAX_SCORE. Each part is a CSV column with its own source tag.
TRIGGER_PARTS = {
    "trigger_event": ("trigger_event", 2),
    "trigger_active_capital": ("active_capital", 1),
    "trigger_data_hire": ("data_hire", 1),
}

# Unscored columns: the first move for each firm and its known property systems.
TEXT_FACTS = ["first_move", "systems"]
HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
HOST_TLD = re.compile(r"[a-z]{2,63}|xn--[a-z0-9-]+")
URL_COMPONENT_CHAR = r"[A-Za-z0-9._~!$&'()*+,;=:@/-]|%[A-Fa-f0-9]{2}"
URL_PATH = re.compile(rf"(?:{URL_COMPONENT_CHAR})*")
URL_QUERY_OR_FRAGMENT = re.compile(rf"(?:{URL_COMPONENT_CHAR}|\?)*")


def read_snapshot_date():
    with open(SNAPSHOT_JSON, encoding="utf-8") as stream:
        snapshot_date = date.fromisoformat(json.load(stream)["research_date"])
    with open(ACTIVITY_CSV, newline="", encoding="utf-8") as stream:
        for evidence in csv.DictReader(stream):
            if date.fromisoformat(evidence["evidence_date"]) > snapshot_date:
                raise SystemExit(
                    f"{evidence['firm']} evidence dated {evidence['evidence_date']} "
                    f"is newer than the research snapshot {snapshot_date}."
                )
    return snapshot_date


def evidence_windows(snapshot_date):
    recent_start = snapshot_date - relativedelta(years=1) + relativedelta(days=1)
    prior_start = snapshot_date - relativedelta(years=2) + relativedelta(days=1)
    return (
        f"Recent activity: {recent_start} to {snapshot_date}. "
        f"Prior deal-flow window: {prior_start} to {recent_start - relativedelta(days=1)}. "
        f"Slower facts: dated on or after {snapshot_date - relativedelta(years=3)}, or live descriptions."
    )


def weighted_total(scores, weights=WEIGHTS):
    """Combine 0-3 dimension scores into a 0-100 total."""
    return sum(weights[d] * scores[d] / MAX_SCORE for d in weights)


def trigger_score(row):
    """Sum the trigger parts, capped at MAX_SCORE."""
    return min(MAX_SCORE, sum(int(row[col]) for col in TRIGGER_PARTS))


def evidence_items(row, weights=WEIGHTS):
    """Yield (source tag, score, max) for everything that needs evidence.

    Directly scored dimensions use their own name as the tag. Trigger is
    checked part by part, because that is where the evidence attaches.
    """
    for dim in weights:
        if dim != "trigger":
            yield dim, int(row[f"score_{dim}"]), MAX_SCORE
    for col, (tag, cap) in TRIGGER_PARTS.items():
        yield tag, int(row[col]), cap


def is_source_url(url):
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
        return False
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or "@" in parsed.netloc:
            return False
        if ":" in parsed.netloc and parsed.port is None:
            return False
        hostname = parsed.hostname.removesuffix(".").encode("idna").decode("ascii").lower()
    except ValueError:
        return False
    labels = hostname.split(".")
    return (
        len(hostname) <= 253 and len(labels) >= 2
        and all(HOST_LABEL.fullmatch(label) for label in labels)
        and bool(HOST_TLD.fullmatch(labels[-1]))
        and bool(URL_PATH.fullmatch(parsed.path))
        and bool(URL_QUERY_OR_FRAGMENT.fullmatch(parsed.query))
        and bool(URL_QUERY_OR_FRAGMENT.fullmatch(parsed.fragment))
    )


def parse_sources(text):
    """Turn 'deal_flow: url ; url | trigger: url' into {dimension: [urls]}."""
    sources = {}
    for block in filter(None, (b.strip() for b in (text or "").split("|"))):
        dim, _, urls = block.partition(":")
        links = (url.strip() for url in urls.split(";"))
        sources[dim.strip()] = [url for url in links if is_source_url(url)]
    return sources


def check_row(row, weights=WEIGHTS):
    """Return a list of rule breaches for one firm. Empty means the row is valid.

    The rule from the brief: every score above 0 needs at least one source URL,
    and anything that cannot be sourced scores 0 and is listed as unverified.
    """
    problems = []
    sources = parse_sources(row["sources"])
    unverified = set(filter(None, row.get("unverified", "").split(";")))
    for tag, score, cap in evidence_items(row, weights):
        if not 0 <= score <= cap:
            problems.append(f"{tag} score {score} is outside 0-{cap}")
        if score > 0 and not sources.get(tag):
            problems.append(f"{tag} scores {score} with no source URL")
        if score == 0 and tag not in unverified:
            problems.append(f"{tag} scores 0 but is not marked unverified")
    # Unscored text can cite factual premises (names, systems), so it needs sources too.
    for col in TEXT_FACTS:
        if row.get(col, "").strip() and not sources.get(col):
            problems.append(f"{col} is filled in with no source URL")
    return problems


def rank(rows, weights=WEIGHTS):
    """Attach score_trigger and total_score, and return rows sorted best first.

    Ties break on deal flow, then on firm name, so the order never depends on
    the order of rows in the CSV.
    """
    for row in rows:
        row["score_trigger"] = str(trigger_score(row))
        scores = {d: int(row[f"score_{d}"]) for d in weights}
        row["total_score"] = f"{weighted_total(scores, weights):.1f}"
    return sorted(
        rows,
        key=lambda r: (-float(r["total_score"]), -int(r["score_deal_flow"]), r["firm"]),
    )


SOURCE_LABELS = {
    "segment": "Segment",
    "size": "Size",
    "deal_flow": "UK deal flow",
    "operating_breadth": "Operating breadth",
    "trigger_event": "Trigger: event",
    "active_capital": "Trigger: active capital",
    "data_hire": "Trigger: data hire",
    "warm_path": "Warm path",
    "first_move": "First move",
    "systems": "Systems",
    "activity_context": "Context (not scored)",
}


def link_label(url):
    """Short, readable link text: the site name without 'www.'."""
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


def sources_markdown(ranked, snapshot_date=None):
    """Render every firm's evidence as a readable page, in rank order.

    Generated from the CSV on every run, so it cannot drift from the scores.
    """
    scores = {"trigger_event": "trigger_event", "active_capital": "trigger_active_capital",
              "data_hire": "trigger_data_hire"}
    lines = [
        "# Sources",
        "",
        "Recorded evidence by firm, in rank order. The first "
        f"{min(PAGE_TOP_N, len(ranked))} firms are on the one-page PDF.",
        "",
        "Generated by `score.py` from [data/uk_targets.csv](data/uk_targets.csv) on every run. "
        "Do not edit by hand. Links are recorded citations, not independently verified by the script. "
        "Fit notes are analyst assessments; first moves are illustrative, not evidence "
        "of a firm's needs, contacts available to the author, or outreach results.",
        "",
    ]
    if snapshot_date is not None:
        lines += [
            evidence_windows(snapshot_date),
            "",
            "See the [activity evidence log](data/activity_evidence.csv) for dated transaction and trigger notes.",
            "",
        ]
    for i, row in enumerate(ranked, start=1):
        if i == PAGE_TOP_N + 1:
            lines += ["---", "", "## Not on the page", ""]
        sources = parse_sources(row["sources"])
        lines += [f"### {i}. {row['firm']} ({row['total_score']})", ""]
        lines.append(f"- **Fit assessment:** {row['why_fit']}")
        lines.append(f"- **Recorded trigger:** {row['trigger']}")
        if row.get("first_move"):
            lines.append(f"- **Illustrative first move:** {row['first_move']}")
        if row.get("systems"):
            lines.append(f"- **Systems:** {row['systems']}")
        lines += ["", "| Evidence | Score | Sources |", "|---|---|---|"]
        for tag, label in SOURCE_LABELS.items():
            urls = sources.get(tag, [])
            if tag == "activity_context":
                score = "text" if urls else ""
            elif tag in TEXT_FACTS:
                score = "text" if row.get(tag) else ""
            elif tag in scores:
                score = row[scores[tag]]
            else:
                score = row[f"score_{tag}"]
            if not score:
                continue
            links = ", ".join(f"[{link_label(u)}]({u})" for u in urls) or "unverified"
            lines.append(f"| {label} | {score} | {links} |")
        lines.append("")
    return "\n".join(lines)


def main():
    assert sum(WEIGHTS.values()) == 100, "weights must sum to 100"
    snapshot_date = read_snapshot_date()

    with open(TARGETS_CSV, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        fields = reader.fieldnames
        rows = list(reader)

    errors = {r["firm"]: check_row(r) for r in rows}
    errors = {firm: p for firm, p in errors.items() if p}
    if errors:
        for firm, problems in errors.items():
            print(f"{firm}: " + "; ".join(problems))
        raise SystemExit("Evidence rule broken. Fix the CSV before ranking.")

    ranked = rank(rows)

    # Write the totals back so the CSV is complete on its own, then a ranked copy.
    with open(TARGETS_CSV, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(ranked)

    os.makedirs(os.path.dirname(RANKED_CSV), exist_ok=True)
    with open(RANKED_CSV, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["rank", "research_date"] + fields)
        writer.writeheader()
        for i, row in enumerate(ranked, start=1):
            writer.writerow({"rank": i, "research_date": snapshot_date.isoformat(), **row})

    with open(SOURCES_MD, "w", encoding="utf-8") as fh:
        fh.write(sources_markdown(ranked, snapshot_date))

    print(f"Ranked {len(ranked)} firms -> {RANKED_CSV}")
    print(f"Sources page -> {SOURCES_MD}\n")
    for i, row in enumerate(ranked, start=1):
        print(f"{i:>2}  {row['total_score']:>5}  {row['firm']}")


if __name__ == "__main__":
    main()
