"""Turn sampled reports into a labeling spreadsheet, and the filled sheet back into labels.

``export`` writes a CSV that opens in any spreadsheet app: one row per report, the
report text, and empty columns for the four labels plus the label-guide v2 fields
(``unsure``, ``driving_phrase``, ``benchmark_bucket``, ``notes``, ``labeler``).

``import`` reads the filled CSV back, checks every row, and writes the label JSONL
that ``scripts/run_external_eval.py`` and ``scripts/benchmark_stats.py`` read.
Checks: every label is a yes/no value, a ``driving_phrase`` is present for every
row with a "yes" and appears word for word in the report text, buckets come from
the label guide, and each report appears once.

Like the sampler, this runs locally. Keep both files out of the repository when
they hold MIMIC text.

Usage::

    python scripts/labeling_sheet.py export --reports reports.jsonl --strata strata.csv \\
        --split test --out labeling_test_alex.csv --labeler alex
    python scripts/labeling_sheet.py import --sheet labeling_test_alex.csv \\
        --reports reports.jsonl --out labels_alex.jsonl
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path

LABEL_FIELDS = (
    "suspicious_pancreatic_malignancy",
    "high_risk_pancreatic_abnormality",
    "action_worthy_followup",
    "should_escalate",
)
BUCKETS = (
    "explicit malignancy",
    "secondary signs",
    "follow-up only",
    "pancreatitis confounder",
    "post-surgical or historical",
    "negative control",
)
SHEET_COLUMNS = (
    "report_id",
    "case_id",
    "stratum",
    "report_text",
    *LABEL_FIELDS,
    "unsure",
    "driving_phrase",
    "benchmark_bucket",
    "notes",
    "labeler",
)
TRUE_VALUES = {"y", "yes", "true", "t", "1"}
FALSE_VALUES = {"n", "no", "false", "f", "0"}


class SheetError(ValueError):
    """Raised when a filled sheet has rows that cannot become labels."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = problems


