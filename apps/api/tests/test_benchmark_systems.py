"""Tests for benchmark systems B (rules plus ConText) and C (local language model).

Only invented report text is used. System C talks to a fake model server on
127.0.0.1 started inside the test, never to a real or hosted model.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


local_llm = _load("score_reports_local_llm")


# ---------------------------------------------------------------- system C


class _FakeModel(BaseHTTPRequestHandler):
    replies: ClassVar[list[str]] = []
    requests: ClassVar[list[dict]] = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        _FakeModel.requests.append(json.loads(self.rfile.read(length)))
        content = _FakeModel.replies.pop(0)
        body = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # keep test output quiet
        pass


@pytest.fixture
def fake_model():
    server = HTTPServer(("127.0.0.1", 0), _FakeModel)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _FakeModel.replies = []
    _FakeModel.requests = []
    yield f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()


@pytest.mark.parametrize(
    "url",
    [
        "https://api.example.com/v1",
        "http://10.0.0.5:11434/v1",
        "http://localhost.example.com/v1",
        "file:///etc/passwd",
    ],
)
def test_local_llm_refuses_anything_off_this_machine(url):
    with pytest.raises(local_llm.NotLocalError):
        local_llm.require_local(url)


def test_local_llm_accepts_loopback_hosts():
    for url in ("http://localhost:11434/v1", "http://127.0.0.1:8080/v1/", "http://[::1]:1234/v1"):
        assert local_llm.require_local(url) == url.rstrip("/")


def test_local_llm_scores_reports_through_a_local_server(fake_model):
    reports = [
        {
            "report_id": "r1",
            "case_id": "c1",
            "report_text": "Pancreatic head mass suspicious for adenocarcinoma. Recommend EUS.",
        },
        {"report_id": "r2", "case_id": "c2", "report_text": "The pancreas is unremarkable."},
    ]
    cancer = {
        "suspicious_pancreatic_malignancy": True,
        "high_risk_pancreatic_abnormality": True,
        "action_worthy_followup": True,
        "should_escalate": False,
        "unsure": False,
        "driving_phrase": "mass suspicious for adenocarcinoma",
    }
    normal = {name: False for name in local_llm.LABEL_FIELDS} | {
        "unsure": False,
        "driving_phrase": "",
    }
    _FakeModel.replies = [
        "<think>looks like cancer</think>" + json.dumps(cancer),
        json.dumps(normal),
    ]
    predictions = local_llm.score_reports(reports, base_url=fake_model, model="fake-model")

    assert [item["score"] for item in predictions] == [1.0, 0.0]
    first = predictions[0]
    assert first["labels"]["suspicious_pancreatic_malignancy"] is True
    assert first["driving_phrase_found"] is True
    assert "SUSPICIOUS_PANCREATIC_MALIGNANCY" in first["rationale_codes"]
    assert _FakeModel.requests[0]["temperature"] == 0
    assert _FakeModel.requests[0]["model"] == "fake-model"

    record = local_llm.freeze_record(
        model="fake-model", base_url=fake_model, predictions=predictions
    )
    assert record["parse_errors"] == 0
    assert len(record["prompt_sha256"]) == 64


def test_local_llm_falls_back_on_malformed_output():
    answer = local_llm.parse_answer("Sure! The report looks fine to me.")
    assert answer["parse_error"] is True
    assert answer["unsure"] is True
    report = {"report_id": "r1", "report_text": "Possible pancreatic mass."}
    prediction = local_llm.answer_to_prediction(report, answer, "m")
    assert prediction["score"] == 0.0
    assert "not valid JSON" in prediction["notes"]


def test_local_llm_flags_a_phrase_that_is_not_in_the_report():
    answer = local_llm.parse_answer(
        '{"action_worthy_followup": true, "unsure": true, "driving_phrase": "biopsy recommended"}'
    )
    report = {"report_id": "r1", "report_text": "Recommend   MRCP in 6 months."}
    prediction = local_llm.answer_to_prediction(report, answer, "m")
    assert prediction["driving_phrase_found"] is False
    assert prediction["score"] == pytest.approx(0.55)  # follow-up 0.6 less the unsure discount
    assert "not in the report" in prediction["notes"]


def test_local_llm_main_refuses_a_remote_endpoint(tmp_path):
    reports = tmp_path / "reports.jsonl"
    reports.write_text('{"report_id": "r1", "report_text": "x"}\n', encoding="utf-8")
    with pytest.raises(local_llm.NotLocalError):
        local_llm.main(
            [
                "--reports",
                str(reports),
                "--out",
                str(tmp_path / "out.jsonl"),
                "--model",
                "m",
                "--base-url",
                "https://api.example.com/v1",
            ]
        )
    assert not (tmp_path / "out.jsonl").exists()


# ---------------------------------------------------------------- system B


@pytest.fixture(scope="module")
def context_system():
    pytest.importorskip("medspacy")
    module = _load("score_reports_context")
    ontology = module.load_rules()
    return module, ontology, module.build_pipeline(ontology)


def _score(context_system, text: str) -> dict:
    module, ontology, nlp = context_system
    return module.score_text(nlp, text, ontology)


def test_context_counts_a_plain_suspicious_finding(context_system):
    result = _score(context_system, "Hypoattenuating pancreatic mass in the head. Recommend EUS.")
    assert result["rationale_codes"] == ["PANCREATIC_MASS"]
    assert result["score"] == pytest.approx(0.4)


def test_context_leaves_out_negations_that_contain_a_target(context_system):
    module, ontology, _ = context_system
    kept = module.context_negations(ontology)
    assert "no pancreatic mass" not in kept
    assert "pancreas is unremarkable" in kept


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("No pancreatic mass is seen.", "negated"),
        ("History of pancreatic mass, resected.", "historical"),
        ("Mother had a pancreatic mass.", "family"),
    ],
)
def test_context_drops_matches_that_should_not_count(context_system, text, reason):
    result = _score(context_system, text)
    assert "PANCREATIC_MASS" not in result["rationale_codes"]
    assert any(item["reason"] == reason for item in result["excluded_matches"])
    assert result["score"] == 0.0


def test_context_keeps_uncertain_findings_and_marks_them(context_system):
    result = _score(context_system, "Possible pancreatic mass.")
    assert "PANCREATIC_MASS" in result["rationale_codes"]
    assert "PANCREATIC_MASS" in result["uncertain_codes"]


def test_context_scores_a_report_file(context_system, tmp_path):
    module, _, _ = context_system
    reports = tmp_path / "reports.jsonl"
    reports.write_text(
        "".join(
            json.dumps(row) + "\n"
            for row in (
                {"report_id": "r1", "case_id": "c1", "report_text": "No pancreatic mass is seen."},
                {
                    "report_id": "r2",
                    "case_id": "c2",
                    "report_text": "Pancreatic mass. Recommend EUS.",
                },
            )
        ),
        encoding="utf-8",
    )
    out = tmp_path / "system_b.jsonl"
    assert module.main(["--reports", str(reports), "--out", str(out)]) == 0
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert [row["report_id"] for row in rows] == ["r1", "r2"]
    assert rows[0]["score"] == 0.0 and rows[1]["score"] > 0.0
    freeze = json.loads((tmp_path / "system_b.freeze.json").read_text(encoding="utf-8"))
    assert freeze["system"] == "B" and len(freeze["rules_sha256"]) == 64
