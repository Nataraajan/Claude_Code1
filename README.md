# Budget vs Actual Variance Analyzer

**[Live demo →](https://claudecode1-kjxzyozjrl2nhl8wicbwtd.streamlit.app/)**

An FP&A tool that flags budget-vs-actual variances beyond a threshold and drafts an AI explanation for each one — grounded in the real vendor-level transactions behind the number, not just the category total.

## What it does

- Generates a realistic, *messy* synthetic dataset: a budget that mixes named-vendor lines with lump "envelope" allocations, plus two independent, inconsistently-named actuals feeds (a corporate card statement and a GL/AP ledger) — the same shape real FP&A data actually comes in.
- Fuzzy-matches messy vendor strings (`"GOOGLE *ADS"`, `"Google LLC"`, `"GoDaddy *117"`) back to a canonical vendor list, without merging genuinely different vendors that happen to share a name fragment (e.g. Google Ads vs. Google Workspace).
- Flags budget/actuals mismatches — a vendor that's budgeted but never spent against, real spend with no budget line at all, an envelope that's over budget — grouped by department and owner, so it's clear who to follow up with.
- Drafts an AI explanation (via Claude) for every category/month that crosses the variance threshold, citing the specific vendor(s) actually driving it. Confidence in that explanation is computed in Python from real per-vendor deviations, *not* asked of the model — the model explains, it doesn't grade its own certainty.
- A Streamlit dashboard to review it all: click a flagged row to see the drafted explanation, edit and approve it, optionally post the approval to Slack, and export the whole thing to a formatted Excel workbook.

## Pipeline

Each stage is a standalone script — run individually from the command line, or all of it together via the dashboard.

| Step | File | What it does |
|---|---|---|
| 1. Generate data | `generate_data.py` | Produces the budget (`vendor_budget.csv`) and two actuals feeds (`credit_card_transactions.csv`, `gl_ap_transactions.csv`), plus a legacy category-level rollup (`budget_actuals.csv`) |
| 2. Match vendors | `vendor_matching.py` | Reconciles messy vendor strings against the budget: exact alias match → fuzzy fallback → a review band for anything genuinely ambiguous |
| 3. Flag issues | `flag_spend_issues.py` | Missing spend, untracked spend, and envelope over/under-budget flags, grouped by owner |
| 4. Calculate variance | `calculate_variance.py` | Category/month budget-vs-actual variance off the rollup, flagged past a configurable threshold (default ±10%) |
| 5. Draft commentary | `generate_commentary.py` | Claude-drafted explanation per flagged item, with real vendor-level evidence and a Python-computed confidence tier |
| 6. Dashboard | `app.py` | Streamlit UI tying it all together |

`consolidate_actuals.py` is a standalone report showing how every transaction in the two actuals feeds resolved (matched vendor, envelope, or unmatched) — useful for auditing the matcher directly.

## Running it locally

```bash
python -m venv venv
source venv/bin/activate       # Windows: venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env           # Windows: copy .env.example .env — then fill in your own values
streamlit run app.py
```

The repo ships with the generated CSVs already committed, so `streamlit run app.py` works immediately after a clone. Run `python generate_data.py` yourself only if you want to regenerate a fresh synthetic dataset (it's deterministic — same seed, same output — so re-running it without changes just reproduces what's already there).

`.env` holds two optional-but-recommended secrets (see `.env.example`):

- `ANTHROPIC_API_KEY` — without it, the dashboard runs in dry-run mode: real confidence tiers and vendor evidence, no AI-drafted narrative.
- `SLACK_WEBHOOK_URL` — without it, approving a commentary item just skips the Slack post silently.

## Testing

```bash
python test_vendor_matching.py     # matcher correctness + near-miss collision guards
python test_flag_spend_issues.py   # flagging logic, including materiality-threshold cases
```

## Tech

Python, Streamlit, pandas, Claude (Anthropic API), openpyxl, Faker (for synthetic data generation).