def read_jsonl(path: Path) -> list[dict[str, object]]:
    with path.open("r", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def read_strata(path: Path | None) -> dict[str, dict[str, str]]:
    if path is None:
        return {}
    with path.open("r", encoding="utf-8", newline="") as handle:
        return {row["report_id"]: row for row in csv.DictReader(handle)}


def normalize_space(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def parse_bool(value: str, *, allow_blank: bool = False) -> bool | None:
    cleaned = (value or "").strip().lower()
    if cleaned in TRUE_VALUES:
        return True
    if cleaned in FALSE_VALUES:
        return False
    if allow_blank and cleaned == "":
        return None
    raise ValueError(f"expected yes or no, got {value!r}")


def export_sheet(
    reports: list[dict[str, object]],
    strata: dict[str, dict[str, str]],
    *,
    out_path: Path,
    split: str | None = None,
    labeler: str = "",
) -> int:
    rows = 0
    csv.field_size_limit(sys.maxsize)
    with out_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=SHEET_COLUMNS)
        writer.writeheader()
        for report in reports:
            report_id = str(report["report_id"])
            stratum_row = strata.get(report_id, {})
            if split and stratum_row.get("split") != split:
                continue
            writer.writerow(
                {
                    "report_id": report_id,
                    "case_id": report.get("case_id", ""),
                    "stratum": stratum_row.get("stratum", ""),
                    "report_text": report.get("report_text", ""),
                    "labeler": labeler,
                }
            )
            rows += 1
    return rows


def import_sheet(
    sheet_path: Path, reports: list[dict[str, object]] | None = None
) -> list[dict[str, object]]:
    texts = {str(item["report_id"]): str(item.get("report_text", "")) for item in reports or []}
    problems: list[str] = []
    labels: list[dict[str, object]] = []
    seen: set[str] = set()
    csv.field_size_limit(sys.maxsize)

    with sheet_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = [
            column
            for column in ("report_id", "case_id", *LABEL_FIELDS)
            if column not in (reader.fieldnames or [])
        ]
        if missing:
            raise SheetError([f"sheet is missing columns: {', '.join(missing)}"])

        for line_number, row in enumerate(reader, start=2):
            report_id = (row.get("report_id") or "").strip()
            where = f"row {line_number} ({report_id or 'no report_id'})"
            if not report_id:
                problems.append(f"{where}: report_id is empty")
                continue
            if report_id in seen:
                problems.append(f"{where}: report_id appears more than once")
                continue
            seen.add(report_id)

            values: dict[str, bool] = {}
            for name in LABEL_FIELDS:
                try:
                    values[name] = bool(parse_bool(row.get(name, "")))
                except ValueError as exc:
                    problems.append(f"{where}: {name} {exc}")
            try:
                unsure = bool(parse_bool(row.get("unsure", ""), allow_blank=True))
            except ValueError as exc:
                problems.append(f"{where}: unsure {exc}")
                unsure = False

            bucket = (row.get("benchmark_bucket") or "").strip().lower()
            if bucket and bucket not in BUCKETS:
                problems.append(
                    f"{where}: benchmark_bucket {bucket!r} is not one of {', '.join(BUCKETS)}"
                )

            phrase = (row.get("driving_phrase") or "").strip()
            if any(values.values()) and not phrase:
                problems.append(f"{where}: a 'yes' label needs the driving_phrase that caused it")
            report_text = texts.get(report_id, row.get("report_text") or "")
            if (
                phrase
                and report_text
                and normalize_space(phrase) not in normalize_space(report_text)
            ):
                problems.append(f"{where}: driving_phrase does not appear in the report text")

            if len(values) != len(LABEL_FIELDS):
                continue
            label: dict[str, object] = {
                "report_id": report_id,
                "case_id": (row.get("case_id") or "").strip() or report_id,
                **values,
                "notes": (row.get("notes") or "").strip() or None,
                "cohort": (row.get("stratum") or "").strip() or None,
                "benchmark_bucket": bucket or None,
                "unsure": unsure,
                "driving_phrase": phrase or None,
                "labeler": (row.get("labeler") or "").strip() or None,
            }
            labels.append(label)

    if problems:
        raise SheetError(problems)
    return labels


def write_jsonl(records: list[dict[str, object]], path: Path) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export a labeling sheet or import a filled one.")
    sub = parser.add_subparsers(dest="command", required=True)

    export = sub.add_parser("export", help="Write an empty labeling CSV from reports JSONL.")
    export.add_argument("--reports", type=Path, required=True)
    export.add_argument(
        "--strata", type=Path, help="strata.csv from the sampler, for stratum and split columns"
    )
    export.add_argument("--split", choices=("dev", "test"), help="Only export one split")
    export.add_argument("--labeler", default="", help="Short labeler id written on every row")
    export.add_argument("--out", type=Path, required=True)

    imp = sub.add_parser("import", help="Check a filled CSV and write labels JSONL.")
    imp.add_argument("--sheet", type=Path, required=True)
    imp.add_argument(
        "--reports",
        type=Path,
        help="reports.jsonl, to check driving phrases against the original text",
    )
    imp.add_argument("--out", type=Path, required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.command == "export":
        count = export_sheet(
            read_jsonl(args.reports),
            read_strata(args.strata),
            out_path=args.out,
            split=args.split,
            labeler=args.labeler,
        )
        print(f"Wrote {count} rows to {args.out}")
        return 0

    try:
        labels = import_sheet(args.sheet, read_jsonl(args.reports) if args.reports else None)
    except SheetError as exc:
        print(f"{len(exc.problems)} problem(s) in {args.sheet}:", file=sys.stderr)
        for problem in exc.problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    write_jsonl(labels, args.out)
    unsure = sum(1 for label in labels if label["unsure"])
    print(f"Wrote {len(labels)} labels to {args.out} ({unsure} marked unsure)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
