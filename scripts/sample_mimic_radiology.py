"""Draw the enriched MIMIC-IV-Note radiology sample for the open benchmark.

Runs entirely on the credentialed user's own machine. It reads the MIMIC-IV-Note
``radiology`` and ``radiology_detail`` CSV files (plain or ``.gz``), keeps CT and
MRI exams of the abdomen, pancreas or biliary tree, and draws three strata with a
fixed seed:

* ``random_abdomen``  - a plain random sample of every eligible exam, drawn first
  so it reflects real-world prevalence.
* ``hard_case``       - reports that mention the pancreas together with a known
  trap (negation, history, pancreatitis, cysts, post-surgical change).
* ``pancreas_mention`` - other reports that mention the pancreas.

Strata never overlap. Output is written in the repository's report JSONL format,
plus a manifest (seed, counts, eligible population per stratum, file hashes) and a
stratified dev/test split.

Data rules (PhysioNet Credentialed Health Data Use Agreement 1.5.0):

* Never send the report text to a cloud service, chat assistant or hosted API.
* Never commit the output to this or any public repository. The script refuses to
  write inside the repository except under the git-ignored ``artifacts/`` folder.
* Derived labels are shared back through PhysioNet under the same agreement.

Usage::

    python scripts/sample_mimic_radiology.py \\
        --radiology /secure/mimic-iv-note/radiology.csv.gz \\
        --detail /secure/mimic-iv-note/radiology_detail.csv.gz \\
        --out-dir /secure/pancreatic-signal-benchmark
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import heapq
import io
import json
import random
import re
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SAMPLER_VERSION = "1"
DEFAULT_SEED = 20261212
DEFAULT_SIZES = {"pancreas_mention": 250, "random_abdomen": 150, "hard_case": 100}
DEFAULT_DEV_SIZE = 100
SITE_LABEL = "MIMIC-IV-Note radiology (BIDMC)"

# Exam names in radiology_detail look like "CT ABD & PELVIS WITH CONTRAST" or
# "MR ABDOMEN W/WO CONTRAST" or "MRCP". Matching is case-insensitive.
MODALITY_PATTERNS = {
    "MRI": re.compile(r"\b(MR|MRI|MRCP)\b", re.IGNORECASE),
    "CT": re.compile(r"\b(CT|CTA)\b", re.IGNORECASE),
}
REGION_PATTERN = re.compile(
    r"\b(ABD|ABDOMEN|ABDOMINAL|PANC|PANCREAS|PANCREATIC|MRCP|LIVER|BILIARY|A/P)\b", re.IGNORECASE
)
EXCLUDE_EXAM_PATTERN = re.compile(
    r"\b(GUIDED|GUIDANCE|DRAINAGE|BIOPSY|ASPIRATION|PLACEMENT)\b", re.IGNORECASE
)

PANCREAS_PATTERN = re.compile(r"pancrea|\bipmn\b|\bpanin\b|double[- ]duct|ampull", re.IGNORECASE)
HARD_CASE_PATTERNS = {
    "negation": re.compile(
        r"\bno (evidence of )?(focal )?pancreatic (mass|lesion)|pancreas is (normal|unremarkable)",
        re.IGNORECASE,
    ),
    "history": re.compile(
        r"\b(history of|known|prior|previously|resected|status post|s/p)\b[^.]{0,60}pancrea",
        re.IGNORECASE,
    ),
    "pancreatitis": re.compile(r"pancreatitis", re.IGNORECASE),
    "cyst": re.compile(r"pancreatic[^.]{0,30}cyst|cyst[^.]{0,30}pancrea|\bipmn\b", re.IGNORECASE),
    "post_surgical": re.compile(
        r"whipple|pancreaticoduodenectomy|distal pancreatectomy|pancreatectomy", re.IGNORECASE
    ),
}


@dataclass
class EligibleExam:
    exam_name: str
    modality: str


@dataclass
class SampledReport:
    note_id: str
    subject_id: str
    charttime: str
    modality: str
    exam_name: str
    stratum: str
    hard_case_cues: list[str]
    text: str
    sort_key: float = field(default=0.0, repr=False)


def open_text(path: Path) -> io.TextIOBase:
    if path.suffix == ".gz":
        return io.TextIOWrapper(gzip.open(path, "rb"), encoding="utf-8", newline="")
    return path.open("r", encoding="utf-8", newline="")


def iter_csv(path: Path) -> Iterator[dict[str, str]]:
    csv.field_size_limit(sys.maxsize)
    with open_text(path) as handle:
        yield from csv.DictReader(handle)


def classify_exam(exam_name: str) -> str | None:
    """Return "CT" or "MRI" for eligible abdominal exams, otherwise None."""
    if not exam_name or EXCLUDE_EXAM_PATTERN.search(exam_name):
        return None
    if not REGION_PATTERN.search(exam_name):
        return None
    for modality, pattern in MODALITY_PATTERNS.items():
        if pattern.search(exam_name):
            return modality
    return None


def load_eligible_exams(detail_rows: Iterable[dict[str, str]]) -> dict[str, EligibleExam]:
    eligible: dict[str, EligibleExam] = {}
    for row in detail_rows:
        if (row.get("field_name") or "").strip().lower() != "exam_name":
            continue
        note_id = (row.get("note_id") or "").strip()
        exam_name = (row.get("field_value") or "").strip()
        modality = classify_exam(exam_name)
        if note_id and modality:
            eligible[note_id] = EligibleExam(exam_name=exam_name, modality=modality)
    return eligible


def hard_case_cues(text: str) -> list[str]:
    return [name for name, pattern in HARD_CASE_PATTERNS.items() if pattern.search(text)]


def assign_stratum(text: str) -> tuple[str, list[str]]:
    """Stratum a report would join if it is not drawn into the random stratum."""
    if not PANCREAS_PATTERN.search(text):
        return "other_abdomen", []
    cues = hard_case_cues(text)
    if cues:
        return "hard_case", cues
    return "pancreas_mention", []


class Reservoir:
    """Seeded reservoir that keeps the ``capacity`` items with the lowest random keys.

    Keeping the lowest keys (rather than classic Algorithm R) makes the final
    selection independent of read order, so a re-run on the same files with the
    same seed returns the same sample.
    """

    def __init__(self, capacity: int) -> None:
        self.capacity = capacity
        self._heap: list[tuple[float, str, SampledReport]] = []  # max-heap via negated keys
        self.seen = 0

    def offer(self, item: SampledReport) -> None:
        self.seen += 1
        if self.capacity <= 0:
            return
        entry = (-item.sort_key, item.note_id, item)
        if len(self._heap) < self.capacity:
            heapq.heappush(self._heap, entry)
        elif item.sort_key < -self._heap[0][0]:
            heapq.heapreplace(self._heap, entry)

    def sorted_items(self) -> list[SampledReport]:
        return sorted((entry[2] for entry in self._heap), key=lambda item: item.sort_key)


def stable_key(seed: int, salt: str, note_id: str) -> float:
    digest = hashlib.sha256(f"{seed}:{salt}:{note_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def draw_sample(
    radiology_rows: Iterable[dict[str, str]],
    eligible: dict[str, EligibleExam],
    *,
    seed: int,
    sizes: dict[str, int],
) -> tuple[list[SampledReport], dict[str, int]]:
    random_n = sizes["random_abdomen"]
    reservoirs = {
        "random_abdomen": Reservoir(random_n),
        # Oversample the enriched strata so removing random-stratum picks never leaves them short.
        "pancreas_mention": Reservoir(sizes["pancreas_mention"] + random_n),
        "hard_case": Reservoir(sizes["hard_case"] + random_n),
    }
    population = {"eligible": 0, "pancreas_mention": 0, "hard_case": 0, "other_abdomen": 0}

    for row in radiology_rows:
        note_id = (row.get("note_id") or "").strip()
        exam = eligible.get(note_id)
        text = row.get("text") or ""
        if exam is None or not text.strip():
            continue
        population["eligible"] += 1
        stratum, cues = assign_stratum(text)
        population[stratum] += 1
        base = {
            "note_id": note_id,
            "subject_id": (row.get("subject_id") or "").strip(),
            "charttime": (row.get("charttime") or "").strip(),
            "modality": exam.modality,
            "exam_name": exam.exam_name,
            "text": text,
        }
        reservoirs["random_abdomen"].offer(
            SampledReport(
                **base,
                stratum="random_abdomen",
                hard_case_cues=cues,
                sort_key=stable_key(seed, "random_abdomen", note_id),
            )
        )
        if stratum in ("pancreas_mention", "hard_case"):
            reservoirs[stratum].offer(
                SampledReport(
                    **base,
                    stratum=stratum,
                    hard_case_cues=cues,
                    sort_key=stable_key(seed, stratum, note_id),
                )
            )

    random_pick = reservoirs["random_abdomen"].sorted_items()
    taken = {item.note_id for item in random_pick}
    sample = list(random_pick)
    for stratum in ("hard_case", "pancreas_mention"):
        kept = [item for item in reservoirs[stratum].sorted_items() if item.note_id not in taken][
            : sizes[stratum]
        ]
        taken.update(item.note_id for item in kept)
        sample.extend(kept)
    return sample, population


def split_dev_test(sample: list[SampledReport], *, dev_size: int, seed: int) -> dict[str, str]:
    """Stratified split: each stratum gives the dev set its proportional share."""
    total = len(sample)
    if total == 0:
        return {}
    dev_size = min(dev_size, total)
    by_stratum: dict[str, list[SampledReport]] = {}
    for item in sample:
        by_stratum.setdefault(item.stratum, []).append(item)

    quotas = {name: dev_size * len(items) / total for name, items in by_stratum.items()}
    allocation = {name: int(quota) for name, quota in quotas.items()}
    leftovers = sorted(
        quotas, key=lambda name: (quotas[name] - allocation[name], name), reverse=True
    )
    for name in leftovers[: dev_size - sum(allocation.values())]:
        allocation[name] += 1

    split: dict[str, str] = {}
    rng = random.Random(seed)
    for name in sorted(by_stratum):
        items = sorted(by_stratum[name], key=lambda item: item.note_id)
        rng.shuffle(items)
        for index, item in enumerate(items):
            split[item.note_id] = "dev" if index < allocation[name] else "test"
    return split


def to_report_record(item: SampledReport) -> dict[str, str]:
    charttime = item.charttime.replace(" ", "T") if item.charttime else ""
    if charttime and not charttime.endswith("Z") and "+" not in charttime:
        charttime = f"{charttime}Z"
    return {
        "report_id": item.note_id,
        "case_id": item.subject_id or item.note_id,
        "report_datetime": charttime,
        "modality": item.modality,
        "site": SITE_LABEL,
        "report_text": item.text,
    }


def guard_output_dir(out_dir: Path, *, repo_root: Path = ROOT) -> None:
    """Refuse to write credentialed text anywhere it could be committed."""
    resolved = out_dir.expanduser().resolve()
    repo = repo_root.resolve()
    if resolved == repo or repo in resolved.parents:
        allowed = repo / "artifacts"
        if not (resolved == allowed or allowed in resolved.parents):
            raise SystemExit(
                f"Refusing to write MIMIC text inside the repository at {resolved}. "
                "Use a folder outside the repository, or one under artifacts/ (git-ignored)."
            )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_outputs(
    sample: list[SampledReport],
    population: dict[str, int],
    split: dict[str, str],
    *,
    out_dir: Path,
    seed: int,
    sizes: dict[str, int],
    source_files: dict[str, Path],
) -> dict[str, object]:
    out_dir.mkdir(parents=True, exist_ok=True)
    ordered = sorted(sample, key=lambda item: (item.stratum, item.note_id))
    reports_path = out_dir / "reports.jsonl"
    with reports_path.open("w", encoding="utf-8") as handle:
        for item in ordered:
            handle.write(json.dumps(to_report_record(item), ensure_ascii=False) + "\n")

    strata_path = out_dir / "strata.csv"
    with strata_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["report_id", "stratum", "split", "modality", "exam_name", "hard_case_cues"]
        )
        for item in ordered:
            writer.writerow(
                [
                    item.note_id,
                    item.stratum,
                    split.get(item.note_id, ""),
                    item.modality,
                    item.exam_name,
                    ";".join(item.hard_case_cues),
                ]
            )

    counts: dict[str, int] = {}
    split_counts: dict[str, int] = {}
    for item in ordered:
        counts[item.stratum] = counts.get(item.stratum, 0) + 1
        split_counts[split.get(item.note_id, "")] = (
            split_counts.get(split.get(item.note_id, ""), 0) + 1
        )

    manifest: dict[str, object] = {
        "sampler_version": SAMPLER_VERSION,
        "seed": seed,
        "requested_sizes": sizes,
        "sampled_counts": counts,
        "split_counts": split_counts,
        "eligible_population": population,
        "note": (
            "Strata are disjoint. random_abdomen is drawn first from every eligible exam; "
            "hard_case and pancreas_mention are drawn from what remains. Use eligible_population "
            "to weight stratum metrics back to real-world prevalence."
        ),
        "source_files": {
            name: {"name": path.name, "sha256": sha256_file(path)}
            for name, path in source_files.items()
        },
        "outputs": {"reports": reports_path.name, "strata": strata_path.name},
    }
    (out_dir / "sample_manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--radiology",
        type=Path,
        required=True,
        help="Path to MIMIC-IV-Note radiology.csv or radiology.csv.gz",
    )
    parser.add_argument(
        "--detail",
        type=Path,
        required=True,
        help="Path to radiology_detail.csv or radiology_detail.csv.gz",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        required=True,
        help="Folder outside the repository (or under artifacts/)",
    )
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--pancreas-mention", type=int, default=DEFAULT_SIZES["pancreas_mention"])
    parser.add_argument("--random-abdomen", type=int, default=DEFAULT_SIZES["random_abdomen"])
    parser.add_argument("--hard-case", type=int, default=DEFAULT_SIZES["hard_case"])
    parser.add_argument("--dev-size", type=int, default=DEFAULT_DEV_SIZE)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    guard_output_dir(args.out_dir)
    sizes = {
        "pancreas_mention": args.pancreas_mention,
        "random_abdomen": args.random_abdomen,
        "hard_case": args.hard_case,
    }
    eligible = load_eligible_exams(iter_csv(args.detail))
    sample, population = draw_sample(
        iter_csv(args.radiology), eligible, seed=args.seed, sizes=sizes
    )
    split = split_dev_test(sample, dev_size=args.dev_size, seed=args.seed)
    manifest = write_outputs(
        sample,
        population,
        split,
        out_dir=args.out_dir,
        seed=args.seed,
        sizes=sizes,
        source_files={"radiology": args.radiology, "radiology_detail": args.detail},
    )
    print(
        json.dumps(
            {
                key: manifest[key]
                for key in ("sampled_counts", "split_counts", "eligible_population")
            },
            indent=2,
        )
    )
    short = {name: sizes[name] - manifest["sampled_counts"].get(name, 0) for name in sizes}  # type: ignore[union-attr]
    if any(value > 0 for value in short.values()):
        print(f"Warning: some strata came up short of the requested size: {short}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
