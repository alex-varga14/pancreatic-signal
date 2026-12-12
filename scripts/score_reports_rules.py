"""Score a report JSONL with the deterministic rule engine (benchmark system A).

Writes one prediction per report in the format of
``docs/examples/benchmark-prediction-template.jsonl`` so the same files feed
``scripts/run_external_eval.py`` and ``scripts/benchmark_stats.py``. Also writes a
freeze record with the git commit and a SHA-256 of the rules file, so a published
result can always be traced to the exact rules that produced it.

Runs locally and never stores results in the case store. Usage::

    python scripts/score_reports_rules.py --reports reports.jsonl \\
        --out system_a_predictions.jsonl --score-mode rules
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API_ROOT = ROOT / "apps" / "api"
RULES_PATH = ROOT / "data" / "ontologies" / "pancreatic_signal_rules.json"

if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))


def rules_fingerprint(path: Path = RULES_PATH) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git_commit(root: Path = ROOT) -> str | None:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return completed.stdout.strip() or None


def git_is_dirty(root: Path = ROOT) -> bool | None:
    try:
        completed = subprocess.run(
            ["git", "status", "--porcelain", "--", "data/ontologies", "apps/api/app"],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return bool(completed.stdout.strip())


def score_reports(
    reports: list[dict[str, object]], *, score_mode: str = "rules"
) -> list[dict[str, object]]:
    from app.schemas.triage import ReportInput
    from app.services.triage_engine import triage_report

    predictions = []
    for report in reports:
        payload = ReportInput(
            report_id=str(report["report_id"]),
            case_id=str(report.get("case_id") or report["report_id"]),
            report_datetime=report.get("report_datetime") or "1970-01-01T00:00:00Z",
            modality=str(report.get("modality") or "unknown"),
            report_text=str(report.get("report_text") or ""),
            site=report.get("site"),  # type: ignore[arg-type]
        )
        result = triage_report(payload, persist=False)
        score = result.score
        if score_mode == "hybrid" and result.hybrid_analysis is not None:
            score = result.hybrid_analysis.calibrated_score
        predictions.append(
            {
                "report_id": result.report_id,
                "case_id": result.case_id,
                "score": score,
                "rationale_codes": result.rationale_codes,
                "notes": f"system A ({score_mode}), urgency {result.urgency}",
            }
        )
    return predictions


def freeze_record(*, score_mode: str, report_count: int) -> dict[str, object]:
    return {
        "system": "A",
        "description": "Deterministic rule engine as frozen for the benchmark",
        "score_mode": score_mode,
        "rules_file": str(RULES_PATH.relative_to(ROOT)),
        "rules_sha256": rules_fingerprint(),
        "git_commit": git_commit(),
        "engine_files_modified": git_is_dirty(),
        "reports_scored": report_count,
        "scored_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Score reports with the rule engine and record the frozen rules."
    )
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="Prediction JSONL to write")
    parser.add_argument("--score-mode", choices=("rules", "hybrid"), default="rules")
    parser.add_argument(
        "--freeze-out", type=Path, help="Freeze record path (default: next to --out)"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    with args.reports.open("r", encoding="utf-8") as handle:
        reports = [json.loads(line) for line in handle if line.strip()]
    predictions = score_reports(reports, score_mode=args.score_mode)
    with args.out.open("w", encoding="utf-8") as handle:
        for prediction in predictions:
            handle.write(json.dumps(prediction) + "\n")
    record = freeze_record(score_mode=args.score_mode, report_count=len(predictions))
    freeze_path = args.freeze_out or args.out.with_name(args.out.stem + ".freeze.json")
    freeze_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    if record["engine_files_modified"]:
        print(
            "Warning: rules or engine files have uncommitted changes; this is not a frozen baseline.",
            file=sys.stderr,
        )
    print(
        f"Scored {len(predictions)} reports -> {args.out} (rules sha256 {str(record['rules_sha256'])[:12]})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
