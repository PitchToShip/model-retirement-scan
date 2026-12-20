# Changelog

## 1.4.1

- Data check 2026-12-20 against the official pages (fetched with curl from the VM, HTTP 200 each, no access blocked):
  - https://developers.openai.com/api/docs/deprecations.md, https://platform.claude.com/docs/en/about-claude/model-deprecations and https://aistudio.google.com/docs/deprecations: compared with `data/retirements.json` (254 IDs). Every ID in the file is still on its page. No dated ID on the Anthropic or Google page is missing from the file, and no listed shutdown date for an OpenAI ID that is still upcoming differs. No change; `data/retirements.json` keeps its 2026-12-16 fetched dates.
  - https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirement-schedule: changed. The page's updated-at stamp still reads 2026-12-16T01:08:00Z, but the table text differs. `data/azure_retirements.json` was rebuilt with `tools/azure_data_from_html.py --fetched 2026-12-20` (174 rows, was 176): `gpt-image-1-mini`, `gpt-image-1.5` and `gpt-image-2` now retire 2027-03-01 (were 2027-04-07, 2027-06-16 and 2027-10-21) with replacements `gpt-image-2.6-flare` / `gpt-image-2.6-sunburst`; `gpt-4o` 2024-11-20 now lists a Global/Data Zone replacement `gpt-6-luna` and a Regional replacement `gpt-5.1`; four Azure OpenAI rows (`gpt-live-1`, `gpt-realtime-1.5`, `gpt-realtime-2.1`, `gpt-realtime-2.1-mini`) are no longer on the page; two rows were added (`gpt-image-2.6-flare`, `gpt-image-2.6-sunburst`); one footnote was reworded.
- New test `test_refresh_of_2026_12_20`; two fetched-date assertions moved to 2026-12-20.

## 1.4.0

- New migration kit, run as `python3 migkit.py <command>`:
  - `azure-iac PATH`: finds Azure OpenAI and Foundry model deployments in Bicep, ARM, Terraform and YAML (including azd `ai.yaml`) files, and resolves literal, parameter, variable, local and azd `${NAME=default}` values. Reports each deployment's retirement date, match, deployment type and upgrade outlook, and flags Provisioned, Batch and NoAutoUpgrade deployments for manual migration.
  - `azure-inventory FILE...`: reads the output of `az cognitiveservices account deployment list -o json` (from files or `-` for stdin). Subscription IDs are not written to the reports.
  - `capture` and `compare`: a regression harness for a prompt set. It calls OpenAI, Azure OpenAI, Anthropic and Gemini only when given a live model spec; a `replay:` spec compares against a saved capture file. Checks include expected text, JSON, a JSON Schema subset, substrings, regular expressions and length limits, with length, refusal, same-as-old and optional judge comparisons. Cost figures come only from a prices file that you supply.
  - `params` and `paramcheck.py`: checks a prompt set's request parameters against rules in `data/param_rules.json` (checked 2026-12-17) for the model you are moving to. `temperature`, `top_p` and `top_k` are errors on Anthropic API version 2026-10-21 and later and on Claude Opus 4.7+, Sonnet 5+ and Fable 5+, which also reject `thinking` with `budget_tokens`; `gpt-6-luna` function calling without reasoning effort `none` is a warning. `capture` and `compare` run the check on the model they call; a rejected parameter makes `compare` FAIL unless `--drop-rejected-params` is given, and every drop is recorded in the reports. The findings appear in `regression.json`, `regression.md` and the hand-over report.
  - The Anthropic API version is now a spec option (`anthropic_version`, default `2023-06-01`, unchanged).
  - `report`: combines scan, Azure and regression reports into `handover.md` and `handover.json`, with a timeline, manual migration list, regression summary and open items.
- New files: `azure_scan.py`, `regress.py`, `handover.py` and `migkit.py`.
- `data/azure_retirements.json`: Azure model retirement dates, fetched 2026-12-16 from Microsoft's retirement schedule page (176 rows, with the lifecycle statements kept as `lifecycle_quotes`).
- `tools/azure_data_from_html.py`: builds the Azure data file from a saved copy of the schedule page. It never fetches anything.
- `examples/prompts.example.jsonl` and `examples/prices.example.json`: a sample prompt set and a prices template with zero values.
- Provider API calls do not follow HTTP redirects.
- `compare` prints an exact McNemar test on the paired pass and fail results. It is informational and does not change the PASS or FAIL result.
- `azure-iac` and `azure-inventory` exit 2 when a file could not be read and nothing gated was found, so a CI gate does not pass on an unread file. Subscription IDs and GUIDs are redacted from every report string. Deployments whose type could not be resolved are listed under "Deployment type unknown (check whether Provisioned)".
- `compare` treats every transport failure as a per-prompt error with the key removed; unexpected failures exit 2 without a traceback. The judge verdict is read from the first JSON object that holds a valid verdict, and conflicting verdicts are an error.
- JSON Schema `pattern` uses ASCII character classes and `$` means end of string.
- README: new Migration kit section, the intro mentions the kit, and the deployment-name limitation points to `azure-iac` and `azure-inventory`.

## 1.3.0

