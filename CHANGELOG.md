# Changelog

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
