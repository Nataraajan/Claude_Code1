"""
generate_commentary.py

For every category/month that calculate_variance.py flagged (>10% variance),
this script:

  1. Pulls supporting evidence from a list of pluggable "context sources"
     (see context_sources below): real per-vendor and per-envelope budget-
     vs-actual for the category/month, matched from the card/GL files via
     vendor_matching.match_vendor.
  2. Computes a *confidence tier* in Python, directly from the same real
     data, before ever calling the model:
       - high:   one vendor's deviation from ITS OWN budget accounts for
                 >70% of the category's variance $
       - medium: the top 2-3 vendors' deviations together account for >70%
       - low:    otherwise (the variance is spread across several vendors,
                 or it's mostly envelope/unmatched spend that can't be
                 pinned to a vendor at all)
  3. Sends Claude the category, budget/actual/variance, the prior month's
     variance (trend context), the concatenated context snippets, and the
     *already-computed* confidence tier, and asks for a structured JSON
     explanation.
  4. Parses and prints that JSON per flagged item.

Why is confidence computed in Python instead of asked of the model?
---------------------------------------------------------------------
"Confidence" here means something specific and checkable: how much of the
dollar variance is explained by a small number of transactions. That's
arithmetic, not judgment -- it can be computed exactly from the ledger data
we already have, with no ambiguity.

If we let the model assign its own confidence, we'd be asking it to grade
its own homework: it would be free to say "high confidence" about a story
it made up, with no arithmetic backing it, and there'd be no way to audit
that number or reproduce it. LLMs are also well known to skew overconfident
in exactly this kind of self-assessment.

By computing the tier deterministically and handing it to the model as a
given fact ("this is the confidence tier, do not change it"), we get a
number that is reproducible, auditable against the source transactions, and
immune to the model inflating its own certainty. The model is then only
asked to do what it's actually good at: turning structured evidence into a
clear, well-organized narrative -- not deciding how much to trust itself.

Because confidence has to be tied to a specific, auditable dataset, it is
computed directly from real data (via real_transactions), not from the
generic context_sources snippets below -- see the comment in main().
real_transactions() returns each vendor's DEVIATION from its own budget
(actual - budgeted) for this category/month, not raw spend totals. That
distinction matters and was not the first thing tried: feeding raw spend
amounts made a vendor that simply spends a lot look like "the driver" even
while sitting close to its own budget, and it silently dropped vendors that
went to zero actual spend entirely, since a vendor with no transactions
produces no transaction row to point to under a raw-spend approach.
Deviation from budget fixes both, and matches the same quantity
vendor_budget_source already shows the model. Envelope-matched dollars (a
GL catch-all line covering several untracked vendors, like "Payroll Run -
Gusto") and unmatched dollars (real spend with no budget line at all, like
GoDaddy) are still deliberately excluded from the concentration math:
neither one points at a specific vendor, so neither should be able to earn
"high confidence" the way a single large, named-vendor deviation can. If a
category's variance is mostly envelope or unmatched spend, that correctly
surfaces as low confidence -- there genuinely isn't a specific vendor to
point to yet.

Context sources: decoupling the prompt from where evidence comes from
-------------------------------------------------------------------------
context_sources is a list of functions, each shaped `(category, month) ->
list[{"type": str, "content": str}]`. The prompt builder (build_user_prompt
/ format_context) only ever iterates that list and groups snippets by
"type" -- it has no idea how many sources exist, what they're called, or
where their data comes from. That means adding a second source later (e.g.
a slack_source that pulls #finance-alerts messages mentioning a category)
is a matter of writing one more (category, month) -> snippets function and
appending it to context_sources. Nothing in the prompt-building path needs
to change.

vendor_budget_source is the one registered today: it reads the REAL per-
vendor and per-envelope budget-vs-actual for the flagged category/month
from vendor_budget.csv and the real card/GL files (matched via
vendor_matching.match_vendor), with department and owner attached to every
line. This is what lets the model distinguish "Coleman Consulting ran high
in dollar terms but was within 1% of its own budget" from "Meza Solutions
is 40% over its own budget, that's the driver" -- and lets it name who's
accountable for a flagged item, not just which category it fell in.
Envelope lines are marked explicitly as having no vendor-level breakdown,
per the vendor/envelope budget_type distinction in vendor_budget.csv.

An earlier version of this file had a second, mocked context source
(transaction_source, backed by Faker-generated fake vendors) alongside
vendor_budget_source, plus a separate mocked ledger (_mock_transactions)
that confidence was computed from. Both are gone: now that vendor_matching
exists, there's no reason to score confidence against random fake numbers
when the real, auditable transactions are one function call away, and
showing the model a fictional "Hilton refund" next to the real vendor
breakdown was actively confusing, not complementary.
"""

