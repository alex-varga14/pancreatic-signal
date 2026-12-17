"""Score a report JSONL with a language model on this computer (benchmark system C).

System C is a comparison point, not a replacement for the explainable triage
path. It sends each report to an OpenAI-compatible chat endpoint that must be
running on this machine, such as Ollama (``http://localhost:11434/v1``) or a
llama.cpp server, gives the model the label guide's rules, and asks for the four
labels plus the phrase that drove each "yes" as JSON.

Data rule: MIMIC report text may never go to a hosted service. This script
refuses any endpoint whose host is not ``localhost``, ``127.0.0.1`` or ``::1``,
and it ignores proxy settings so a request cannot leave the machine through one.
There is no flag to turn that off.

Standard library only. Usage::

    ollama pull gpt-oss:20b
    python scripts/score_reports_local_llm.py --reports reports.jsonl \\
        --out system_c.jsonl --model gpt-oss:20b
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_BASE_URL = "http://localhost:11434/v1"
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
LABEL_FIELDS = (
    "suspicious_pancreatic_malignancy",
    "high_risk_pancreatic_abnormality",
    "action_worthy_followup",
    "should_escalate",
)
# A single score for ranking: the strongest label the model gave.
LABEL_SCORES = {
    "suspicious_pancreatic_malignancy": 1.0,
    "should_escalate": 0.95,
    "high_risk_pancreatic_abnormality": 0.8,
    "action_worthy_followup": 0.6,
}
UNSURE_DISCOUNT = 0.05

SYSTEM_PROMPT = """You label radiology report text for a research benchmark about pancreatic findings.
Label only what the report says, not what clinical guidelines would recommend.

Labels (true or false):
- suspicious_pancreatic_malignancy: a pancreatic lesion described as suspicious for or likely cancer.
- high_risk_pancreatic_abnormality: a worrying pancreatic finding short of cancer wording, such as a double duct sign, focal atrophy with duct abnormality, or a cyst with worrisome features.
- action_worthy_followup: the report recommends pancreatic workup or repeat imaging, such as EUS, biopsy or short-interval MRI.
- should_escalate: wording that calls for fast coordination, such as likely cancer with an urgent tissue request.

Negated findings ("no pancreatic mass"), past or resected disease with nothing new, and findings in family members are false.
Set unsure to true when you cannot decide, and still give your best answer.
For every true label, copy the exact phrase from the report that drove it into driving_phrase.

Reply with one JSON object and nothing else:
{"suspicious_pancreatic_malignancy": false, "high_risk_pancreatic_abnormality": false, "action_worthy_followup": false, "should_escalate": false, "unsure": false, "driving_phrase": ""}"""


class NotLocalError(ValueError):
    """Raised when the endpoint is not on this machine."""


def require_local(base_url: str) -> str:
    parsed = urlparse(base_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or host not in LOOPBACK_HOSTS:
        raise NotLocalError(
            f"Refusing endpoint {base_url!r}: system C only talks to a model on this machine "
            f"({', '.join(sorted(LOOPBACK_HOSTS))}). Report text must never reach a hosted service."
        )
    return base_url.rstrip("/")


def _opener() -> urllib.request.OpenerDirector:
    # An empty ProxyHandler ignores HTTP(S)_PROXY, so localhost traffic cannot be proxied out.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def chat(base_url: str, model: str, report_text: str, *, timeout: float = 300.0) -> str:
    url = require_local(base_url) + "/chat/completions"
    body = json.dumps(
        {
            "model": model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": f"Report:\n{report_text}"},
            ],
        }
    ).encode()
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with _opener().open(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return str(payload["choices"][0]["message"]["content"])


def parse_answer(raw: str) -> dict[str, object]:
    """Pull the label object out of a model reply; fall back to all-false on bad output."""
    cleaned = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL)
    for match in re.finditer(r"\{.*?\}", cleaned, flags=re.DOTALL):
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and any(name in data for name in LABEL_FIELDS):
            labels = {
                name: data.get(name) in (True, "true", "True", "yes") for name in LABEL_FIELDS
            }
            return {
                **labels,
                "unsure": data.get("unsure") in (True, "true", "True", "yes"),
                "driving_phrase": str(data.get("driving_phrase") or ""),
                "parse_error": False,
            }
    return {
        **{name: False for name in LABEL_FIELDS},
        "unsure": True,
        "driving_phrase": "",
        "parse_error": True,
    }


def _squash(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().lower()


def answer_to_prediction(
    report: dict[str, object], answer: dict[str, object], model: str
) -> dict[str, object]:
    text = str(report.get("report_text") or "")
    phrase = str(answer["driving_phrase"])
    phrase_found = bool(phrase) and _squash(phrase) in _squash(text)
    positives = [name for name in LABEL_FIELDS if answer[name]]
    score = max((LABEL_SCORES[name] for name in positives), default=0.0)
    if answer["unsure"] and score > 0:
        score = round(score - UNSURE_DISCOUNT, 4)
    notes = [f"system C ({model})"]
    if answer["parse_error"]:
        notes.append("model reply was not valid JSON; counted as no labels")
    if positives and not phrase_found:
        notes.append("driving phrase missing or not in the report")
    return {
        "report_id": str(report["report_id"]),
        "case_id": str(report.get("case_id") or report["report_id"]),
        "score": score,
        "rationale_codes": [name.upper() for name in positives],
        "labels": {name: bool(answer[name]) for name in LABEL_FIELDS},
        "unsure": bool(answer["unsure"]),
        "driving_phrase": phrase or None,
        "driving_phrase_found": phrase_found,
        "parse_error": bool(answer["parse_error"]),
        "notes": "; ".join(notes),
    }


def score_reports(
    reports: list[dict[str, object]], *, base_url: str, model: str
) -> list[dict[str, object]]:
    require_local(base_url)
    predictions = []
    for report in reports:
        raw = chat(base_url, model, str(report.get("report_text") or ""))
        predictions.append(answer_to_prediction(report, parse_answer(raw), model))
    return predictions


def freeze_record(
    *, model: str, base_url: str, predictions: list[dict[str, object]]
) -> dict[str, object]:
    return {
        "system": "C",
        "description": "Local open-weight model given the label guide as instructions, no training",
        "model": model,
        "endpoint_host": urlparse(base_url).hostname,
        "prompt_sha256": hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest(),
        "temperature": 0,
        "reports_scored": len(predictions),
        "parse_errors": sum(1 for item in predictions if item["parse_error"]),
        "scored_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Score reports with a language model on this computer."
    )
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--model", required=True, help="Model name as the local server knows it")
    parser.add_argument(
        "--base-url", default=DEFAULT_BASE_URL, help="Local OpenAI-compatible endpoint"
    )
    parser.add_argument("--freeze-out", type=Path)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    require_local(args.base_url)
    with args.reports.open("r", encoding="utf-8") as handle:
        reports = [json.loads(line) for line in handle if line.strip()]
    predictions = score_reports(reports, base_url=args.base_url, model=args.model)
    with args.out.open("w", encoding="utf-8") as handle:
        for prediction in predictions:
            handle.write(json.dumps(prediction) + "\n")
    record = freeze_record(model=args.model, base_url=args.base_url, predictions=predictions)
    freeze_path = args.freeze_out or args.out.with_name(args.out.stem + ".freeze.json")
    freeze_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    print(
        f"Scored {len(predictions)} reports with {args.model} -> {args.out} ({record['parse_errors']} parse errors)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
