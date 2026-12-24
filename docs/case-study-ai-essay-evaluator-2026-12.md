# Case study: migrating one public repo off retiring OpenAI model IDs (December 2026)

Run on 2026-12-20 with the model retirement scanner and migration kit at branch `feat/migration-kit`, using retirement data from the 16 Dec 2026 snapshot (`data/retirements.json`, OpenAI page fetched 2026-12-16; rechecked 2026-12-20, no change). Nothing was sent to the repo owner: no pull request, issue, comment or any other contact was made, and the clone was not pushed anywhere.

## The repo

| | |
|---|---|
| Repo | https://github.com/securehst/ai-essay-evaluator (its `pyproject.toml` points to https://github.com/markm-io/ai-essay-evaluator as the project home; the clone was taken from the first URL) |
| Commit | `4f8e4d2adc58eb875fb4142f9cb032fe235a154b` (2026-11-16) |
| Licence | MIT |
| Size | 876 KB checkout, 64 scanned files |
| What it is | A Python CLI that grades student essays with the OpenAI API |

Why it was chosen: small, MIT-licensed, still uses IDs in the snapshot that shut down soon (`gpt-4o`, `gpt-4o-mini`, shutdown 2027-01-14, 25 days after the run date), and it has its own test suite (124 tests) that runs offline with no API key. Four public repos were scanned first. This one had the most findings and a usable offline suite.

## Scanner result (before)

Command: `python3 scan.py . --today 2026-12-20 --out-dir out/scan-before` (exit code 1 because findings exist).

59 occurrences in 64 files scanned (11 files not scanned: unsupported types). 9 distinct IDs:

| ID | Shutdown | Days left | Status | Replacement in data | Occurrences |
|---|---|---|---|---|---|
| `o1-preview` | 2025-07-28 | -510 | already retired | o3 | 2 |
| `o1-mini` | 2025-10-27 | -419 | already retired | o4-mini | 2 |
| `gpt-4` | 2026-10-23 | -58 | already retired | gpt-5.6-sol | 8 |
| `gpt-4o-2024-05-13` | 2026-10-23 | -58 | already retired | gpt-5.6-sol | 2 |
| `gpt-4o` | 2027-01-14 | 25 | upcoming | gpt-6-luna | 11 |
| `gpt-4o-2024-08-06` | 2027-01-14 | 25 | upcoming | gpt-6-luna | 2 |
| `gpt-4o-2024-11-20` | 2027-01-14 | 25 | upcoming | gpt-6-luna | 2 |
| `gpt-4o-mini` | 2027-01-14 | 25 | upcoming | gpt-6-luna | 20 |
| `gpt-4o-mini-2024-07-18` | 2027-01-14 | 25 | upcoming | gpt-6-luna | 10 |

Where the IDs that matter at run time are (file:line):

- `src/ai_essay_evaluator/evaluator/cli.py:102-104`: the default model for each scoring format is `gpt-4o-mini`. This is the one place that decides which model a default run calls.
- `src/ai_essay_evaluator/trainer/finetuner.py:6`: default base model for a fine-tuning job is `gpt-4o-mini-2024-07-18`.
- `src/ai_essay_evaluator/evaluator/cost_analysis.py:18-36`: a price table keyed by model ID (includes `o1-preview`, `o1-mini`, `gpt-4o-2024-05-13`, now retired).
- `docs/usage.md:87,96,105,203,386`: documents fine-tuned model IDs of the form `ft:gpt-4o-mini-2024-07-18:...`.
- The rest are in tests (`tests/test_grader_cost_analysis.py`, `tests/test_grader_processor.py`, `tests/test_evaluator_openai_client.py`, `tests/test_trainer_finetuner.py`).

## Steps, commands and time

All commands ran on an Ubuntu 24.04 VM, in a Python 3.12 virtualenv with the repo's dependencies (openai 3.74.1, pandas 3.1.2, pytest 9.2.0) and the package installed with `pip install -e . --no-deps`. Times are wall-clock for the command, taken with the shell's clock.

| Step | Command | Result | Time |
|---|---|---|---|
| 1. Tests before | `python -m pytest -q -p no:cacheprovider --no-cov` | 124 passed | 6.57 s |
| 2. Scan | `python3 scan.py . --today 2026-12-20 --out-dir out/scan-before` | 59 findings, 9 IDs | 0.13 s |
| 3. Azure IaC check | `python3 migkit.py azure-iac . --today 2026-12-20 --out-dir out/azure-iac` | 0 deployment records in 14 input files (the repo has no Bicep, ARM or Terraform) | 0.08 s |
| 4. Parameter check | `python3 migkit.py params --prompts prompts.jsonl --model openai:gpt-6-luna` | 0 errors, 0 warnings | 0.10 s |
| 5. Edit | `sed -i '102,104s/"gpt-4o-mini"/"gpt-6-luna"/' src/ai_essay_evaluator/evaluator/cli.py` | 3 lines changed | under 0.01 s |
| 6. Tests after | same as step 1 | 124 passed | 6.55 s |
| 7. Scan after | same as step 2, `--out-dir out/scan-after` | 56 findings | 0.13 s |
| 8. Hand-over report | `python3 migkit.py report --scan out/scan-before/report.json --today 2026-12-20` | 9 timeline rows, 14 open items | not timed |