import csv
import json
import os

from flag_spend_issues import BUDGET_PATH, CARD_PATH, GL_PATH, consolidate_actuals, load_rows
from vendor_matching import match_vendor

VARIANCE_PATH = "variance_report.csv"
MODEL_NAME = "claude-sonnet-4-6"  # as specified for this project
CONFIDENCE_THRESHOLD = 0.70


# ---------------------------------------------------------------------------
# Variance ledger access (variance_report.csv), shared by confidence calc,
# trend lookups, and any context source that needs to know the variance $.
# ---------------------------------------------------------------------------

_variance_rows_cache = None


def load_variance_rows(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def get_all_variance_rows():
    global _variance_rows_cache
    if _variance_rows_cache is None:
        _variance_rows_cache = load_variance_rows(VARIANCE_PATH)
    return _variance_rows_cache


def get_variance_row(category, month):
    for r in get_all_variance_rows():
        if r["category"] == category and r["month"] == month:
            return r
    return None


def prior_month_str(month_str):
    year, month = map(int, month_str.split("-"))
    if month == 1:
        return f"{year - 1}-12"
    return f"{year}-{month - 1:02d}"


def prior_month_context(category, month_str):
    prior_month = prior_month_str(month_str)
    prior_row = get_variance_row(category, prior_month)
    prior_variance_pct = float(prior_row["variance_pct"]) if prior_row else None
    return prior_month, prior_variance_pct


# ---------------------------------------------------------------------------
# Shared access to vendor_budget.csv and the real card/GL files. Cached the
# same way as the variance rows - these files don't change mid-run. Both
# real_transactions() (confidence) and vendor_budget_source() (evidence)
# read from these.
# ---------------------------------------------------------------------------

_vendor_budget_rows_cache = None
_card_rows_cache = None
_gl_rows_cache = None


def get_vendor_budget_rows():
    global _vendor_budget_rows_cache
    if _vendor_budget_rows_cache is None:
        _vendor_budget_rows_cache = load_rows(BUDGET_PATH)
    return _vendor_budget_rows_cache


def get_card_rows():
    global _card_rows_cache
    if _card_rows_cache is None:
        _card_rows_cache = load_rows(CARD_PATH)
    return _card_rows_cache


def get_gl_rows():
    global _gl_rows_cache
    if _gl_rows_cache is None:
        _gl_rows_cache = load_rows(GL_PATH)
    return _gl_rows_cache


# ---------------------------------------------------------------------------
# Real transactions for confidence scoring. This is the thing confidence
# reads from directly - see "Why is confidence computed in Python instead
# of asked of the model?" above for why envelope and unmatched dollars are
# excluded here.
# ---------------------------------------------------------------------------


def real_transactions(category, month):
    """Per-vendor deviation data for (category, month), used for confidence
    scoring: for every vendor whose own budget line is in this category,
    how far its real actual (matched via vendor_matching, through
    consolidate_actuals) landed from ITS OWN budgeted amount.

    This is deviation from budget, not raw spend total - and that
    distinction matters. Feeding raw spend totals was tried first and
    turned out wrong: a vendor that spends a lot while staying close to
    its own budget (e.g. Delta Air Lines at +4.2% vs. its own budget) can
    have a total dollar amount that trivially swamps a small category
    variance, making it look like "the driver" when it explains nothing.
    Meanwhile a vendor that dropped to zero actual spend (e.g. Airbnb for
    Work at -100%) produces no transaction row to match at all under a
    raw-spend approach, silently hiding what's often the REAL driver.
    Deviation from each vendor's own budget fixes both: it's the same
    quantity vendor_budget_source already shows the model, so a vendor
    close to its own budget contributes little regardless of how much it
    spent, and a vendor at zero actual still shows up as a full-budget
    miss instead of disappearing.

    Envelope-matched and unmatched dollars are still excluded entirely -
    neither identifies a specific vendor, so neither should be able to
    drive a "high confidence" result the way a concentrated, named-vendor
    deviation can.
    """
    vendor_rows = [
        row for row in get_vendor_budget_rows()
        if row["budget_type"] == "vendor" and row["category"] == category and row["month"] == month
    ]
    if not vendor_rows:
        return []

    month_card_rows = [row for row in get_card_rows() if row["date"].startswith(month)]
    month_gl_rows = [row for row in get_gl_rows() if row["date"].startswith(month)]
    vendor_actual, _envelope_actual, _unmatched = consolidate_actuals(month_card_rows, month_gl_rows)

    transactions = []
    for row in vendor_rows:
        vendor = row["vendor"]
        budgeted = float(row["budgeted_amount"])
        actual = vendor_actual.get(vendor, 0.0)
        deviation = actual - budgeted
        if deviation == 0:
            continue
        transactions.append({"vendor": vendor, "month": month, "amount": deviation})

    transactions.sort(key=lambda t: abs(t["amount"]), reverse=True)
    return transactions


def compute_confidence(transactions, variance_dollars):
    target = abs(variance_dollars)
    amounts = sorted((abs(t["amount"]) for t in transactions), reverse=True)

    if not amounts or target == 0:
        return "low", amounts

    if amounts[0] > CONFIDENCE_THRESHOLD * target:
        return "high", amounts[:1]

    top_two_or_three = amounts[:3]
    if len(top_two_or_three) >= 2 and sum(top_two_or_three) > CONFIDENCE_THRESHOLD * target:
        return "medium", top_two_or_three

    return "low", amounts


# ---------------------------------------------------------------------------
# Context sources. Each source is a function (category, month) -> list of
# {"type": str, "content": str} snippets. The prompt builder only knows
# this shape -- it never touches vendor_budget.csv, match_vendor, or
# anything else source-specific. To add evidence from another system later
# (e.g. Slack threads mentioning a category), write a slack_source(category,
# month) that returns [{"type": "slack_message", "content": "..."}] and
# append it below -- format_context() and build_user_prompt() need no changes.
# ---------------------------------------------------------------------------


def vendor_budget_source(category, month):
    """Real per-vendor and per-envelope budget-vs-actual for this exact
    category/month, each line tagged with department and owner. Matches
    the month's real transactions to their vendor via vendor_matching's
    match_vendor (through consolidate_actuals), filtered down to this
    month only - not the annual totals flag_spend_issues.py reports."""
    budget_lines = [
        row for row in get_vendor_budget_rows() if row["category"] == category and row["month"] == month
    ]
    if not budget_lines:
        return []

    month_card_rows = [row for row in get_card_rows() if row["date"].startswith(month)]
    month_gl_rows = [row for row in get_gl_rows() if row["date"].startswith(month)]
    vendor_actual, envelope_actual, _unmatched = consolidate_actuals(month_card_rows, month_gl_rows)

    snippets = []
    for row in budget_lines:
        budgeted = float(row["budgeted_amount"])

        if row["budget_type"] == "vendor":
            vendor = row["vendor"]
            actual = vendor_actual.get(vendor, 0.0)
            variance_pct = (actual - budgeted) / budgeted * 100 if budgeted else 0.0
            content = (
                f"{vendor} ({row['department']}, owner: {row['owner']}): "
                f"budgeted {budgeted:,.2f}, actual {actual:,.2f} ({variance_pct:+.1f}% vs. its own budget)"
            )
        else:
            key = (row["department"], category)
            actual = envelope_actual.get(key, 0.0)
            variance_pct = (actual - budgeted) / budgeted * 100 if budgeted else 0.0
            content = (
                f"[ENVELOPE - no vendor-level breakdown exists] {row['department']} "
                f"(owner: {row['owner']}): budgeted {budgeted:,.2f}, actual {actual:,.2f} "
                f"({variance_pct:+.1f}% vs. envelope budget) - a lump allocation covering "
                "multiple untracked vendors, not any single vendor's spend"
            )

        snippets.append({"type": "vendor_budget", "content": content})

    return snippets


context_sources = [vendor_budget_source]


def gather_context(category, month):
    snippets = []
    for source in context_sources:
        snippets.extend(source(category, month))
    return snippets


def format_context(snippets):
    """Group snippets by type and render each group as a labeled block.

    Agnostic to what types show up: with only vendor_budget_source
    registered today this produces one "Vendor budget line items:" block;
    if a slack_source were added, a second "Slack message line items:"
    block would appear automatically, with no changes needed here.
    """
    if not snippets:
        return "  (no supporting context available)"

    grouped = {}
    for s in snippets:
        grouped.setdefault(s["type"], []).append(s["content"])

    blocks = []
    for type_name, contents in grouped.items():
        title = f"{type_name.replace('_', ' ').capitalize()} line items:"
        body = "\n".join(f"  - {c}" for c in contents)
        blocks.append(f"{title}\n{body}")
    return "\n\n".join(blocks)


SYSTEM_PROMPT = """You are a senior FP&A analyst assistant. You are given one flagged \
budget variance (category-month), supporting evidence snippets, prior-month variance for \
trend context, and a confidence tier that has ALREADY been calculated in code from the \
underlying transaction data. Do not recalculate, second-guess, or override the confidence \
tier -- treat it as a given fact and echo it back exactly.

Among the evidence, "Vendor budget line items" give the REAL budget vs. actual for every \
vendor (and envelope) in this category for this exact month, each tagged with its \
department and owner. Use this to find the actual driver of the category-level variance, \
not just describe the category total:
- A vendor can run high or low in dollar terms while sitting close to ITS OWN budget \
(e.g. a planned project surge that was budgeted for) -- that vendor is NOT the driver of \
the category variance, even if its dollar amount looks large. Say so explicitly when this \
is the case, rather than pointing at the largest dollar figure by default.
- A vendor whose actual is meaningfully off its OWN budgeted amount (large +/- % vs. its \
own budget line, not vs. the category) IS a likely driver -- name that vendor, its \
department, and its owner, so whoever reads this knows who to follow up with.
- An [ENVELOPE] line has no vendor to point to -- it's a lump allocation covering several \
untracked vendors. If an envelope line looks like the actual driver, say so plainly and \
attribute it to its department/owner, but do not invent or imply a specific vendor for it.

Respond with ONLY a single JSON object, no markdown code fences, no text before or after it, \
matching exactly this schema:

{
  "primary_cause": "one or two plain-English sentences on the most likely driver of this variance, grounded only in the evidence provided - name the specific vendor (or envelope) and its department/owner when the vendor budget line items make that identifiable",
  "confidence": "must be exactly the confidence tier given to you: high, medium, or low",
  "supporting_evidence": ["short bullet citing a specific transaction/vendor/amount that supports primary_cause", "..."],
  "alternate_cause": "a plausible alternate explanation, ONLY when confidence is medium or low; set this to null when confidence is high",
  "trend_context": "one sentence relating this month's variance to the prior month's variance for the same category; if no prior-month data is given, say so plainly"
}

Rules:
- "confidence" must be copied verbatim from the input. Never choose your own.
- Ground "primary_cause" and "supporting_evidence" only in the evidence given. Do not invent vendors, amounts, or transactions not in it.
- Output must be valid JSON and nothing else."""


def build_user_prompt(row, context_text, confidence, prior_month, prior_variance_pct):
    prior_text = (
        f"{prior_variance_pct:+.1f}%" if prior_variance_pct is not None else "no data available"
    )
    return f"""Category: {row['category']}
Month: {row['month']}
Budget: {float(row['budget']):,.2f}
Actual: {float(row['actual']):,.2f}
Variance: {float(row['variance_dollars']):+,.2f} ({float(row['variance_pct']):+.1f}%)
Prior month ({prior_month}) variance for this category: {prior_text}

Confidence tier (pre-computed in code, do not change): {confidence}

{context_text}

Return the JSON object described in the system prompt."""


def get_client():
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    try:
        import anthropic
    except ImportError:
        print("anthropic package not installed. Run: pip install anthropic")
        return None
    return anthropic.Anthropic()


def call_claude(client, user_prompt):
    response = client.messages.create(
        model=MODEL_NAME,
        max_tokens=1024,
        temperature=0.3,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_prompt}],
    )
    return response.content[0].text


