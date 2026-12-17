# MIMIC-IV-Note benchmark kit

This kit builds the first labeled benchmark for Pancreatic Signal on real, de-identified radiology reports from [MIMIC-IV-Note](https://physionet.org/content/mimic-iv-note/). Until now every labeled set in this repository has been synthetic. The goal is a published, reproducible answer to one question: how many pancreas-relevant reports does each system catch, and what does it miss?

Research use only. Nothing here is clinically validated, and nothing here should be used to make decisions about a patient.

## Data rules

MIMIC-IV-Note is credentialed data under the PhysioNet Credentialed Health Data Use Agreement 1.5.0. Every step below runs on the credentialed person's own machine.

- **Never send report text to a cloud service.** That includes chat assistants, hosted LLM APIs and coding assistants. PhysioNet's guidance on LLMs (September 2025) treats sending data through an API as sharing it, unless the service is verified to keep nothing, train on nothing and allow no human review. Use local models only.
- **Never commit MIMIC text or labels to this repository.** `scripts/sample_mimic_radiology.py` refuses to write inside the repository except under the git-ignored `artifacts/` folder. Keep the labeling sheets in the same place.
- **Share derived labels back through PhysioNet**, under the same agreement, as a `MIMIC-IV-Ext` dataset. Only code, aggregate metrics and the protocol are published here.

Synthetic, invented reports are the only text that belongs in this repository, including in tests.

## Sample design

| Stratum | Size | How it is drawn |
| --- | --- | --- |
| `random_abdomen` | 150 | Plain random sample of every eligible exam, drawn first, so it reflects real-world prevalence |
| `hard_case` | 100 | Mentions the pancreas plus a known trap: negation, history, pancreatitis, cysts, post-surgical change |
| `pancreas_mention` | 250 | Every other report that mentions the pancreas |

Eligible exams are CT and MRI studies of the abdomen, pancreas or biliary tree, read from the `exam_name` field of `radiology_detail`. Image-guided procedures are left out. Strata never overlap. The sample is split, stratified, into 100 development reports and 400 locked test reports. The seed is fixed, and the same files with the same seed always give the same sample. `sample_manifest.json` records the seed, the hashes of the source files and the size of each eligible population, so stratum results can be weighted back to real-world prevalence.

## Steps

1. **Get access.** Complete PhysioNet credentialing, the CITI "Data or Specimens Only Research" course and the MIMIC-IV-Note data use agreement. Download `radiology.csv.gz` and `radiology_detail.csv.gz`.
2. **Draw the sample.**

   ```bash
   python scripts/sample_mimic_radiology.py \
     --radiology /secure/mimic-iv-note/radiology.csv.gz \
     --detail /secure/mimic-iv-note/radiology_detail.csv.gz \
     --out-dir /secure/ps-benchmark
   ```

3. **Freeze and score system A** before anyone looks at the test labels. Tag the commit (for example `benchmark-system-a-v1`) so the rules cannot drift.

   ```bash
   python scripts/score_reports_rules.py --reports /secure/ps-benchmark/reports.jsonl \
     --out /secure/ps-benchmark/system_a.jsonl
   ```

   The freeze record next to the predictions holds the git commit and a SHA-256 of `data/ontologies/pancreatic_signal_rules.json`.

4. **Pilot-label the development set** with two labelers, then check agreement. Talk through every disagreement and update the label guide before the test set. A Cohen's kappa of about 0.7 or higher on `should_flag` is a reasonable bar to move on.

   ```bash
   python scripts/labeling_sheet.py export --reports /secure/ps-benchmark/reports.jsonl \
     --strata /secure/ps-benchmark/strata.csv --split dev --labeler alex \
     --out /secure/ps-benchmark/dev_alex.csv
   python scripts/labeling_sheet.py import --sheet /secure/ps-benchmark/dev_alex.csv \
     --reports /secure/ps-benchmark/reports.jsonl --out /secure/ps-benchmark/dev_alex.jsonl
   python scripts/benchmark_stats.py agreement \
     --labels-a /secure/ps-benchmark/dev_alex.jsonl --labels-b /secure/ps-benchmark/dev_clinician.jsonl
   ```

5. **Label the test set**, then report results for each system.

   ```bash
   python scripts/benchmark_stats.py metrics --labels /secure/ps-benchmark/test_labels.jsonl \
     --predictions /secure/ps-benchmark/system_a.jsonl --threshold 0.2 \
     --split-file /secure/ps-benchmark/strata.csv --split test
   python scripts/run_external_eval.py --labels /secure/ps-benchmark/test_labels.jsonl \
     --predictions /secure/ps-benchmark/system_a.jsonl --out-dir /secure/ps-benchmark/bundle
   ```

   `benchmark_stats.py` adds what the external bundle does not yet report: bootstrap 95% confidence intervals, recall within each label, stratum and bucket, and results with "unsure" cases left out. Review the bundle before publishing anything from it, because it can include report excerpts.

## Systems compared

- **A: frozen rules.** The current deterministic engine, scored with `score_reports_rules.py`.
- **B: rules plus ConText.** The same rules with medSpaCy's ConText for negation, history and uncertainty. Planned as a follow-up change.
- **C: a local open-weight model.** Run only on the labeler's own machine, never through a hosted API. Planned as a follow-up change. It is a comparison point, not a replacement for the explainable triage path.

Recall on `should_flag` is the primary measure, reported with precision, specificity and F1 beside it.
