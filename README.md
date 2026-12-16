# Model retirement scan

A small, offline command-line scanner. It finds model IDs in your code that the
provider has scheduled for retirement, and tells you how many days each one has left.

It uses only the Python standard library (Python 3.10 or newer). It never sends
anything over the network and never reads `.env` files.

Want to try it without installing anything? There is a
[browser version](https://polite-beach-0a2fbce0f.8.azurestaticapps.net/). It scans a
folder you drop on the page, or a public GitHub repository, inside your browser. Your
code is not uploaded; for a GitHub repository the page fetches the files from GitHub.

## Run it

```sh
python3 scan.py /path/to/repo
python3 scan.py /path/to/repo --today 2026-12-16 --out-dir ./scan-report
python3 scan.py /path/to/repo --data data/retirements.json
python3 scan.py /path/to/repo --fail-within 60
python3 scan.py /path/to/repo --provider anthropic
python3 scan.py /path/to/repo --ignore-case
python3 scan.py /path/to/repo --partner-ids
```

Options:

- `path`: the directory to scan.
- `--today YYYY-MM-DD`: the reference date for "days left". Default: the system date.
- `--data FILE`: the retirement data file. Default: `data/retirements.json`.
- `--out-dir DIR`: where `report.md` and `report.json` are written. Default: `./model-retirement-report`.
- `--fail-within DAYS`: exit 1 only for findings due within DAYS of `--today`, or already retired. Use it as a CI gate. Default: exit 1 for any finding.
- `--provider NAME`: search only the IDs of one provider: `openai`, `anthropic`, `google`, or `all`. Default: `all`. The name is not case-sensitive. An error (exit 2) if the data file has no IDs for that provider.
- `--ignore-case`: match IDs regardless of letter case. Default: off (case-sensitive). Each match is reported under the spelling in the data file.
- `--partner-ids`: also match the Amazon Bedrock and Vertex AI spellings of Anthropic IDs (see "Partner-platform spellings" below). Default: off, so results are the same as before 1.3.0.

Exit codes:

- `0`: no findings. With `--fail-within`, no finding is due within the window.
- `1`: at least one finding. With `--fail-within`, at least one finding is due within the window or already retired.
- `2`: error (bad path, bad data file, bad date, bad arguments).

### GitHub Action

The repository ships a composite action (`action.yml`). It runs the scanner from its own folder, scans only `path`, writes the Markdown report to the job summary, and fails the step when there is a finding. The step's `findings` output is the number of findings.

```yaml
name: model-retirement-check
on: [push, pull_request]
permissions:
  contents: read
jobs:
  scan:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Fail if a model retires within 60 days
        uses: PitchToShip/model-retirement-scan@main
        with:
          fail-within: 60
```

This example tracks the default branch. Pin a tag or commit in place of `@main` if you need a fixed version.

| Input | Default | Meaning |
|---|---|---|
| `path` | `.` | Directory to scan, relative to the workspace. The action's own folder must not be inside it. |
| `fail-within` | empty | Fail only for findings due within this many days, or already retired. Empty fails on any finding. |
| `provider` | `all` | `openai`, `anthropic`, `google` or `all`. |
| `ignore-case` | `false` | `true` matches IDs regardless of letter case. |
| `out-dir` | `model-retirement-report` | Where `report.md` and `report.json` are written, relative to the workspace. |

| Output | Meaning |
|---|---|
| `findings` | Number of findings. |
| `report-path` | Absolute path of `report.md`. |

Both outputs are also set when the step fails because of a finding, so a later step with `if: always()` can read them. They are empty when the scan itself fails (exit 2).

The step exits 0 when the gate passes, 1 when there is a finding (within `fail-within` days when that is set), and 2 on an error such as a bad input.

The step needs `python3` (3.10 or later) and `bash` on the runner. The GitHub-hosted Linux and macOS images have both. Windows runners are not supported. The step needs no token and no permissions beyond reading the checked-out code. Inputs are passed to the script through environment variables, and an input that contains a line break is refused.

The action has no input for `--partner-ids`, `--today` or `--data`. Use the two-checkout form below if you need those flags.

To keep the report, upload it as an artifact:

```yaml
      - uses: actions/upload-artifact@v4
        if: always()
        with:
          name: model-retirement-report
          path: model-retirement-report/
```

### Alternative: two checkouts

Use this form if you want to run the scanner script directly, or to pin the scanner and your code separately.

Your code is checked out into `repo/` and the scanner into `scanner/`, side by side, and
only `repo` is scanned. Keep the scanner outside the folder you scan: its own data file,
README and tests are full of retiring model IDs, so a scan that includes them always fails.

```yaml
name: model-retirement-check
on: [push, pull_request]
jobs:
  scan:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          path: repo
      - uses: actions/checkout@v4
        with:
          repository: PitchToShip/model-retirement-scan
          path: scanner
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Fail if a model retires within 60 days
        run: python3 scanner/scan.py repo --fail-within 60 --out-dir scan-report
      - uses: actions/upload-artifact@v4
        if: always()
        with:
          name: model-retirement-report
          path: scan-report/
```

### Azure Pipelines

A steps template is in `azure-pipelines/model-retirement-scan.yml`. Check out your code and this repository side by side and call the template:

```yaml
resources:
  repositories:
    - repository: mrs
      type: github
      name: PitchToShip/model-retirement-scan
      endpoint: my-github-connection   # your GitHub service connection
steps:
  - checkout: self
  - checkout: mrs
  - template: azure-pipelines/model-retirement-scan.yml@mrs
    parameters:
      path: $(Build.SourcesDirectory)/my-repo
      failWithin: "60"
```

Parameters: `path` (required), `failWithin` (empty fails on any finding), `provider` (`all`, `openai`, `anthropic`, `google`), `scannerDir` and `outDir`. The step exits 1 on findings, 2 on errors, and attaches the Markdown report to the run summary. The template has been tested by running its script locally, not on Azure Pipelines itself.

## What it scans

- Source and config files, including `.py`, `.js`, `.ts`, `.go`, `.rb`, `.java`, `.rs`, `.cs`, `.php`, `.kt`, `.swift`, `.sh`, `.yaml`, `.yml`, `.toml`, `.ini`, `.cfg`, `.conf`, `.json`, `.md`, `.mdx`, `.txt`, `.html`, `.sql`, `.vue`, `.svelte`, `.xml`, `.properties`, `.gradle`, `.tf`, and Jupyter notebooks (`.ipynb`).
- `Dockerfile`, `Dockerfile.*`, `docker-compose*.yml`/`.yaml`, and `Makefile`.
- Example env files only: `.env.example`, `.env.sample`, `.env.template`, or any `*.example`, `*.sample`, `*.template` file.

## What it skips

- Directories: `.git`, `node_modules`, `venv`, `.venv`, `env`, `dist`, `build`, `__pycache__`, `vendor`, `target`, and similar caches.
- Entries matched by the root `.gitignore`. This is a simplified reader: basename and path globs, and trailing-slash directory patterns. A negation line (`!pattern`) keeps a matching file or folder in the scan, wherever the line sits in the file. Nested `.gitignore` files are not read.
- Any `.env`, `.env.local`, `.env.production`, `*.env` file. These are never opened.
- Files larger than 2 MB.
- Binary files (a NUL byte in the first 8 KB). UTF-16 text is read when the file starts with a byte-order mark; without one it counts as binary.
- Symbolic links.
- Files with any other extension (for example images, archives and lock files).

Skipped files are not silent. Each report has a **Not scanned** section, which counts
every file that was seen but not read, by reason (binary, too large, unsupported
extension, gitignored, env file, symlink, unreadable) and by extension. It also lists
the directories that were pruned. A clean result does not cover these files, so check
that section before you rely on a "no findings" result.

Unreadable files are listed under errors. They do not stop the scan.

## How matching works

- A model ID matches only as a whole token. `gpt-4o` does not match inside `gpt-4o-mini`. A dot counts as part of an ID only when a letter or digit follows it, so `gpt-4o.` at the end of a sentence still matches.
- When several IDs could match at the same spot, the longest one wins.
- Matching is case-sensitive by default. With `--ignore-case`, `GPT-4O` matches `gpt-4o`. This also applies to the short legacy IDs, so a quoted name such as `"Ada"` or `"Curie"` is reported with that flag. The IDs of one provider can be searched alone with `--provider`.
- A provider prefix before the ID does not stop a match: `anthropic/claude-3-haiku-20240307`, `models/gemini-2.0-flash` and `publishers/google/models/gemini-2.0-flash-001` are all reported.
- Short legacy IDs (`ada`, `babbage`, `curie`, `davinci`, `o1`, `o3`, and any ID under 5 characters) match only as a quoted string literal (`"o1"`), as the value of a model-like key (`model`, `model_name`, `engine`, `deployment`, or an env-style `OPENAI_MODEL=o1`), or after a model-like command-line flag (`--model o3`, `--deployment-name curie`). A bare word or a variable name such as `x = o1 + o3` is not reported. Neither is a short ID after a one-letter flag (`-m o1`), in Markdown backticks, or in plain prose ("the o3 model"). A quoted string that is exactly the ID is reported even when it is not a model, for example `strings.Contains(s, "o1")`. Check those by hand.
- Partner-platform spellings are not matched unless you pass `--partner-ids`. One kind is matched without it: an undated alias that is in the data file, followed by a Vertex date. `claude-opus-4-5@20251101` and `claude-sonnet-4-5@20250929` are reported as `claude-opus-4-5` and `claude-sonnet-4-5`. Check those against the platform's own schedule.

### Partner-platform spellings

With `--partner-ids`, two spellings of Anthropic IDs are matched. Only Anthropic IDs have them in the data file.

- Amazon Bedrock: `anthropic.<id>-v1:0`. An optional region prefix (`us.`, `eu.`, `apac.`, `global.` and similar) is allowed, and the spelling is also found inside an ARN. For example, `anthropic.claude-3-haiku-20240307-v1:0` and `arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-3-haiku-20240307-v1:0` both match `claude-3-haiku-20240307`.
- Vertex AI: `<id>@<YYYYMMDD>`. For example, `claude-3-haiku@20240307` matches `claude-3-haiku-20240307`. If the dated ID is not in the data file but the undated alias is, the alias is reported.

Only a listed ID matches. `anthropic.claude-9-future-v1:0` is not reported, because `claude-9-future` is not in the data file. Older Bedrock names that do not follow the pattern, such as `anthropic.claude-v2:1` and `anthropic.claude-instant-v1`, are not matched.

Every such finding is marked "partner platform spelling: the partner sets its own retirement date", in the report tables and in the `note` field of `report.json`. The date in the data file is the Anthropic API date, not the partner's. Check the partner's own schedule before you act on a finding.

The flag only adds findings. Text that looks like a partner spelling but names no listed Anthropic ID is read as it is without the flag, so `gpt-4o@20240307` is still reported as `gpt-4o`. One finding changes its label: `claude-opus-4-5@20251101` is reported as the dated ID `claude-opus-4-5-20251101` with the partner mark, in place of the alias `claude-opus-4-5`.

## Reports

`report.md` has a header with the scanned path, one line per provider (its source URL, fetched date and number of IDs), the provider filter, the matching mode, and the date used for days left. It then has a summary table sorted by soonest shutdown (model ID, provider, shutdown date, days left, status, replacement), a findings table (file, line, model ID, provider, shutdown date, days left, replacement, and a trimmed snippet), errors, and the Not scanned section.

`report.json` has the same data in machine-readable form, with `data.source_urls` and `data.fetched`, the `not_scanned` counts, and the list of skipped and unreadable files. Each finding and summary row has a `provider` field. That is the only change to the JSON layout from 1.1.0. With `--partner-ids`, a partner-platform finding also has a `note` field (see "Partner-platform spellings"); without the flag, no row has that field. `data.source_urls` lists the source page of every provider that was searched, so a default run now lists three URLs, and a run with `--provider openai` lists one.

Secrets in snippets are masked:

- `sk-...` keys and long random-looking strings keep their first four characters, then `****`.
- Bearer tokens longer than 8 characters, the credential in an `Authorization` header (the scheme word, such as `Basic`, is kept), AWS access key IDs (`AKIA`/`ASIA`), URL credentials (`scheme://user:password@host`), and JWT-like strings (three base64url segments) are masked completely.
- Values of keys named like `password`, `passwd`, `pwd`, `pass`, `passphrase`, `secret`, `token`, `api_key`, `access_key`, `private_key`, `auth` and `credentials` are masked completely. More name parts may follow the word (`AWS_SECRET_ACCESS_KEY`, `API_KEY_PROD`). Quoted values are masked whole, including values with spaces or escaped quotes. If a quote does not close on the line, the rest of the line is masked. Spaces around `=` or `:` are allowed.

Masking is by pattern, so it cannot catch everything. A short secret under a key name that is not in the list above (for example `DB_CONN=abc123`), or passed as a bare argument, is not masked. Some ordinary text can match, for example a long dotted identifier that looks like a JWT, or `token_limit = 4096`. Over-masking is intended. Read the report before you share it.

Both reports also contain the full path of the scanned folder, and `report.json` contains the full path of the data file.

## Data source

`data/retirements.json` was built from:

| Provider | Source page | Fetched | Model IDs |
|---|---|---|---|
| OpenAI | https://developers.openai.com/api/docs/deprecations | 2026-12-16 | 173 |
| Anthropic | https://platform.claude.com/docs/en/about-claude/model-deprecations (the docs.anthropic.com address redirects here) | 2026-12-16 | 23 |
| Google Gemini | https://aistudio.google.com/docs/deprecations (the ai.google.dev/gemini-api/docs/deprecations address redirects here) | 2026-12-16 | 58 |

Each model record has a `provider` field (`openai`, `anthropic` or `google`). A record without one is read as OpenAI, so schema v1 files still load. `data.schema_version` is now 2 and `provider_notes` holds one note per provider.

The first fetch of each page used a summarising web tool. Each provider's rows were then re-checked
the same day against the page's own Markdown version (add `.md` to the URL). For OpenAI and Anthropic,
every ID, shutdown date and notice date matched. For Google, every ID and shutdown date matched (the
page gives no notice dates). For Anthropic and Google the check was run by script in both directions,
so no dated row on either page is missing from the file.
The file has 254 model IDs: 173 OpenAI, 23 Anthropic and 58 Google Gemini. For OpenAI, entries from the page's feature
and endpoint tables (fine-tuning, Assistants API, `/v1/audio/translations`, and similar) are not model IDs, so they are not in the file.

Anthropic rows come from the Model status table and the Deprecation history. Only dated retirements are included. Active models with a "not sooner than" date, and `claude-mythos-preview` (date to be announced), are left out. The undated aliases `claude-opus-4-5` and `claude-sonnet-4-5` are included because the page names them in the same retirement. Google Gemini rows are the dated shutdowns in the page's tables. Models the page marks N/A, or with no shutdown date announced, are left out. The Google page gives no notice dates, so `notice_date` is omitted for those rows.

Google's page says its shutdown dates are the earliest possible dates, and that the exact date is announced later. So for a Gemini ID that is still upcoming, "days left" is the shortest it can be. Every Gemini row dated before the fetch date is listed on the page as deprecated. For five of them (`gemini-4-argon`, `gemini-2.5-pro`, `gemini-2.5-flash`, `gemini-embedding-2-preview`, `gemini-omni-1.1-flash`) the page says requests are routed to the replacement model from that date instead of failing. The report still shows these as already retired, because requests no longer reach the old model. The Google dates are for the Gemini API. Vertex AI has its own schedule.

To update: edit `data/retirements.json`. Every entry needs `id`, `shutdown_date` (ISO format), `replacement`, `source_url`, `fetched`, and `provider` (`openai`, `anthropic` or `google`; a missing one means `openai`). `notice_date` is optional. The loader rejects duplicate IDs across all providers.

### Data freshness

Provider deprecation pages change, and dates can move. The data file is a snapshot, not a live feed. Every report header shows the source URL and the fetched date, so you can see how old the data is. Before you quote a date to anyone or act on a finding, open the source page and check the ID and the shutdown date again. Then update `data/retirements.json`.

Each provider's data is dated separately. The Fetched column in the table above is the date that provider's page was read. Anthropic's Claude Platform on AWS, Claude Models on Google Cloud (Anthropic managed) and Microsoft Foundry follow the Anthropic page's dates. Partner-operated platforms, Amazon Bedrock and Claude Models on Google Cloud (Google managed), set their own schedules, so check them separately.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The suite covers matching and longest-match rules, partner-platform spellings with `--partner-ids`, the composite action (its inputs, its refusal to scan its own folder, and its exit codes), short legacy IDs, per-provider data and the `--provider` filter, case-insensitive matching, snapshot IDs that share a prefix (such as a dated ID and its alias), the file types scanned, the Not scanned accounting, skip rules, `.env` handling, secret masking, date arithmetic (including already-retired IDs), `--fail-within` gate behaviour, data validation, CLI exit codes, report output, repository hygiene (license, ignore rules, no personal paths), a planted-ID repo built in a temporary folder, long single-line files, UTF-16 files, and the CI example above.

## What it does not do

- It does not change your code. It does not fix or port anything.
- It does not know what your code does with a model. A match means the ID appears in the text. Check each finding by hand.
- It does not call any provider API, so it cannot tell whether a model is still served.
- It does not read dynamic configuration (IDs built at run time from parts, or fetched from a database or secret manager). Those need a manual check.
- **Deployment names and aliases are not detected.** A deployment name is a name you choose, not a model ID. For example, `AZURE_OPENAI_DEPLOYMENT=prod-chat` is not reported, even if the model behind that deployment retires. A line such as `model="gpt-4o"` in the same code is still reported.
- It covers only the IDs on the OpenAI, Anthropic and Google Gemini deprecation pages. Other providers are not covered, and neither are the separate schedules that partner platforms (Amazon Bedrock, Google-managed Claude, Gemini on Vertex AI) set for their own copies of a model. `--partner-ids` finds the partner spellings of Anthropic IDs, but it does not know the partner's dates.
- It is not a security scanner.

## Need help migrating?

The scanner is free and always will be. If you would rather hand the change over, PitchToShip does paid migrations: we take the scan results, move each call to the replacement model on a branch, run your own tests, and send a short report of what changed. Replacement models can behave differently, so prompts may need retuning, and we say so where we see it.

There are two fixed prices, in US dollars, per repository:

- **Audit, $300.** We run the scan and send a written list of every call to a retiring model, its cut-off date and a suggested replacement.
- **Migration, $1,500.** The audit, plus the change itself: each call moved to the replacement model on a branch, your own tests run before and after, and the short report.

You can [pay by card](https://pages.razorpay.com/model-retirement-help), or write to hello@pitchtoship.com first with the repository size and your deadline. If you are not sure your repository fits these prices, write first.