def parse_json_response(text):
    text = text.strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError(f"No JSON object found in model response: {text!r}")
    return json.loads(text[start : end + 1])


def print_commentary(row, transactions, confidence, parsed):
    print("=" * 72)
    print(f"{row['category']} - {row['month']}")
    print(
        f"Variance: {float(row['variance_dollars']):+,.2f} "
        f"({float(row['variance_pct']):+.1f}%) | Confidence (pre-computed): {confidence.upper()}"
    )
    print("-" * 72)
    print(f"Primary cause: {parsed.get('primary_cause')}")
    print(f"Confidence (from model, should match): {parsed.get('confidence')}")
    print("Supporting evidence:")
    for item in parsed.get("supporting_evidence", []):
        print(f"  - {item}")
    alt = parsed.get("alternate_cause")
    print(f"Alternate cause: {alt if alt else 'None (high confidence)'}")
    print(f"Trend context: {parsed.get('trend_context')}")
    print("-" * 72)
    print("Vendor deviations from own budget, used for confidence:")
    for t in transactions:
        print(f"  {t['vendor']:<28} {t['amount']:>+12,.2f}")
    if row.get("notes"):
        print(f"\nGround-truth note (reference only, NOT sent to the model): {row['notes']}")
    print("=" * 72 + "\n")


