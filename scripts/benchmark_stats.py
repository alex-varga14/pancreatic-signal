"""Benchmark statistics the comparable-eval bundle does not yet report.

``metrics``   - recall (the primary measure), precision, specificity and F1 for
                ``should_flag`` at a threshold, each with a seeded bootstrap 95%
                confidence interval; recall within each label, stratum and bucket;
                and the result with "unsure" cases left out.
``agreement`` - Cohen's kappa and raw agreement between two labelers, per label
                and for ``should_flag``, plus the list of reports they disagree on.

Inputs are the label JSONL written by ``scripts/labeling_sheet.py import`` and a
prediction JSONL in the format of ``docs/examples/benchmark-prediction-template.jsonl``
(``report_id`` + ``score``). Standard library only.

Usage::

    python scripts/benchmark_stats.py metrics --labels labels.jsonl \\
        --predictions system_a.jsonl --threshold 0.2 --split-file strata.csv --split test
    python scripts/benchmark_stats.py agreement --labels-a labels_alex.jsonl \\
        --labels-b labels_clinician.jsonl
"""

from __future__ import annotations

import argparse
import csv
import json
import random
from collections.abc import Callable, Sequence
from pathlib import Path

LABEL_FIELDS = (
    "suspicious_pancreatic_malignancy",
    "high_risk_pancreatic_abnormality",
    "action_worthy_followup",
    "should_escalate",
)
DEFAULT_BOOTSTRAP = 2000
DEFAULT_SEED = 20261212


