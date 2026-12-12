"""Tests for the MIMIC benchmark kit, run only on synthetic MIMIC-shaped files.

No real MIMIC text is used or needed: the fixtures below are invented reports
written in the column layout of MIMIC-IV-Note ``radiology`` and ``radiology_detail``.
"""

from __future__ import annotations

import csv
import gzip
import importlib.util
import json
import random
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look the module up while building
    spec.loader.exec_module(module)
    return module


sampler = _load("sample_mimic_radiology")
sheet = _load("labeling_sheet")
stats = _load("benchmark_stats")
rules = _load("score_reports_rules")

TEMPLATES = {
    "pancreas_mention": [
        "Findings: Ill-defined hypoattenuating pancreatic head mass with upstream duct dilation. Impression: Suspicious for pancreatic neoplasm. Recommend EUS.",
        "Findings: Double duct sign with focal pancreatic atrophy. Impression: Recommend MRCP.",
        "Findings: 9 mm indeterminate pancreatic body lesion. Impression: Short-interval follow-up MRI recommended.",
    ],
    "hard_case": [
        "Findings: No focal pancreatic mass. Liver and spleen are normal. Impression: No acute process.",
        "Findings: Peripancreatic fat stranding compatible with acute pancreatitis. Impression: Acute pancreatitis.",
        "Findings: Status post Whipple procedure with expected postoperative change. Impression: No recurrence.",
        "Findings: 6 mm pancreatic tail cyst, likely side-branch IPMN, stable. Impression: Stable.",
    ],
    "other_abdomen": [
        "Findings: Simple hepatic cyst. Kidneys are unremarkable. Impression: No acute abnormality.",
        "Findings: Uncomplicated sigmoid diverticulitis. Impression: Diverticulitis.",
    ],
}
EXAMS = [
    ("CT ABD & PELVIS WITH CONTRAST", True),
    ("MR ABDOMEN W/WO CONTRAST", True),
    ("MRCP", True),
    ("CT CHEST W/CONTRAST", False),
    ("CT GUIDED BIOPSY ABDOMEN", False),
    ("US ABD LIMIT, SINGLE ORGAN", False),
]


