# Model retirement scan

A small, offline command-line scanner. It finds model IDs in your code that the
provider has scheduled for retirement, and tells you how many days each one has left.

It uses only the Python standard library (Python 3.10 or newer). It never sends
anything over the network and never reads `.env` files.

## Run it

```sh
python3 scan.py /path/to/repo
python3 scan.py /path/to/repo --today 2026-12-16 --out-dir ./scan-report
python3 scan.py /path/to/repo --data data/retirements.json
python3 scan.py /path/to/repo --fail-within 60
```

Options:

- `path`: the directory to scan.
- `--today YYYY-MM-DD`: the reference date for "days left". Default: the system date.
- `--data FILE`: the retirement data file. Default: `data/retirements.json`.
- `--out-dir DIR`: where `report.md` and `report.json` are written. Default: `./model-retirement-report`.
- `--fail-within DAYS`: exit 1 only for findings due within DAYS of `--today`, or already retired. Use it as a CI gate. Default: exit 1 for any finding.

Exit codes:

- `0`: no findings. With `--fail-within`, no finding is due within the window.
- `1`: at least one finding. With `--fail-within`, at least one finding is due within the window or already retired.
- `2`: error (bad path, bad data file, bad date, bad arguments).

### CI gate example (GitHub Actions)

This example tracks the default branch. Pin a commit with `ref:` if you need a fixed version.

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
- Matching is case-sensitive.
- Short legacy IDs (`ada`, `babbage`, `curie`, `davinci`, `o1`, `o3`, and any ID under 5 characters) match only as a quoted string literal (`"o1"`), as the value of a model-like key (`model`, `model_name`, `engine`, `deployment`, or an env-style `OPENAI_MODEL=o1`), or after a model-like command-line flag (`--model o3`, `--deployment-name curie`). A bare word or a variable name such as `x = o1 + o3` is not reported. Neither is a short ID after a one-letter flag (`-m o1`), in Markdown backticks, or in plain prose ("the o3 model"). A quoted string that is exactly the ID is reported even when it is not a model, for example `strings.Contains(s, "o1")`. Check those by hand.

## Reports

`report.md` has a header with the scanned path, the data source URL, the fetched date, and the date used for days left. It then has a summary table sorted by soonest shutdown, one row per finding (file, line, model ID, shutdown date, days left, suggested replacement, and a trimmed snippet), errors, and the Not scanned section.

`report.json` has the same data in machine-readable form, with `data.source_urls` and `data.fetched`, the `not_scanned` counts, and the list of skipped and unreadable files.

Secrets in snippets are masked:

- `sk-...` keys and long random-looking strings keep their first four characters, then `****`.
- Bearer tokens longer than 8 characters, the credential in an `Authorization` header (the scheme word, such as `Basic`, is kept), AWS access key IDs (`AKIA`/`ASIA`), URL credentials (`scheme://user:password@host`), and JWT-like strings (three base64url segments) are masked completely.
- Values of keys named like `password`, `passwd`, `pwd`, `pass`, `passphrase`, `secret`, `token`, `api_key`, `access_key`, `private_key`, `auth` and `credentials` are masked completely. More name parts may follow the word (`AWS_SECRET_ACCESS_KEY`, `API_KEY_PROD`). Quoted values are masked whole, including values with spaces or escaped quotes. If a quote does not close on the line, the rest of the line is masked. Spaces around `=` or `:` are allowed.

Masking is by pattern, so it cannot catch everything. A short secret under a key name that is not in the list above (for example `DB_CONN=abc123`), or passed as a bare argument, is not masked. Some ordinary text can match, for example a long dotted identifier that looks like a JWT, or `token_limit = 4096`. Over-masking is intended. Read the report before you share it.

Both reports also contain the full path of the scanned folder, and `report.json` contains the full path of the data file.

## Data source

`data/retirements.json` was built from:

- OpenAI deprecations page: https://developers.openai.com/api/docs/deprecations
- Fetched: 2026-12-16

The first fetch used a summarising web tool. The file was then re-checked the same day against the
page's own Markdown version (add `.md` to the URL): every ID, shutdown date and notice date matched.
The file has 173 model IDs. Entries from the page's feature
and endpoint tables (fine-tuning, Assistants API, `/v1/audio/translations`, and similar) are not model IDs, so they are not in the file.

Anthropic and Google deprecation pages are not included yet.

To update: edit `data/retirements.json`. Every entry needs `id`, `shutdown_date` (ISO format), `replacement`, `source_url`, and `fetched`. The loader rejects duplicate IDs.

### Data freshness

Provider deprecation pages change, and dates can move. The data file is a snapshot, not a live feed. Every report header shows the source URL and the fetched date, so you can see how old the data is. Before you quote a date to anyone or act on a finding, open the source page and check the ID and the shutdown date again. Then update `data/retirements.json`.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The suite covers matching and longest-match rules, short legacy IDs, the file types scanned, the Not scanned accounting, skip rules, `.env` handling, secret masking, date arithmetic (including already-retired IDs), `--fail-within` gate behaviour, data validation, CLI exit codes, report output, repository hygiene (license, ignore rules, no personal paths), a planted-ID repo built in a temporary folder, long single-line files, UTF-16 files, and the CI example above.

## What it does not do

- It does not change your code. It does not fix or port anything.
- It does not know what your code does with a model. A match means the ID appears in the text. Check each finding by hand.
- It does not call any provider API, so it cannot tell whether a model is still served.
- It does not read dynamic configuration (IDs built at run time from parts, or fetched from a database or secret manager). Those need a manual check.
- **Deployment names and aliases are not detected.** A deployment name is a name you choose, not a model ID. For example, `AZURE_OPENAI_DEPLOYMENT=prod-chat` is not reported, even if the model behind that deployment retires. A line such as `model="gpt-4o"` in the same code is still reported.
- It does not cover Anthropic or Google model IDs yet.
- It is not a security scanner.