Command time for steps 1 to 7 adds up to about 13.6 s. That is command time only. Reading the scan report, choosing the edit, and setting up the virtualenv (a one-off `pip install`) are not included, and were not timed.

The prompt set for step 4 was written by hand from the request the repo sends (`evaluator/openai_client.py:106-112`): `temperature=0`, `max_tokens=2000`.

`capture` and `compare` (the old-versus-new answer comparison) were not run. They call the live APIs, need an API key, and are billed to the account of whoever runs them. No key was used.

## The diff

Full diff (also saved as `docs/case-study-ai-essay-evaluator.patch`):

```diff
diff --git a/src/ai_essay_evaluator/evaluator/cli.py b/src/ai_essay_evaluator/evaluator/cli.py
index 1d60f52..9f18fd8 100644
--- a/src/ai_essay_evaluator/evaluator/cli.py
+++ b/src/ai_essay_evaluator/evaluator/cli.py
@@ -99,9 +99,9 @@ def grader(
     # Determine the AI model if not provided
     if ai_model is None:
         model_mapping = {
-            "extended": "gpt-4o-mini",
-            "item-specific": "gpt-4o-mini",
-            "short": "gpt-4o-mini",
+            "extended": "gpt-6-luna",
+            "item-specific": "gpt-6-luna",
+            "short": "gpt-6-luna",
         }
         ai_model = model_mapping.get(scoring_format)
```

Findings went from 59 to 56 (the three `gpt-4o-mini` lines in `cli.py`). Tests: 124 passed before, 124 passed after.

## What the kit caught

- Every occurrence of a retiring ID, with file, line, days left and the replacement from the vendor page, in about 0.13 s. This is how the one line that decides the default model (`cli.py:102-104`) was found among 59 hits.
- That 38 of the 59 hits are in tests, 5 are in documentation and 16 are in source code, so a reader can tell the run-time code from the rest.
- Four IDs that are already retired (`o1-preview`, `o1-mini`, `gpt-4`, `gpt-4o-2024-05-13`), still in the price table and tests.
- The parameter check found no rule against `temperature=0` or `max_tokens` for `gpt-6-luna`. That means the kit has no known rejection. It does not mean the model accepts them.

## What it could not do, and what needs a human

1. **It does not edit code.** The kit reports; the three-line edit above was made by hand (a `sed` command), guided by the report. The replacement in the data is the vendor's suggestion, not a tested choice.
2. **The migration as applied has a known gap that the tests do not catch.** With the new default, a run with the `cost_analysis` option reaches `analyze_cost(..., model="gpt-6-luna")` (`processor.py:146`). The price table (`cost_analysis.py:17-28`) has no entry for `gpt-6-luna`, so that call raises `ValueError: Model 'gpt-6-luna' not found in pricing registry`. We confirmed this by calling the function directly. The 124 tests still pass because none of them runs the default model through the cost option. The kit does not know prices, and none were invented here: a human has to add the entry from the vendor's price page, and ideally add a test for it. The patch above therefore should not be merged on its own.
3. **Fine-tuned models.** The documentation (`docs/usage.md:87,96,105`) and the fine-tuning default (`trainer/finetuner.py:6`) use `gpt-4o-mini-2024-07-18` as a fine-tuning base. A fine-tuned model has to be trained again on whatever base the vendor offers. The scan cannot tell whether `gpt-6-luna` can be fine-tuned, so this edit was not made.
4. **Behaviour.** Whether essay scores from `gpt-6-luna` match those from `gpt-4o-mini` can only be measured with the `capture` and `compare` commands against the live API (needs a key and spends money), or with the owner's own set of essays. This was not done, so nothing here says anything about score quality or cost.
5. **Everything else was left alone**: the 38 test and 5 documentation occurrences, and the 13 remaining source occurrences (the price table, including the retired IDs, and the fine-tuning default). They are fixtures for the old IDs and some of them test the price table itself. A human should decide which to rename.
6. The retirement data is a snapshot. Before acting on any date, open the OpenAI deprecations page and check the ID again.

## Facts and limits of this case study

- One repo, one default-model change, 124 existing tests. It is a worked example, not a benchmark.
- No savings, speed-up or quality claims are made.
- The repo owner was not contacted and does not know about this exercise.
