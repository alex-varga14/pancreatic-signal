"""Score a report JSONL with the rules plus medSpaCy ConText (benchmark system B).

System B keeps the transparent design of system A: the same rule families,
patterns, weights and scoring from ``data/ontologies/pancreatic_signal_rules.json``.
What changes is how each match is judged. medSpaCy's ConText algorithm decides
whether a matched phrase is negated, historical, hypothetical or about a family
member, and those matches stop counting:

* negated ("no pancreatic mass"), historical ("history of pancreatic mass") and
  family ("mother had a pancreatic mass") matches never count;
* hypothetical matches ("if symptoms persist") do not count, except for the
  follow-up family, because a conditional recommendation is still a
  recommendation under the label guide;
* uncertain matches ("possible pancreatic mass") still count and are marked, as
  uncertainty is part of what a reviewer should see.

The ontology's own negation phrases are added as ConText rules, so system B
covers at least the negations system A knows. Extra ConText rules for tuning on
the development set can be passed with ``--context-rules`` (a JSON list of
``{"literal": ..., "category": ..., "direction": ...}``). Tune only on dev.

Needs the optional ``benchmark`` extra (``pip install -e "apps/api[benchmark]"``),
which installs medSpaCy. medSpaCy 1.3 installs on Python 3.11 and 3.12. Runs
locally; usage::

    python scripts/score_reports_context.py --reports reports.jsonl --out system_b.jsonl
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API_ROOT = ROOT / "apps" / "api"
RULES_PATH = ROOT / "data" / "ontologies" / "pancreatic_signal_rules.json"
FOLLOWUP_FAMILY = "FOLLOWUP_RECOMMENDED"

if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))


def load_rules(path: Path = RULES_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def context_negations(ontology: dict) -> list[str]:
    """Ontology negations to add as ConText rules.

    A phrase that already contains a target pattern ("no pancreatic mass") is
    left out: in ConText a modifier that overlaps its own target does not modify
    it, and it would also shadow the built-in "no" rule. The built-in rules
    already negate those phrases.
    """
    patterns = [
        pattern.lower()
        for family in ontology.get("families", [])
        for pattern in family.get("patterns", [])
    ]
    return [
        phrase
        for phrase in ontology.get("negations", [])
        if not any(pattern in phrase.lower() for pattern in patterns)
    ]


def build_pipeline(ontology: dict, extra_context_rules: list[dict] | None = None):
    """Build a medSpaCy pipeline with one target rule per ontology pattern."""
    try:
        import medspacy
        from medspacy.context import ConTextRule
        from medspacy.ner import TargetRule
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise SystemExit(
            'System B needs medSpaCy. Install it with: pip install -e "apps/api[benchmark]" '
            "(Python 3.11 or 3.12)."
        ) from exc

    try:  # PyRuSH logs every sentence at DEBUG through loguru; keep output readable.
        from loguru import logger

        logger.disable("PyRuSH")
    except ImportError:  # pragma: no cover
        pass

    nlp = medspacy.load()
    matcher = nlp.get_pipe("medspacy_target_matcher")
    matcher.add(
        [
            TargetRule(pattern, family["code"])
            for family in ontology.get("families", [])
            for pattern in family.get("patterns", [])
        ]
    )

    context = nlp.get_pipe("medspacy_context")
    rules = [
        ConTextRule(phrase, "NEGATED_EXISTENCE", direction="FORWARD")
        for phrase in context_negations(ontology)
    ]
    rules += [
        ConTextRule(item["literal"], item["category"], direction=item.get("direction", "FORWARD"))
        for item in extra_context_rules or []
    ]
    if rules:
        context.add(rules)
    return nlp


def judge_match(entity) -> str | None:
    """Return why a match is excluded, or None when it counts."""
    if entity._.is_negated:
        return "negated"
    if entity._.is_historical:
        return "historical"
    if entity._.is_family:
        return "family"
    if entity._.is_hypothetical and entity.label_ != FOLLOWUP_FAMILY:
        return "hypothetical"
    return None


def score_text(nlp, text: str, ontology: dict) -> dict[str, object]:
    from app.services.triage_engine import _apply_scoring_profile, _resolve_scoring_profile

    weights = {family["code"]: float(family["weight"]) for family in ontology.get("families", [])}
    doc = nlp(text)
    counted: list[str] = []
    uncertain: set[str] = set()
    excluded: list[dict[str, str]] = []
    evidence: list[dict[str, object]] = []
    for entity in doc.ents:
        reason = judge_match(entity)
        if reason:
            excluded.append({"code": entity.label_, "text": entity.text, "reason": reason})
            continue
        if entity.label_ not in counted:
            counted.append(entity.label_)
        if entity._.is_uncertain:
            uncertain.add(entity.label_)
        evidence.append({"code": entity.label_, "text": entity.text, "sentence": entity.sent.text})

    ordered = [code for code in weights if code in counted]
    score = _apply_scoring_profile(
        [weights[code] for code in ordered], _resolve_scoring_profile(ontology)
    )
    return {
        "score": score,
        "rationale_codes": ordered,
        "uncertain_codes": sorted(uncertain),
        "excluded_matches": excluded,
        "evidence": evidence,
    }


def score_reports(
    reports: list[dict[str, object]],
    *,
    ontology: dict | None = None,
    extra_context_rules: list[dict] | None = None,
) -> list[dict[str, object]]:
    ontology = ontology or load_rules()
    nlp = build_pipeline(ontology, extra_context_rules)
    predictions = []
    for report in reports:
        result = score_text(nlp, str(report.get("report_text") or ""), ontology)
        excluded = ", ".join(
            f"{item['code']} {item['reason']}" for item in result["excluded_matches"]
        )
        predictions.append(
            {
                "report_id": str(report["report_id"]),
                "case_id": str(report.get("case_id") or report["report_id"]),
                "score": result["score"],
                "rationale_codes": result["rationale_codes"],
                "uncertain_codes": result["uncertain_codes"],
                "excluded_matches": result["excluded_matches"],
                "notes": "system B (rules + ConText)"
                + (f"; excluded: {excluded}" if excluded else ""),
            }
        )
    return predictions


def freeze_record(*, report_count: int, extra_rules_path: Path | None) -> dict[str, object]:
    import medspacy

    record: dict[str, object] = {
        "system": "B",
        "description": "Rules plus medSpaCy ConText for negation, history, family and hypotheticals",
        "rules_file": str(RULES_PATH.relative_to(ROOT)),
        "rules_sha256": hashlib.sha256(RULES_PATH.read_bytes()).hexdigest(),
        "medspacy_version": getattr(medspacy, "__version__", "unknown"),
        "reports_scored": report_count,
        "scored_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    if extra_rules_path:
        record["extra_context_rules_sha256"] = hashlib.sha256(
            extra_rules_path.read_bytes()
        ).hexdigest()
    return record


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Score reports with rules plus medSpaCy ConText.")
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="Prediction JSONL to write")
    parser.add_argument(
        "--context-rules", type=Path, help="Extra ConText rules (JSON list), tuned on dev only"
    )
    parser.add_argument(
        "--freeze-out", type=Path, help="Freeze record path (default: next to --out)"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    with args.reports.open("r", encoding="utf-8") as handle:
        reports = [json.loads(line) for line in handle if line.strip()]
    extra = (
        json.loads(args.context_rules.read_text(encoding="utf-8")) if args.context_rules else None
    )
    predictions = score_reports(reports, extra_context_rules=extra)
    with args.out.open("w", encoding="utf-8") as handle:
        for prediction in predictions:
            handle.write(json.dumps(prediction) + "\n")
    record = freeze_record(report_count=len(predictions), extra_rules_path=args.context_rules)
    freeze_path = args.freeze_out or args.out.with_name(args.out.stem + ".freeze.json")
    freeze_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    print(f"Scored {len(predictions)} reports -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