def main():
    all_rows = get_all_variance_rows()
    flagged_rows = [r for r in all_rows if r["flagged"] == "True"]

    if not flagged_rows:
        print(f"No flagged rows in {VARIANCE_PATH}. Run calculate_variance.py first.")
        return

    client = get_client()
    if client is None:
        print(
            "ANTHROPIC_API_KEY not set (or anthropic package missing) -- running in DRY RUN mode.\n"
            "Context gathering and confidence scoring still run; the prompt that WOULD be sent "
            "to Claude is printed instead of an actual API call.\n"
        )

    for row in flagged_rows:
        category, month = row["category"], row["month"]
        variance_dollars = float(row["variance_dollars"])

        # Confidence is scored directly against real, vendor-matched
        # transaction data, not the generic context_sources snippets -- it
        # needs to stay tied to one auditable dataset even as more sources
        # get added to the list.
        transactions = real_transactions(category, month)
        confidence, _ = compute_confidence(transactions, variance_dollars)

        prior_month, prior_variance_pct = prior_month_context(category, month)
        context_text = format_context(gather_context(category, month))
        user_prompt = build_user_prompt(row, context_text, confidence, prior_month, prior_variance_pct)

        if client is None:
            print(f"[DRY RUN] {category} - {month} (confidence: {confidence})")
            print(user_prompt)
            print()
            continue

        raw_text = call_claude(client, user_prompt)
        try:
            parsed = parse_json_response(raw_text)
        except (ValueError, json.JSONDecodeError) as e:
            print(f"Failed to parse model response for {category} {month}: {e}")
            print(f"Raw response: {raw_text}")
            continue

        print_commentary(row, transactions, confidence, parsed)


if __name__ == "__main__":
    main()
