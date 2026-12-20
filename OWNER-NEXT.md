# OWNER-NEXT: Model Retirement Scanner + Migration Sprint

Prepared 20 Dec 2026. Everything below is yours to do; nothing here has been done, sent, posted, merged or paid. Sales window closes 14 Jan 2027 (the day OpenAI shuts down gpt-4o, gpt-4o-mini, gpt-4.1 and gpt-4.1-mini). Outreach not before 6 Jan 2027.

## (a) Razorpay links to create (prices approved 17 Dec 2026)

| Link | Amount | Basis |
|---|---|---|
| Audit, India | ₹31,860 | ₹27,000 + 18% GST |
| Migration, India | ₹53,100 | ₹45,000 + 18% GST |
| Watch, India (monthly) | ₹21,240 a month | ₹18,000 + 18% GST; migration clients only; no minimum term |
| Audit, outside India | $300 | pay by invoice or link |
| Migration, outside India | $500 | pay by invoice or link |
| Watch, outside India (monthly) | $199 a month | migration clients only |

Notes: links are single-use per customer, so make one per sale. Full payment up front. The route for buyers outside India is still an open decision (Razorpay international or invoice). Watch has no written scope yet; do not offer it publicly until one exists.

## (b) Stale pay-by-card link on public main

- `README.md:273` on `main`: "You can [pay by card](https://pages.razorpay.com/model-retirement-help) ...". That page was never checked against $300 / $500.
- The branch `feat/migration-kit` already removes it (commit 4148ac7), so merging (c) fixes main. If you want it fixed before the merge, delete that sentence on main.
- Once new links exist, re-add one per tier to the README and put the INR prices there (currently the README shows only USD).

## (c) Merge feat/migration-kit to main: PR description (ready to paste)

**Title:** Migration kit, Azure IaC scanner and 1.4.0

Adds the hand-over kit around the scanner: `migkit.py` (end-to-end CLI), `regress.py` (live before/after comparison on your own prompts, keys only from the environment), `handover.py` (report), `paramcheck.py` (request parameters the new model rejects), `azure_scan.py` (Bicep, Terraform, ARM, YAML and inventory scanning) and an Azure CI template. Retirement data refreshed 20 Dec 2026: OpenAI, Anthropic and Google unchanged since 16 Dec; Azure table re-converted (174 rows: image-model dates, four realtime rows removed, two added). Removes the stale pay-by-card link from the README.

Verification (Azure VM, 20 Dec 2026): `python3 -m unittest discover -s tests` runs 877 tests, OK, 1 skipped. Includes a test that checks the case-study document against its patch. Case study: `docs/case-study-ai-essay-evaluator-2026-12.md` (one public repo, scan plus kit, 124 repo tests pass before and after, limits stated).

Not in this PR: any live API run, deployment, release tag or publication. The kit does not edit code itself.

Merge steps: open the PR from `feat/migration-kit` into `main`, merge, then (your call) tag. No tag or publish was made.

## (d) Launch posts to approve (company page only; none posted)

1. **LinkedIn company post, PitchToShip page.** Draft: `ai_proj/docs/gtm/arbitrage-lanes/a-agency-delivery/copy-drafts/linkedin-company-post.md`. Prices in it match the approved set ($300, $500, ₹27,000 and ₹45,000 + 18% GST). A post with these prices was already published on 18 Dec 2026; check whether this one is a repeat before posting. It needs the Fable review stamp, then your yes.
2. **Case-study post** (optional): cut from `docs/case-study-ai-essay-evaluator-2026-12.md`. Do not name or tag the repo owner and do not open an issue or PR on that repo (that is outreach). Not drafted yet; ask and it will be written.
3. **Cold outreach:** nothing before 6 Jan 2027. Cold-email domains and the 21-day warm-up rule are in your standing notes; each batch needs your yes.

## Open items

- INR prices are not yet in the public README (your yes needed).
- The 18 Dec live LinkedIn post reads "+ GST" on INR prices without the 18% figure (optional edit).
- $200 audit-to-migration upgrade: not part of the price set; still your decision.