def read_jsonl(path: Path) -> list[dict[str, object]]:
    with path.open("r", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def should_flag(label: dict[str, object]) -> bool:
    return any(bool(label.get(name)) for name in LABEL_FIELDS)


def safe_ratio(numerator: float, denominator: float) -> float | None:
    return numerator / denominator if denominator else None


def confusion(pairs: Sequence[tuple[bool, bool]]) -> dict[str, int]:
    counts = {"tp": 0, "fp": 0, "tn": 0, "fn": 0}
    for truth, predicted in pairs:
        key = ("t" if truth == predicted else "f") + ("p" if predicted else "n")
        counts[key] += 1
    return counts


def recall(pairs: Sequence[tuple[bool, bool]]) -> float | None:
    c = confusion(pairs)
    return safe_ratio(c["tp"], c["tp"] + c["fn"])


def precision(pairs: Sequence[tuple[bool, bool]]) -> float | None:
    c = confusion(pairs)
    return safe_ratio(c["tp"], c["tp"] + c["fp"])


def specificity(pairs: Sequence[tuple[bool, bool]]) -> float | None:
    c = confusion(pairs)
    return safe_ratio(c["tn"], c["tn"] + c["fp"])


def f1(pairs: Sequence[tuple[bool, bool]]) -> float | None:
    p, r = precision(pairs), recall(pairs)
    if p is None or r is None or p + r == 0:
        return None
    return 2 * p * r / (p + r)


METRICS: dict[str, Callable[[Sequence[tuple[bool, bool]]], float | None]] = {
    "recall": recall,
    "precision": precision,
    "specificity": specificity,
    "f1": f1,
}


def percentile(sorted_values: list[float], q: float) -> float:
    if not sorted_values:
        raise ValueError("no values")
    position = q * (len(sorted_values) - 1)
    lower = int(position)
    upper = min(lower + 1, len(sorted_values) - 1)
    weight = position - lower
    return sorted_values[lower] * (1 - weight) + sorted_values[upper] * weight


def bootstrap_ci(
    pairs: Sequence[tuple[bool, bool]],
    metric: Callable[[Sequence[tuple[bool, bool]]], float | None],
    *,
    resamples: int = DEFAULT_BOOTSTRAP,
    seed: int = DEFAULT_SEED,
) -> dict[str, float | None]:
    """Percentile bootstrap over cases. Resamples where the metric is undefined are skipped."""
    point = metric(pairs)
    if not pairs or point is None:
        return {"value": point, "ci_low": None, "ci_high": None}
    rng = random.Random(seed)
    n = len(pairs)
    values: list[float] = []
    for _ in range(resamples):
        sample = [pairs[rng.randrange(n)] for _ in range(n)]
        value = metric(sample)
        if value is not None:
            values.append(value)
    values.sort()
    if not values:
        return {"value": point, "ci_low": None, "ci_high": None}
    return {
        "value": point,
        "ci_low": percentile(values, 0.025),
        "ci_high": percentile(values, 0.975),
    }


def load_split(path: Path | None, split: str | None) -> set[str] | None:
    if path is None or split is None:
        return None
    with path.open("r", encoding="utf-8", newline="") as handle:
        return {row["report_id"] for row in csv.DictReader(handle) if row.get("split") == split}


def compute_metrics(
    labels: list[dict[str, object]],
    predictions: list[dict[str, object]],
    *,
    threshold: float,
    keep_ids: set[str] | None = None,
    resamples: int = DEFAULT_BOOTSTRAP,
    seed: int = DEFAULT_SEED,
) -> dict[str, object]:
    scores = {str(item["report_id"]): float(item["score"]) for item in predictions}  # type: ignore[arg-type]
    rows = [label for label in labels if keep_ids is None or str(label["report_id"]) in keep_ids]
    missing = sorted(
        str(label["report_id"]) for label in rows if str(label["report_id"]) not in scores
    )
    if missing:
        raise ValueError(
            f"{len(missing)} labeled report(s) have no prediction, for example {missing[:3]}"
        )

    def pairs_for(subset: list[dict[str, object]]) -> list[tuple[bool, bool]]:
        return [
            (should_flag(label), scores[str(label["report_id"])] >= threshold) for label in subset
        ]

    all_pairs = pairs_for(rows)
    confident = [label for label in rows if not label.get("unsure")]

    def group_recall(key: str) -> dict[str, dict[str, object]]:
        groups: dict[str, list[dict[str, object]]] = {}
        for label in rows:
            groups.setdefault(str(label.get(key) or "unassigned"), []).append(label)
        result = {}
        for name, members in sorted(groups.items()):
            pairs = pairs_for(members)
            positives = sum(1 for truth, _ in pairs if truth)
            result[name] = {"cases": len(members), "positives": positives, "recall": recall(pairs)}
        return result

    per_label = {}
    for name in LABEL_FIELDS:
        members = [label for label in rows if label.get(name)]
        pairs = pairs_for(members)
        per_label[name] = {
            "positives": len(members),
            "flagged": sum(1 for _, predicted in pairs if predicted),
            "recall": bootstrap_ci(pairs, recall, resamples=resamples, seed=seed),
        }

    return {
        "threshold": threshold,
        "cases": len(rows),
        "positives": sum(1 for truth, _ in all_pairs if truth),
        "confusion": confusion(all_pairs),
        "should_flag": {
            name: bootstrap_ci(all_pairs, fn, resamples=resamples, seed=seed)
            for name, fn in METRICS.items()
        },
        "should_flag_without_unsure": {
            "cases": len(confident),
            "recall": bootstrap_ci(pairs_for(confident), recall, resamples=resamples, seed=seed),
        },
        "recall_within_label": per_label,
        "recall_by_stratum": group_recall("cohort"),
        "recall_by_bucket": group_recall("benchmark_bucket"),
        "bootstrap": {"resamples": resamples, "seed": seed, "interval": "percentile 95%"},
    }


def cohens_kappa(a: Sequence[bool], b: Sequence[bool]) -> float | None:
    if len(a) != len(b) or not a:
        return None
    n = len(a)
    observed = sum(1 for x, y in zip(a, b) if x == y) / n
    pa, pb = sum(a) / n, sum(b) / n
    expected = pa * pb + (1 - pa) * (1 - pb)
    if expected == 1:
        return 1.0 if observed == 1 else None
    return (observed - expected) / (1 - expected)


def compute_agreement(
    labels_a: list[dict[str, object]], labels_b: list[dict[str, object]]
) -> dict[str, object]:
    by_a = {str(item["report_id"]): item for item in labels_a}
    by_b = {str(item["report_id"]): item for item in labels_b}
    shared = sorted(set(by_a) & set(by_b))
    fields: dict[str, Callable[[dict[str, object]], bool]] = {
        name: (lambda item, name=name: bool(item.get(name))) for name in LABEL_FIELDS
    }
    fields["should_flag"] = should_flag

    per_field = {}
    disagreements: dict[str, list[str]] = {}
    for name, getter in fields.items():
        a = [getter(by_a[report_id]) for report_id in shared]
        b = [getter(by_b[report_id]) for report_id in shared]
        per_field[name] = {
            "kappa": cohens_kappa(a, b),
            "raw_agreement": safe_ratio(sum(1 for x, y in zip(a, b) if x == y), len(shared)),
            "positives_a": sum(a),
            "positives_b": sum(b),
        }
        for report_id, x, y in zip(shared, a, b):
            if x != y:
                disagreements.setdefault(report_id, []).append(name)

    return {
        "shared_reports": len(shared),
        "only_in_a": len(set(by_a) - set(by_b)),
        "only_in_b": len(set(by_b) - set(by_a)),
        "per_field": per_field,
        "disagreements": [
            {"report_id": report_id, "fields": names}
            for report_id, names in sorted(disagreements.items())
        ],
    }


def fmt(value: object) -> str:
    return "n/a" if value is None else f"{value:.3f}"  # type: ignore[str-format]


def print_metrics(summary: dict[str, object]) -> None:
    flag = summary["should_flag"]  # type: ignore[index]
    print(
        f"{summary['cases']} cases, {summary['positives']} positive, threshold {summary['threshold']}"
    )
    for name, stats in flag.items():  # type: ignore[union-attr]
        print(
            f"  {name:<12} {fmt(stats['value'])}  (95% CI {fmt(stats['ci_low'])} to {fmt(stats['ci_high'])})"
        )
    for name, stats in summary["recall_within_label"].items():  # type: ignore[union-attr]
        r = stats["recall"]
        print(f"  recall within {name}: {fmt(r['value'])} of {stats['positives']}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Bootstrap metrics and labeler agreement for the benchmark."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    metrics = sub.add_parser("metrics")
    metrics.add_argument("--labels", type=Path, required=True)
    metrics.add_argument("--predictions", type=Path, required=True)
    metrics.add_argument("--threshold", type=float, default=0.2)
    metrics.add_argument("--split-file", type=Path, help="strata.csv from the sampler")
    metrics.add_argument("--split", choices=("dev", "test"))
    metrics.add_argument("--resamples", type=int, default=DEFAULT_BOOTSTRAP)
    metrics.add_argument("--seed", type=int, default=DEFAULT_SEED)
    metrics.add_argument("--json-out", type=Path)

    agreement = sub.add_parser("agreement")
    agreement.add_argument("--labels-a", type=Path, required=True)
    agreement.add_argument("--labels-b", type=Path, required=True)
    agreement.add_argument("--json-out", type=Path)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.command == "metrics":
        summary = compute_metrics(
            read_jsonl(args.labels),
            read_jsonl(args.predictions),
            threshold=args.threshold,
            keep_ids=load_split(args.split_file, args.split),
            resamples=args.resamples,
            seed=args.seed,
        )
        print_metrics(summary)
    else:
        summary = compute_agreement(read_jsonl(args.labels_a), read_jsonl(args.labels_b))
        print(f"{summary['shared_reports']} reports labeled by both")
        for name, stats in summary["per_field"].items():  # type: ignore[union-attr]
            print(
                f"  {name:<34} kappa {fmt(stats['kappa'])}  agreement {fmt(stats['raw_agreement'])}"
            )
        print(f"  {len(summary['disagreements'])} report(s) to talk through")  # type: ignore[arg-type]
    if args.json_out:
        args.json_out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