- New composite GitHub Action (`action.yml`): `uses: PitchToShip/model-retirement-scan@main`. Inputs: `path` (default `.`), `fail-within` (default empty, which fails on any finding), `provider` (default `all`), `ignore-case` (default `false`) and `out-dir` (default `model-retirement-report`). Outputs: `findings` (count) and `report-path`. The action runs the scanner from its own folder with the runner's `python3`, passes inputs through environment variables, writes the Markdown report to the job summary, and refuses to scan a path that contains its own folder.
- CI runs the action from the checkout (`uses: ./`) on a clean sample, which must pass, and on a sample with a retiring ID, which must fail. The job checks that outcome explicitly.
- New `--partner-ids` flag (default off, so results are unchanged). It matches Amazon Bedrock spellings (`anthropic.<id>-v1:0`, with an optional region prefix or inside an ARN) and Vertex AI spellings (`<id>@<YYYYMMDD>`) of Anthropic IDs, back to the listed ID. Each such finding is marked "partner platform spelling: the partner sets its own retirement date" in both reports. A spelling of an ID that is not listed is not reported. With the flag, findings also carry a `note` field in `report.json`; without it, no row has that field.
- The action step is written for the runner's `bash -e`: a finding (exit 1) still writes the `findings` and `report-path` outputs and the job summary. An input with a line break is refused. The check that keeps the action's own folder out of the scan compares folders by file identity, so a link or another letter case on a case-insensitive disk does not get past it.
- With `--partner-ids`, text that looks like a partner spelling but names no listed Anthropic ID is read as a default run reads it, so the flag only adds findings (`gpt-4o@20240307` is still reported as `gpt-4o`).
- New Azure Pipelines steps template (`azure-pipelines/model-retirement-scan.yml`) with parameters passed through env. Tested by running its script locally, not on Azure Pipelines.
- README: the CI example is the short `uses:` form. The two-checkout form is kept as an alternative. Partner spellings and the action are documented.

## 1.2.0

- Anthropic and Google Gemini model retirements are covered, alongside OpenAI. The data file now has 254 IDs: 173 OpenAI, 23 Anthropic (from platform.claude.com, which docs.anthropic.com redirects to) and 58 Google Gemini (from aistudio.google.com, which ai.google.dev redirects to). All were fetched 2026-12-16 and re-checked the same day against each page's own Markdown version. Google lists the earliest possible shutdown dates.
- Each model record has a `provider` field. Records without one are read as OpenAI, so schema v1 data files still load. Findings and summary rows in both reports carry `provider`. The report header lists each provider's source URL, fetched date and ID count.
- New `--provider` option (`openai`, `anthropic`, `google`, `all`; default `all`). The name is not case-sensitive. A provider with no IDs in the data file is an error.
- New `--ignore-case` flag. Matching is case-insensitive only when it is given; the default is unchanged.
- `data.source_urls` in `report.json` lists the source page of every provider searched (three by default, one with `--provider`).
- Report notes say that Google's dates are the earliest possible ones and that partner platforms set their own schedules.
- Data file `schema_version` is 2, with a `provider_notes` object (one note per provider) in place of the top-level OpenAI-only source fields.

## 1.1.0

- Short legacy IDs (`ada`, `babbage`, `curie`, `davinci`, `o1`, `o3`, and any ID under 5 characters) are reported only as a quoted string literal or as the value of a model-like key (`model`, `model_name`, `engine`, `deployment`, `MODEL=` style). Bare words and variable names no longer match.
- More file types are scanned: `.html`, `.sql`, `.vue`, `.svelte`, `.xml`, `.properties`, `.mdx`, `.gradle`, plus `Dockerfile`, `Dockerfile.*` and `docker-compose*.yml`/`.yaml`.
- A "Not scanned" section in both reports counts every file that was seen but not read, by reason and by extension, and lists the directories that were pruned.
- Secret masking now covers Bearer tokens longer than 8 characters, AWS access key IDs (AKIA/ASIA), URL credentials, JWT-like strings, and key-named values (password, secret, token, api_key) with spaces around `=`. Quoted values are masked whole.
- New `--fail-within DAYS` option: exit 1 only for findings due within DAYS of `--today`, or already retired. Intended for CI gates. The default is unchanged.
- Report headers show the data source URL and the fetched date.
- Added LICENSE (MIT), .gitignore, and this changelog.
- README: new limitations (deployment names and aliases), a data freshness note, and a GitHub Actions example.
- Fixed: a long line with no spaces (minified code, hex or base64url data) could take minutes to scan. The model-key and key-named-secret patterns no longer start with an open-ended name pattern, and each line is masked once, not once per finding.
- Fixed: a data file with only short IDs crashed with `IndexError`.
- Fixed: the GitHub Actions example scanned the scanner's own files and failed every build. It now checks the code out into `repo/` and scans only that folder.
- Fixed: snippets on a long line with several hits were all cut around the first hit.
- Fixed: a short ID after a command-line flag (`--model o3`) was not reported.
- Fixed: `.gitignore` negation lines (`!pattern`) were dropped, so an allow-list style file (`*` then `!src/`) hid the whole tree and the scan passed with nothing read. A file or folder that matches a negation line is now scanned.
- Masking also covers `pass`, `pwd`, `access_key`, `private_key` and `credentials` key names, key names with more parts after the word (`AWS_SECRET_ACCESS_KEY`, `API_KEY_PROD`), `Authorization` header credentials, values with escaped quotes, and values whose quote does not close on the line.
- UTF-16 files that start with a byte-order mark are read as text. Before, they were counted as binary.

## 1.0.0

- First version: offline scan of model IDs against a retirement data file, with Markdown and JSON reports, longest-match rules, skip rules for `.env` files and secrets, and days-left arithmetic.
