# Labeling Guide

This guide defines the label schema used by `data/examples/report_labels.jsonl` and the public benchmark pack.

## Label file format

Each line is one JSON object with these fields:

- `report_id`
- `case_id`
- `suspicious_pancreatic_malignancy`
- `high_risk_pancreatic_abnormality`
- `action_worthy_followup`
- `should_escalate`
- `notes`

Optional reviewer-facing fields:

- `report_excerpt`
- `cohort`
- `benchmark_bucket`
- `reviewer_focus`
- `expected_rationale_codes`

Fields added for the MIMIC benchmark (written by `scripts/labeling_sheet.py import`; the evaluation code ignores them, so older tools keep working):

- `unsure`
- `driving_phrase`
- `labeler`

See the minimal template in [`docs/examples/benchmark-label-template.jsonl`](./examples/benchmark-label-template.jsonl). To run the new comparable external evaluation helper, pair that label file with a score file that follows [`docs/examples/benchmark-prediction-template.jsonl`](./examples/benchmark-prediction-template.jsonl).
If you also want the generated external bundle to carry dataset framing, labeling-policy notes, or cohort descriptions, pair the label and prediction files with the optional manifest template in [`docs/examples/benchmark-manifest-template.json`](./examples/benchmark-manifest-template.json).

## How the benchmark interprets labels

The current evaluation logic derives `should_flag` as the logical OR of:

- `suspicious_pancreatic_malignancy`
- `high_risk_pancreatic_abnormality`
- `action_worthy_followup`
- `should_escalate`

That means a case can still be benchmark-positive even when it is not labeled as overt malignancy.

Example:
- a side-branch IPMN with a clear follow-up recommendation can be `action_worthy_followup=true`
- an explicitly benign pancreas with no follow-up recommendation should keep all four fields `false`

The optional reviewer-facing fields do not change metric calculations, but they do let both the demo proof and the external benchmark helper render a casebook-shaped bundle instead of only aggregate metrics.

### `report_excerpt`

Use this for a short deidentified report excerpt when you want the generated external casebook to read more like a reviewer packet than a label table. Keep it free of PHI and short enough to scan quickly.

### `cohort`

Use this to record the source cohort or benchmark slice when you want the generated external bundle to publish cohort coverage alongside bucket coverage. Good values are short human-readable labels such as `community CT intake` or `tertiary MRI workup`.

## Field definitions

### `suspicious_pancreatic_malignancy`

Set to `true` when the report describes wording consistent with likely pancreatic malignancy or a suspicious pancreatic lesion.

Typical examples:
- suspicious pancreatic mass
- pancreatic head lesion concerning for neoplasm
- abrupt duct cutoff with suspicious morphology

Do not set this to `true` for:
- clearly negated lesions
- stable benign cyst language alone
- routine pancreatitis language without suspicious morphology

### `high_risk_pancreatic_abnormality`

Set to `true` when the report contains a pancreatic abnormality that is not explicit malignancy but still represents a high-risk pancreatic signal.

Typical examples:
- double-duct sign
- focal atrophy with ductal abnormality
- indeterminate lesion with worrisome features
- cystic lesion descriptors that should trigger closer review

### `action_worthy_followup`

Set to `true` when the report recommends follow-up or downstream workup that should meaningfully surface in review, even if the malignancy label remains `false`.

Typical examples:
- recommend EUS
- recommend biopsy or tissue sampling
- recommend short-interval pancreatic imaging follow-up

This field is important because operational workflow value often comes from closing the loop on follow-up recommendations, not only from obvious cancers.

### `should_escalate`

Set to `true` when the case should rise above a routine flagged queue and be treated as escalation-worthy by a navigator or reviewer.

Typical examples:
- explicit likely PDAC
- combined mass plus duct cutoff plus urgent tissue recommendation
- language that strongly suggests rapid coordination

## Optional reviewer-facing fields

### `benchmark_bucket`

Use this to group cases into recurring benchmark slices such as:

- `explicit malignancy`
- `secondary signs`
- `follow-up only`
- `pancreatitis confounder`
- `post-surgical or historical`
- `negative control`

The generated external bundle uses this field for dataset coverage counts and queue-preview labels.

### `reviewer_focus`

Use this to record the one thing a reviewer should notice or verify when inspecting the case. The generated Markdown bundle prints this directly in the reviewer casebook section.

### `expected_rationale_codes`

Use this to record the deterministic or conceptual cues you expect a transparent system to surface for the case. This field is optional, but it makes the generated bundle more informative when collaborators compare rules, hybrid logic, or external scores.

## Recommended adjudication workflow

1. Read the full report text, not only the impression.
2. Label the four boolean fields independently.
3. Add a short note describing why the case was labeled that way.
4. Resolve disagreements by citing the phrase that drove the decision.
5. Keep borderline follow-up cases in the dataset instead of deleting them.

## Rules added for the MIMIC benchmark (v2)

These apply to every labeled set from the [MIMIC-IV-Note benchmark kit](./MIMIC_BENCHMARK.md) and are checked when a filled sheet is imported.

1. **Label what the report says, not what guidelines would say.** If a 2 cm cyst has no follow-up recommendation, `action_worthy_followup` stays `false`, even if a guideline would recommend one. The benchmark measures reading, not clinical management.
2. **Mark `unsure` instead of guessing.** Set `unsure=yes` when you cannot decide. Still give your best answer for the four labels. Results are reported with and without unsure cases, and unsure cases are talked through between labelers.
3. **Use `post-surgical or historical` for past disease.** Prior resection, treated cancer, or "history of" with no new finding goes in this bucket. Label the four fields on what is current.
4. **Quote the phrase that drove every "yes".** Copy it from the report into `driving_phrase`, word for word. The import refuses a "yes" with no phrase, or a phrase that does not appear in the report. This makes disagreements quick to settle and gives error analysis something concrete to point at.

Two labelers label the development set separately. `scripts/benchmark_stats.py agreement` reports Cohen's kappa per label and lists every disagreement. A kappa of about 0.7 or higher on `should_flag` is a reasonable bar before labeling the test set.

## Error bucket rubric

Use these buckets when reviewing misses or when summarizing benchmark failures:

- `negation_failure`
  Positive language was actually negated.
- `historical_not_current`
  Prior or resolved disease was interpreted as current.
- `incidental_cyst_overcall`
  Benign or low-risk cyst language was overcalled.
- `pancreatitis_confounder`
  Inflammatory or pancreatitis language confused the triage logic.
- `secondary_signs_missed`
  The case depended on combinations such as duct dilation, cutoff, or focal atrophy.
- `recommendation_language_missed`
  The important signal was the follow-up recommendation rather than lesion wording.
- `uncommon_wording`
  The language was real but phrased outside common pattern families.

## Labeling principles

- Prefer explicit notes over implicit assumptions.
- Do not encode PHI in notes or examples.
- Keep the benchmark research-first and reproducible.
- Document disagreement policy if multiple reviewers label the same set.
