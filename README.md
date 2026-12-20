# Model retirement scan

A small, offline command-line scanner. It finds model IDs in your code that the
provider has scheduled for retirement, and tells you how many days each one has left.

It uses only the Python standard library (Python 3.10 or newer). It never sends
anything over the network and never reads `.env` files.

Want to try it without installing anything? There is a
[browser version](https://polite-beach-0a2fbce0f.8.azurestaticapps.net/). It scans a
folder you drop on the page, or a public GitHub repository, inside your browser. Your
code is not uploaded; for a GitHub repository the page fetches the files from GitHub.

The repository also ships a migration kit, `migkit.py`. It finds Azure OpenAI and Foundry
deployments in your infrastructure code and in `az` output, runs a regression check of
an old and a new model on your own prompts, and combines the results into one hand-over
report. See [Migration kit](#migration-kit-migkitpy) below.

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

Last checked 2026-12-20 against all four official pages (OpenAI, Anthropic, Google Gemini, Azure). OpenAI, Anthropic and Google: no change to any ID, shutdown date or listed replacement in `data/retirements.json`, which keeps its 2026-12-16 fetched dates. Azure: refreshed (`data/azure_retirements.json`, fetched 2026-12-20).

Provider deprecation pages change, and dates can move. The data file is a snapshot, not a live feed. Every report header shows the source URL and the fetched date, so you can see how old the data is. Before you quote a date to anyone or act on a finding, open the source page and check the ID and the shutdown date again. Then update `data/retirements.json`.

Each provider's data is dated separately. The Fetched column in the table above is the date that provider's page was read. Anthropic's Claude Platform on AWS, Claude Models on Google Cloud (Anthropic managed) and Microsoft Foundry follow the Anthropic page's dates. Partner-operated platforms, Amazon Bedrock and Claude Models on Google Cloud (Google managed), set their own schedules, so check them separately.

## Tests

```sh
python3 -m unittest discover -s tests
```

CI runs the suite on Python 3.10, 3.12 and 3.13. The suite also covers the migration kit
(`azure_scan.py`, `regress.py`, `paramcheck.py`, `handover.py` and `migkit.py`), with offline tests only.

The scanner tests cover matching and longest-match rules, partner-platform spellings with `--partner-ids`, the composite action (its inputs, its refusal to scan its own folder, and its exit codes), short legacy IDs, per-provider data and the `--provider` filter, case-insensitive matching, snapshot IDs that share a prefix (such as a dated ID and its alias), the file types scanned, the Not scanned accounting, skip rules, `.env` handling, secret masking, date arithmetic (including already-retired IDs), `--fail-within` gate behaviour, data validation, CLI exit codes, report output, repository hygiene (license, ignore rules, no personal paths), a planted-ID repo built in a temporary folder, long single-line files, UTF-16 files, and the CI example above.

## What it does not do

- It does not change your code. It does not fix or port anything.
- It does not know what your code does with a model. A match means the ID appears in the text. Check each finding by hand.
- It does not call any provider API, so it cannot tell whether a model is still served.
- It does not read dynamic configuration (IDs built at run time from parts, or fetched from a database or secret manager). Those need a manual check.
- **Deployment names and aliases are not detected.** A deployment name is a name you choose, not a model ID. For example, `AZURE_OPENAI_DEPLOYMENT=prod-chat` is not reported, even if the model behind that deployment retires. A line such as `model="gpt-4o"` in the same code is still reported. To cover Azure OpenAI deployments, use `azure-iac` and `azure-inventory` from the migration kit below.
- It covers only the IDs on the OpenAI, Anthropic and Google Gemini deprecation pages. Other providers are not covered, and neither are the separate schedules that partner platforms (Amazon Bedrock, Google-managed Claude, Gemini on Vertex AI) set for their own copies of a model. `--partner-ids` finds the partner spellings of Anthropic IDs, but it does not know the partner's dates.
- It is not a security scanner.

## Migration kit (migkit.py)

`migkit.py` runs the commands of the migration kit. It uses only the standard library and
supports the same Python versions as `scan.py`. Every command has `--help`.

```sh
python3 migkit.py --version
python3 migkit.py azure-iac PATH [--data FILE] [--today YYYY-MM-DD] [--out-dir DIR] [--fail-within DAYS]
python3 migkit.py azure-inventory FILE... [--account NAME] [--out-dir DIR] [--fail-within DAYS]
python3 migkit.py capture --prompts FILE --model SPEC --out FILE [--drop-rejected-params]
python3 migkit.py params --prompts FILE --model SPEC [--json]
python3 migkit.py compare --prompts FILE --old SPEC --new SPEC [--out-dir DIR] [--threshold N] [--drop-rejected-params]
python3 migkit.py report --scan FILE [--azure FILE] [--regression FILE] [--out-dir DIR]
```

Exit codes: `0` success (or PASS, for `compare`), `1` a finding, a failed gate or FAIL,
`2` error. `report` exits only with `0` or `2`. `azure-iac` and `azure-inventory` exit `2`
when a file could not be read and nothing gated was found, so a CI gate never passes on
a file it did not read.

### Azure deployments in Bicep, ARM and Terraform (`azure-iac`)

`azure-iac` reads a folder and reports the model deployments in it. A deployment gets a
retirement date when its model and version are in the Azure retirement data. Deployment
names are covered here, which `scan.py` does not match.

Files read:

- Bicep: `*.bicep`, `*.bicepparam`.
- Terraform: `*.tf`, `*.tfvars`, `*.tf.json`, `*.tfvars.json`.
- JSON: `*.json`, `*.jsonc`: ARM templates and ARM/azd parameter files. Other JSON files
  (package.json, app settings) give no deployment records; `scan.py` still reports model
  IDs found in them.
- YAML: `*.yaml`, `*.yml`, including the azd `ai.yaml` file. A YAML file is reported only
  when it names a model that is in the Azure data, so workflow and compose files do not add
  noise.

The walk uses the same skip rules as `scan.py`: the directories it prunes, gitignored paths,
symbolic links (not followed), binary files, files over 2 MB and `.env` files (never opened).
A Bicep, Terraform or ARM file that cannot be parsed is listed under errors, and the scan
continues. Other JSON that does not parse is skipped without a message.

Resolved values:

- String and number literals.
- Bicep `param` and `var` in the same file. A `.bicepparam` file that names the template,
  or a `<name>.parameters.json` in the same folder, overrides the default.
- ARM `parameters(...)` and `variables(...)`. A parameter file in the same folder overrides
  the default.
- Terraform `variable` defaults, overridden by `terraform.tfvars` and `*.auto.tfvars`, and
  `locals`.
- azd `${NAME=default}` resolves to `default`. `${NAME}` with no default stays unresolved.
- Defaults written as `!empty(x) ? x : 'default'` or `x ?? 'default'` use the default when
  `x` is empty or unset. The Notes section of the Markdown report says so. Each record's
  `notes_resolution` in `azure-report.json` lists the parameters that fell back to a default.

Not resolved: any other expression, such as a loop variable (`d.model.name`,
`each.value.model_name`), a function call, a value from another module or a resource output,
or `${NAME}` with no default. The raw text is kept in `model_name_expr` or
`model_version_expr`. IaC expressions beyond those listed above are not evaluated.

Record kinds:

- `resource`: a deployment resource.
- `config`: a model object in parameters, variables, locals, tfvars or parameter files. It is
  usually the input of a loop.
- A deployment resource inside a loop whose name or model comes from the loop variable has
  match `loop`. The objects that feed the loop are reported as `config` records.

Match values:

| Match | Meaning |
|---|---|
| `retiring` | The name and version are in the Azure data, and the row has a retirement date. |
| `no-date` | The row is in the Azure data, but it has no retirement date. |
| `version-not-pinned` | The name is in the data, but the deployment has no version. `candidates` lists the versions with their dates. |
| `unresolved` | The name or the version is an expression that could not be resolved. |
| `not-listed` | The resolved name is not in the Azure data. This is informational. |
| `fine-tuned` | The name contains `.ft-`. The base name is matched against the fine-tuned rows, and dates are handled as for `retiring`. |
| `loop` | A deployment inside a loop, with a name or model that is not a literal. |

Deployment types, from the SKU name (case-insensitive): `provisioned` (contains
`provisioned`, for example `ProvisionedManaged`, `GlobalProvisionedManaged` or
`DataZoneProvisionedManaged`), `batch` (contains `batch`, for example `GlobalBatch`),
`standard` (`Standard`, `GlobalStandard` or `DataZoneStandard`), `developer` (`Developer`),
`other` (any other name) and `unknown` (no SKU).

Needs manual migration: `needs_manual_migration` is true when the type is `provisioned` or
`batch`, or `versionUpgradeOption` is `NoAutoUpgrade`, and the match is `retiring` or
`fine-tuned`. These records come first in the Markdown report, under "Needs manual
migration". Provisioned deployments show this outlook:

> Provisioned: not auto-upgraded. Create a replacement deployment and move traffic before the retirement date.

The other outlooks, for records that match `retiring` or `fine-tuned`, are:

- Batch: "Batch: not auto-upgraded. Deploy the replacement side by side and resubmit jobs."
- Standard with `NoAutoUpgrade`: "NoAutoUpgrade is set: the deployment stops working at retirement."
- Standard, with a replacement named in Microsoft's schedule: "Standard: Azure upgrades it automatically at retirement, so behaviour changes without a code change. Test the replacement before the date."
- Standard, with no replacement named: "Standard: Microsoft upgrades Standard types automatically at retirement, but its schedule names no replacement for this version yet. Re-check the schedule before the date and test whatever it names."
- Developer and other types: "Check this deployment type's upgrade rules on the lifecycle page."
- Unknown type: "Deployment type unknown: check whether it is Provisioned." Retiring records whose
  type could not be resolved (for example, an SKU passed in from another module) also get
  `type_unknown: true` and their own section, "Deployment type unknown (check whether
  Provisioned)", right after "Needs manual migration".

Every string written to the Azure reports has subscription IDs (`/subscriptions/<redacted>`)
and GUIDs (`<guid>`) removed, and free text goes through the same secret masks as `scan.py`.

Line numbers in JSON and YAML files are best effort. A record can have `line` set to `null`.

Example, run on the fixtures in this repository:

```sh
python3 migkit.py azure-iac tests/fixtures/azure --today 2026-12-16 --out-dir ./azure-iac-report
```

```
28 deployment record(s) in 18 input(s); 20 retiring, 5 need manual migration; 0 error(s). Reports: /abs/path/azure-iac-report
```

The command exits `1`, because there are retiring deployments. The reports are
`azure-iac-report/azure-report.md` and `azure-report.json`.

### Live inventory (`azure-inventory`)

You run the Azure CLI yourself. The tool only reads the JSON that the CLI prints. It never
calls Azure and never sees a credential:

```sh
az cognitiveservices account deployment list -g <resource-group> -n <account> -o json > deployments.json
python3 migkit.py azure-inventory deployments.json --today 2026-12-16 --out-dir ./azure-inventory-report
```

- Several outputs can be given as several files (`azure-inventory acct-a.json acct-b.json`),
  or concatenated into one file.
- `-` reads standard input: `az ... -o json | python3 migkit.py azure-inventory -`.
- Each input can be a JSON array, an object with a `value` array, or a single deployment
  object. UTF-8 files and UTF-16 files with a byte-order mark are read.
- `--account NAME` fills in the account name when a deployment has no `id`. A deployment with
  no model name is listed as skipped.
- The report is a point-in-time export. Run the command again to refresh it.
- Subscription IDs are never written to any report. Resource group and account names are.

### Regression tests (`capture`, `compare`)

The prompt file is JSON Lines: one object per line, and blank lines are allowed. Each object has:

- `id`: a unique string.
- `messages` (a list of `role` and `content`, with roles `system`, `user` and `assistant`) or
  `prompt` (a string, with an optional `system`). Use one or the other.
- `params` (optional): `max_tokens` and `temperature` are mapped to each provider. Other keys
  are passed through to the request unchanged.
- `checks` (optional): see the list below.

This line is the `classify-ticket` example from `examples/prompts.example.jsonl`:

```json
{"id": "classify-ticket", "system": "Classify the support ticket. Reply with exactly one word: billing, technical or other.", "prompt": "I was charged twice for my subscription this month.", "params": {"max_tokens": 5}, "checks": {"expected": "billing", "exact": true, "ignore_case": true}}
```

Per-prompt checks, run on each answer:

- `expected`: with `exact: true`, the answer must equal the text after trimming spaces at the
  ends. With `normalize_whitespace: true`, runs of whitespace are collapsed first. Without
  `exact`, the expected text must appear somewhere in the answer.
- `json`: the answer must parse as JSON. One Markdown code fence around the answer is removed first.
- `json_schema`: the JSON answer is checked against a subset of JSON Schema. The supported
  keywords are `type`, `properties`, `required`, `additionalProperties`, `items`, `enum`,
  `const`, `minLength`, `maxLength`, `minimum`, `maximum`, `exclusiveMinimum`,
  `exclusiveMaximum`, `minItems`, `maxItems`, `pattern`, `anyOf`, `oneOf` and `allOf`.
  Annotation keywords (`$schema`, `title`, `description`, `$id`, `default`, `examples`) are
  ignored. Any other keyword makes the check fail with "unsupported schema keyword", so a
  schema cannot pass silently.
- `must_contain` and `must_not_contain`: lists of strings.
- `regex`: a list of patterns. Each must match. An invalid pattern stops the run before any call.
- `min_chars` and `max_chars`: length limits.
- `ignore_case`: applies to `expected`, `must_contain` and `must_not_contain`.

An unknown check key stops the run before any call, so a typo cannot skip a check.

Comparison checks, run only when both the old and the new calls succeeded:

- `length_ratio`: fails when the old answer has at least 20 characters and the new/old length
  ratio is above `--max-length-ratio` (default `2.0`), or below its inverse.
- `refusal`: fails when the new answer is a refusal and the old one was not. A refusal is
  flagged by the provider or by a text check on short answers (under 400 characters). When
  the old answer refused and the new one does not, the report adds the note "no longer refuses"
  without failing.
- `same_as_old`: compares the answers after removing whitespace differences. It fails only
  with `--require-same-as-old`.
- `judge`: with `--judge SPEC`, a judge model is given the prompt, the old answer and the new
  answer. It must return `equivalent`, `better` or `worse`. `worse` fails. A reply that cannot
  be parsed is counted as a judge error, which is not a failure.

A prompt passes when its new answer succeeds and passes every enabled check. A prompt
whose old answer passed the per-prompt checks and whose new answer fails them is marked as a
regression. The run is PASS when the pass rate is at least `--threshold` (default `0.95`).

Model specs have the form `provider:model?option=value&option=value`:

| Spec | Key read from the environment | Options |
|---|---|---|
| `openai:MODEL` | `OPENAI_API_KEY` | `base_url`, `key_env` |
| `azure:DEPLOYMENT` | `AZURE_OPENAI_API_KEY` | `endpoint` (or `AZURE_OPENAI_ENDPOINT`), `api_version` (default `2024-10-21`), `key_env` |
| `anthropic:MODEL` | `ANTHROPIC_API_KEY` | `base_url`, `key_env`, `anthropic_version` (default `2023-06-01`) |
| `gemini:MODEL` | `GEMINI_API_KEY`, or `GOOGLE_API_KEY` if that is not set | `base_url`, `key_env` |
| `replay:FILE` | none | none. Reads a capture file. |

`key_env=NAME` makes the tool read the key from another variable. An Azure endpoint must start
with `https://`. A missing key stops the run before any call is made.

Capture, then replay. Record the old model's answers while it is still served:

```sh
python3 migkit.py capture --prompts prompts.jsonl --model openai:<old-model> --out baseline.jsonl
```

After the shutdown date, compare the saved answers with the new model. The old side makes no call:

```sh
python3 migkit.py compare --prompts prompts.jsonl --old replay:baseline.jsonl --new openai:<new-model> --out-dir ./regression-report
```

A capture stores a hash of each prompt. If a prompt in the file has changed since the capture,
that prompt is reported as an error.

Prices: the tool ships no prices. To see cost figures, pass `--prices FILE`. The file has a
`models` object, keyed by `provider:model`, with `input_per_million` and `output_per_million`
values and a `source` and `checked` date for each. `examples/prices.example.json` holds zeros
and must be filled in from each vendor's pricing page. A model with no entry has a null cost
and a note in the report. The costs are estimates from your file, not vendor bills.

Exit codes: `capture` exits `0` when every call succeeded, `1` when some calls failed (the
file is still written), and `2` on error. `compare` exits `0` on PASS, `1` on FAIL and `2` on
error.

The report also gives an exact McNemar test on the paired pass and fail results. It is for
information only. PASS and FAIL depend only on the pass rate and the threshold.

Safety:

- Keys are read only from the environment variables in the table. They are never written to
  any output, capture, report or error message.
- Redirects are not followed.
- The tool makes calls only when you run `capture`, or `compare` with a live spec. Those calls
  are billed by the vendor to your account. A `replay:` spec makes no call.
- Capture files contain the model's answers. Review them before you share them.
- Reports show model outputs as the models returned them. The secret masking used for
  `scan.py` is not applied to them.

### Parameter compatibility (`params`)

Newer models reject some request parameters. `params` checks the `params` of every prompt in
the prompt file against the rules for one model spec, before any call is made:

```sh
python3 migkit.py params --prompts prompts.jsonl --model anthropic:<new-model>
```

The rules are data, in `data/param_rules.json`: provider, a model-name pattern, the parameters
affected, a severity, a source URL and a `checked` date (all `2026-12-17`). An `error` is a
parameter the model rejects. A `warning` is one that needs attention. The rules cover:

- Anthropic API version `2026-10-21` and later: `temperature`, `top_p` and `top_k` return
  HTTP 400 on every model.
- Claude Opus 4.7 and later, Sonnet 5 and later, and Fable 5 and later: the same three
  parameters, and `thinking` with `type: enabled` and `budget_tokens`, are rejected (HTTP 400).
- OpenAI `gpt-6-luna` (warning only): Chat Completions function calling needs
  `reasoning_effort` `"none"`. The tool warns when `tools` or `functions` is set without it.

A model with no matching rule, or an unknown provider, gives no finding. That means "no known
rule", not "accepted". The source URLs are the vendors' base documentation pages and are marked
`verify`: confirm the exact page before you quote a rule to anyone.

`params` exits `0` with no findings, `1` with any finding (errors and warnings) and `2` on bad
input (missing file, bad spec, a `replay:` spec). It makes no network call.

`capture` and `compare` run the same check on the model they call (for `compare`, the new
side; a `replay:` side is not checked) and print the findings to stderr. `compare` writes them
to the `parameters` block of `regression.json` and to a "Parameters the new model rejects or
changes" section of `regression.md`, and `report` repeats that section and adds open items.
By default the rejected parameters are still sent, and a rejected (error) finding makes the
`compare` result FAIL whatever the pass rate, and `capture` exit `1`. Warnings are reported and
do not change the result.

`--drop-rejected-params` (on `capture` and `compare`) leaves rejected parameters out of the
calls to that model instead. Every drop is recorded: in `regression.json` (`parameters.dropped`),
the report notes and the hand-over report, and in the capture header (`dropped_params`). Answers
made without a parameter such as `temperature` can differ from the old model's, so read them
with that in mind. The old side is never changed.

The Anthropic API version is the `anthropic_version` option of the spec, for example
`anthropic:claude-sonnet-4-5?anthropic_version=2026-10-21`. The default, `2023-06-01`, is the
version this kit has always sent. Review that default before you move to a newer model:
newer versions change what is accepted (version `2026-10-21` rejects sampling parameters). The version in
use is shown in the parameters section.

### Hand-over report (`report`)

`report` combines the JSON written by the other commands into `handover.md` and
`handover.json` in `--out-dir` (default `handover-report`):

- `--scan FILE`: a `report.json` from `scan.py`. Can be repeated.
- `--azure FILE`: an `azure-report.json` from `azure-iac` or `azure-inventory`. Can be repeated.
- `--regression FILE`: a `regression.json` from `compare`. Can be repeated.

At least one input is required. A file given under the wrong flag, or a file that is not JSON
or lacks the required fields, stops the run with exit `2`, and the error names the file.
`--title` sets the report title. `--today` sets the reference date, and days left are
recomputed from it. `--stale-days` (default `30`) sets how old vendor data can be before the
report flags it.

The report has these sections, in order:

1. Title, date, and one line per input.
2. Summary: retiring items, the earliest date, records that need manual migration, regression
   runs with PASS and FAIL counts, and the number of open items.
3. What retires when: one table, soonest first. It covers code findings and Azure deployments.
4. Manual migration needed: the Azure records that need it.
5. Behaviour change (regression runs): one part per run, with the old and new specs, the prompt
   file hash, the result, the pass rate against the threshold, regressions, latency, tokens,
   cost, and judge counts.
   Then a section, "Parameters the new model rejects or changes", with each run's parameter
   findings (parameter, severity, rule, source, whether it was dropped). A regression file
   made before the check existed is marked "Not recorded".
6. What is left: open items, each with a reason. These cover a retiring model with no
   regression run for it (matched by name, case-insensitive), a FAIL run, errors, unpinned or
   unresolved Azure records, a missing replacement, scan errors and files not scanned, data
   older than `--stale-days`, and items that are already retired.
7. Sources and limits.

### End-to-end example

```sh
# 1. Code scan (offline)
python3 scan.py ./my-repo --out-dir ./scan-report

# 2. Azure deployments: from the source tree, and from the live account
python3 migkit.py azure-iac ./my-repo --out-dir ./azure-iac-report
az cognitiveservices account deployment list -g <resource-group> -n <account> -o json > deployments.json
python3 migkit.py azure-inventory deployments.json --out-dir ./azure-inventory-report

# 3. Regression: capture the old model before it shuts down, then compare after
python3 migkit.py capture --prompts prompts.jsonl --model openai:<old-model> --out baseline.jsonl
python3 migkit.py compare --prompts prompts.jsonl --old replay:baseline.jsonl --new openai:<new-model> --out-dir ./regression-report

# 4. Hand-over report
python3 migkit.py report --scan ./scan-report/report.json \
  --azure ./azure-iac-report/azure-report.json \
  --azure ./azure-inventory-report/azure-report.json \
  --regression ./regression-report/regression.json \
  --out-dir ./handover-report
```

Steps 1, 2 and 4 make no network calls. Step 3 calls the new model's API, and that call is billed
to your account. Step 3 needs the key variable for the provider you use in the environment
(for `openai:` models, `OPENAI_API_KEY`). The offline commands (`scan.py`, `azure-iac`,
`azure-inventory` and `report` on the fixtures) are also run by CI.

### Data

The Azure retirement data is `data/azure_retirements.json`, built from:

- Source: https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirement-schedule
- Fetched 2026-12-20. The page's own updated-at stamp still reads 2026-12-16T01:08:00Z, but the table text changed after the 2026-12-16 fetch (see CHANGELOG 1.4.1).
- Lifecycle page: https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirements.
  Its statements on upgrades and migration are kept in `lifecycle_quotes`.

The file has 174 rows. 172 rows have a retirement date. Each row has a name, a version, a section, a replacement and
footnotes. When the same name and version appear in two sections, the row from the section
"sold by Azure" is used.

To refresh the file, save the page yourself, then run the converter. It never fetches anything:

```sh
curl -sSL -o schedule.html \
  https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirement-schedule
python3 tools/azure_data_from_html.py schedule.html --fetched 2026-12-20 > data/azure_retirements.json
```

### Limits

- IaC expressions beyond the ones listed above are not evaluated.
- YAML support is a small subset of YAML: block mappings and sequences. Anchors, tags, block
  scalars and flow collections are kept as text. Only azd-style configs that name a model in the
  Azure data are reported.
- The recorded vendor responses in the tests are written by hand from the documented API
  shapes. They are not captured from live calls.
- The refusal check is a heuristic.
- Judge verdicts are opinions of a model.
- A regression run covers only the prompts in your prompt set.
- Azure dates are Microsoft's. They differ from the direct OpenAI and Anthropic dates that
  `scan.py` uses.
- The GitHub Action and the Azure Pipelines template run only `scan.py`.

## Need help migrating?

The scanner is free and always will be. If you would rather hand the change over, PitchToShip does paid migrations: we take the scan results, move each call to the replacement model on a branch, run your own tests, and send a short report of what changed. Replacement models can behave differently, so prompts may need retuning, and we say so where we see it.

There are two fixed prices, in US dollars, per repository:

- **Audit, $300.** We run the scan and send a written list of every call to a retiring model, its cut-off date and a suggested replacement.
- **Migration, $500.** The audit, plus the change itself: each call moved to the replacement model on a branch, your own tests run before and after, and the short report.

Write to hello@pitchtoship.com first with the repository size and your deadline. If you are not sure your repository fits these prices, write first.