def make_synthetic_rows(
    count: int = 400, seed: int = 7
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    rng = random.Random(seed)
    radiology, detail = [], []
    kinds = list(TEMPLATES)
    for index in range(count):
        note_id = f"{10000000 + index}-RR-{index % 7}"
        kind = kinds[index % len(kinds)]
        text = rng.choice(TEMPLATES[kind]) + f" Synthetic case {index}."
        exam_name, _ = EXAMS[index % len(EXAMS)] if index % 5 == 4 else EXAMS[index % 3]
        radiology.append(
            {
                "note_id": note_id,
                "subject_id": str(20000000 + index // 3),
                "hadm_id": "",
                "note_type": "RR",
                "note_seq": str(index % 7),
                "charttime": f"2180-0{1 + index % 9}-1{index % 9} 10:15:00",
                "storetime": "",
                "text": text,
            }
        )
        detail.append(
            {
                "note_id": note_id,
                "subject_id": radiology[-1]["subject_id"],
                "field_name": "exam_name",
                "field_value": exam_name,
                "field_ordinal": "1",
            }
        )
        detail.append(
            {
                "note_id": note_id,
                "subject_id": radiology[-1]["subject_id"],
                "field_name": "cpt_code",
                "field_value": "74177",
                "field_ordinal": "1",
            }
        )
    return radiology, detail


def write_gz_csv(path: Path, rows: list[dict[str, str]]) -> None:
    with gzip.open(path, "wt", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


SMALL_SIZES = {"pancreas_mention": 40, "random_abdomen": 30, "hard_case": 20}


# --- sampler -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("exam_name", "expected"),
    [
        ("CT ABD & PELVIS WITH CONTRAST", "CT"),
        ("MR ABDOMEN W/WO CONTRAST", "MRI"),
        ("MRCP", "MRI"),
        ("CTA ABDOMEN", "CT"),
        ("CT CHEST W/CONTRAST", None),
        ("CT GUIDED BIOPSY ABDOMEN", None),
        ("US ABD LIMIT, SINGLE ORGAN", None),
        ("", None),
    ],
)
def test_classify_exam(exam_name: str, expected: str | None) -> None:
    assert sampler.classify_exam(exam_name) == expected


def test_assign_stratum_flags_hard_cases() -> None:
    assert sampler.assign_stratum("No focal pancreatic mass.")[0] == "hard_case"
    assert (
        "post_surgical"
        in sampler.assign_stratum("Status post Whipple, pancreas remnant normal.")[1]
    )
    assert sampler.assign_stratum("Pancreatic head mass with duct cutoff.") == (
        "pancreas_mention",
        [],
    )
    assert sampler.assign_stratum("Simple renal cyst.") == ("other_abdomen", [])


def test_draw_sample_is_disjoint_sized_and_deterministic() -> None:
    radiology, detail = make_synthetic_rows()
    eligible = sampler.load_eligible_exams(detail)
    sample, population = sampler.draw_sample(radiology, eligible, seed=11, sizes=SMALL_SIZES)

    ids = [item.note_id for item in sample]
    assert len(ids) == len(set(ids)), "strata must not overlap"
    counts = {name: sum(1 for item in sample if item.stratum == name) for name in SMALL_SIZES}
    assert counts == SMALL_SIZES
    assert all(item.note_id in eligible for item in sample)
    assert population["eligible"] == len(eligible)

    shuffled = list(radiology)
    random.Random(3).shuffle(shuffled)
    again, _ = sampler.draw_sample(shuffled, eligible, seed=11, sizes=SMALL_SIZES)
    assert sorted(ids) == sorted(item.note_id for item in again), (
        "same seed must give the same sample in any row order"
    )

    other, _ = sampler.draw_sample(radiology, eligible, seed=12, sizes=SMALL_SIZES)
    assert sorted(ids) != sorted(item.note_id for item in other)


def test_random_stratum_draws_from_every_eligible_exam() -> None:
    radiology, detail = make_synthetic_rows()
    eligible = sampler.load_eligible_exams(detail)
    sample, _ = sampler.draw_sample(radiology, eligible, seed=5, sizes=SMALL_SIZES)
    random_kinds = {
        sampler.assign_stratum(item.text)[0] for item in sample if item.stratum == "random_abdomen"
    }
    assert "other_abdomen" in random_kinds and len(random_kinds) > 1


def test_split_is_stratified_and_sized() -> None:
    radiology, detail = make_synthetic_rows()
    sample, _ = sampler.draw_sample(
        radiology, sampler.load_eligible_exams(detail), seed=11, sizes=SMALL_SIZES
    )
    split = sampler.split_dev_test(sample, dev_size=18, seed=11)
    assert sum(1 for value in split.values() if value == "dev") == 18
    dev_by_stratum = {
        name: sum(1 for item in sample if item.stratum == name and split[item.note_id] == "dev")
        for name in SMALL_SIZES
    }
    assert dev_by_stratum == {"pancreas_mention": 8, "random_abdomen": 6, "hard_case": 4}
    assert split == sampler.split_dev_test(sample, dev_size=18, seed=11)


def test_guard_refuses_repository_paths(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        sampler.guard_output_dir(ROOT / "data" / "mimic")
    with pytest.raises(SystemExit):
        sampler.guard_output_dir(ROOT)
    sampler.guard_output_dir(ROOT / "artifacts" / "mimic")
    sampler.guard_output_dir(tmp_path / "outside")


# --- end to end on synthetic files ---------------------------------------------


def test_end_to_end_on_synthetic_gz_files(tmp_path: Path) -> None:
    radiology, detail = make_synthetic_rows()
    radiology_path, detail_path = (
        tmp_path / "radiology.csv.gz",
        tmp_path / "radiology_detail.csv.gz",
    )
    write_gz_csv(radiology_path, radiology)
    write_gz_csv(detail_path, detail)
    out_dir = tmp_path / "sample"

    assert (
        sampler.main(
            [
                "--radiology",
                str(radiology_path),
                "--detail",
                str(detail_path),
                "--out-dir",
                str(out_dir),
                "--pancreas-mention",
                "40",
                "--random-abdomen",
                "30",
                "--hard-case",
                "20",
                "--dev-size",
                "18",
            ]
        )
        == 0
    )

    manifest = json.loads((out_dir / "sample_manifest.json").read_text())
    assert manifest["sampled_counts"] == SMALL_SIZES
    assert manifest["split_counts"] == {"dev": 18, "test": 72}
    assert len(manifest["source_files"]["radiology"]["sha256"]) == 64

    reports = sheet.read_jsonl(out_dir / "reports.jsonl")
    assert len(reports) == 90
    assert {"report_id", "case_id", "report_datetime", "modality", "site", "report_text"} <= set(
        reports[0]
    )
    assert reports[0]["report_datetime"].endswith("Z")

    # System A scores the sample through the real rule engine.
    predictions = rules.score_reports(reports)
    assert len(predictions) == 90 and all(0.0 <= item["score"] <= 1.0 for item in predictions)

    # Export a test-split sheet, fill it the way a labeler would, import it back.
    sheet_path = tmp_path / "sheet.csv"
    strata = sheet.read_strata(out_dir / "strata.csv")
    assert sheet.export_sheet(reports, strata, out_path=sheet_path, split="test", labeler="a") == 72
    with sheet_path.open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    for row in rows:
        positive = "suspicious for pancreatic neoplasm" in row["report_text"].lower()
        row["suspicious_pancreatic_malignancy"] = "yes" if positive else "no"
        for name in sheet.LABEL_FIELDS[1:]:
            row[name] = "yes" if positive and name == "action_worthy_followup" else "no"
        row["driving_phrase"] = "Suspicious for pancreatic neoplasm" if positive else ""
        row["benchmark_bucket"] = "explicit malignancy" if positive else "negative control"
    with sheet_path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=sheet.SHEET_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    labels = sheet.import_sheet(sheet_path, reports)
    assert len(labels) == 72

    summary = stats.compute_metrics(labels, predictions, threshold=0.2, resamples=200)
    assert summary["cases"] == 72
    recall = summary["should_flag"]["recall"]
    assert recall["value"] is not None
    assert recall["ci_low"] <= recall["value"] <= recall["ci_high"]
    assert set(summary["recall_by_stratum"]) <= set(SMALL_SIZES)


# --- labeling sheet ------------------------------------------------------------


def _write_sheet(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=sheet.SHEET_COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({column: row.get(column, "") for column in sheet.SHEET_COLUMNS})


def _row(report_id: str, text: str, **overrides: str) -> dict[str, str]:
    row = {
        "report_id": report_id,
        "case_id": "C",
        "report_text": text,
        **{name: "no" for name in sheet.LABEL_FIELDS},
    }
    row.update(overrides)
    return row


def test_import_accepts_v2_fields(tmp_path: Path) -> None:
    path = tmp_path / "s.csv"
    _write_sheet(
        path,
        [
            _row(
                "R1",
                "Double duct sign.  Recommend EUS.",
                high_risk_pancreatic_abnormality="Y",
                unsure="yes",
                driving_phrase="double duct sign",
                benchmark_bucket="Secondary signs",
            ),
            _row("R2", "Status post Whipple.", benchmark_bucket="post-surgical or historical"),
        ],
    )
    labels = sheet.import_sheet(path)
    assert labels[0]["high_risk_pancreatic_abnormality"] is True
    assert labels[0]["unsure"] is True
    assert labels[0]["benchmark_bucket"] == "secondary signs"
    assert (
        labels[1]["unsure"] is False
        and labels[1]["benchmark_bucket"] == "post-surgical or historical"
    )


def test_import_reports_every_problem(tmp_path: Path) -> None:
    path = tmp_path / "s.csv"
    _write_sheet(
        path,
        [
            _row("R1", "Pancreatic mass.", suspicious_pancreatic_malignancy="yes"),
            _row("R2", "Pancreatic mass.", suspicious_pancreatic_malignancy="maybe"),
            _row("R3", "Pancreatic mass.", should_escalate="yes", driving_phrase="duct cutoff"),
            _row("R4", "Normal.", benchmark_bucket="other"),
            _row("R4", "Normal."),
        ],
    )
    with pytest.raises(sheet.SheetError) as excinfo:
        sheet.import_sheet(path)
    text = "\n".join(excinfo.value.problems)
    assert "R1" in text and "driving_phrase" in text
    assert "R2" in text and "expected yes or no" in text
    assert "R3" in text and "does not appear" in text
    assert "R4" in text and "benchmark_bucket" in text
    assert "more than once" in text


# --- statistics ----------------------------------------------------------------


def test_cohens_kappa_matches_hand_calculation() -> None:
    # 10 cases: both yes 4, both no 4, a-only 1, b-only 1 -> po 0.8, pe 0.5, kappa 0.6
    a = [True] * 4 + [False] * 4 + [True, False]
    b = [True] * 4 + [False] * 4 + [False, True]
    assert stats.cohens_kappa(a, b) == pytest.approx(0.6)
    assert stats.cohens_kappa([True, False], [True, False]) == pytest.approx(1.0)
    assert stats.cohens_kappa([], []) is None


def test_agreement_lists_disagreements() -> None:
    base = {name: False for name in stats.LABEL_FIELDS}
    a = [
        {"report_id": "1", **base, "should_escalate": True},
        {"report_id": "2", **base},
        {"report_id": "3", **base},
    ]
    b = [{"report_id": "1", **base}, {"report_id": "2", **base}, {"report_id": "4", **base}]
    result = stats.compute_agreement(a, b)
    assert result["shared_reports"] == 2 and result["only_in_a"] == 1 and result["only_in_b"] == 1
    assert result["disagreements"] == [
        {"report_id": "1", "fields": ["should_escalate", "should_flag"]}
    ]


def test_metrics_bootstrap_and_unsure_handling() -> None:
    base = {name: False for name in stats.LABEL_FIELDS}
    labels, predictions = [], []
    for index in range(40):
        positive = index < 20
        labels.append(
            {
                "report_id": str(index),
                **base,
                "action_worthy_followup": positive,
                "unsure": index in (0, 1),
            }
        )
        flagged = positive and index not in (0, 1, 2, 3)  # misses 4 of 20 positives
        predictions.append({"report_id": str(index), "score": 0.9 if flagged else 0.05})
    summary = stats.compute_metrics(labels, predictions, threshold=0.2, resamples=500, seed=1)
    recall = summary["should_flag"]["recall"]
    assert recall["value"] == pytest.approx(0.8)
    assert 0.5 < recall["ci_low"] < 0.8 < recall["ci_high"] <= 1.0
    assert summary["should_flag"]["precision"]["value"] == pytest.approx(1.0)
    assert summary["should_flag_without_unsure"]["recall"]["value"] == pytest.approx(16 / 18)
    assert summary["recall_within_label"]["action_worthy_followup"]["positives"] == 20
    assert (
        stats.compute_metrics(labels, predictions, threshold=0.2, resamples=500, seed=1) == summary
    )


def test_metrics_requires_a_prediction_for_every_label() -> None:
    with pytest.raises(ValueError):
        stats.compute_metrics([{"report_id": "x", "should_escalate": True}], [], threshold=0.2)


# --- system A ------------------------------------------------------------------


def test_system_a_scores_demo_reports_and_records_freeze() -> None:
    reports = sheet.read_jsonl(ROOT / "data" / "examples" / "reports.jsonl")
    predictions = rules.score_reports(reports)
    assert [item["report_id"] for item in predictions] == [item["report_id"] for item in reports]
    by_id = {item["report_id"]: item for item in predictions}
    assert by_id["R-001"]["score"] > by_id["R-002"]["score"], (
        "explicit suspicion should outrank pancreatitis"
    )
    record = rules.freeze_record(score_mode="rules", report_count=len(predictions))
    assert record["rules_sha256"] == rules.rules_fingerprint() and len(record["rules_sha256"]) == 64
