"""
generate_commentary.py

For every category/month that calculate_variance.py flagged (>10% variance),
this script:

  1. Pulls supporting evidence from a list of pluggable "context sources"
     (see context_sources below). Right now there's exactly one: mocked
     transaction-level line items (vendor, description, date, amount) that
     would, in a real system, come from the GL/AP ledger.
  2. Computes a *confidence tier* in Python, directly from the transaction
     data, before ever calling the model:
       - high:   one transaction accounts for >70% of the variance $
       - medium: the top 2-3 transactions together account for >70%
       - low:    otherwise (the variance is spread thin, or the mocked
                 ledger just doesn't explain it well)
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
computed directly from transaction data (via _mock_transactions), not from
the generic context_sources snippets below -- see the comment in main().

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
"""

import csv
import json
import os
from datetime import date, timedelta

from faker import Faker

VARIANCE_PATH = "variance_report.csv"
MODEL_NAME = "claude-sonnet-4-6"  # as specified for this project
CONFIDENCE_THRESHOLD = 0.70

Faker.seed(7)
fake = Faker()

# Category-specific flavor so mocked transactions read as plausible line
# items rather than generic placeholders.
CATEGORY_STYLE = {
    "Contractor spend": {
        "vendor": lambda: f"{fake.last_name()} {fake.random_element(['Consulting', 'Advisory', 'Partners', 'Solutions'])}",
        "descriptions": [
            "Contract engineering hours - SOW overage",
            "Additional sprint capacity - contractor invoice",
            "Contractor onboarding & ramp-up hours",
            "Extended statement of work",
        ],
    },
    "Marketing programs": {
        "vendor": lambda: fake.company(),
        "descriptions": [
            "Conference sponsorship package",
            "Paid media campaign overage",
            "Event booth & signage production",
            "Sponsored content placement",
        ],
    },
    "Travel & events": {
        "vendor": lambda: fake.random_element(
            ["Delta Air Lines", "United Airlines", "Marriott", "Hilton", "Airbnb for Work"]
        ),
        "descriptions": [
            "Airfare refund - cancelled offsite",
            "Hotel deposit returned",
            "Event registration refund",
            "Ground transportation credit",
        ],
    },
    "Salaries & benefits": {
        "vendor": lambda: fake.company() + " Payroll Services",
        "descriptions": ["Retroactive pay adjustment", "Benefits true-up", "Signing bonus"],
    },
    "Software & tools": {
        "vendor": lambda: fake.company(),
        "descriptions": ["Annual license true-up", "New seat licenses", "Overage usage charges"],
    },
}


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
# Mocked transaction ledger. This is the raw, structured data -- the thing
# confidence scoring reads from directly. transaction_source() (below)
# wraps it to fit the generic context-source shape for prompt building.
# ---------------------------------------------------------------------------

_transaction_cache = {}


def split_variance(total_abs, n):
    """Split total_abs into n positive parts via random stick-breaking.

    This deliberately doesn't force a pattern -- sometimes one cut point
    lands near the edges (one dominant chunk -> "high" confidence later),
    sometimes the cuts are close together (spread evenly -> "low"). The
    confidence tier is a genuine consequence of this split, not staged.
    """
    cuts = sorted(fake.pyfloat(min_value=0, max_value=1) for _ in range(n - 1))
    bounds = [0.0] + cuts + [1.0]
    fractions = [bounds[i + 1] - bounds[i] for i in range(n)]
    return [round(total_abs * f, 2) for f in fractions]


def month_bounds(month_str):
    year, month = map(int, month_str.split("-"))
    start = date(year, month, 1)
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return start, end - timedelta(days=1)


def _mock_transactions(category, month):
    """Raw transaction dicts for (category, month), cached per key.

    Caching matters here: transaction_source() and the confidence
    calculation in main() both need this data, and they must see the exact
    same transactions -- if each call re-rolled the random split, confidence
    could be scored against one set of numbers while the model gets shown
    a different set.
    """
    cache_key = (category, month)
    if cache_key in _transaction_cache:
        return _transaction_cache[cache_key]

    row = get_variance_row(category, month)
    variance_dollars = float(row["variance_dollars"]) if row else 0.0

    style = CATEGORY_STYLE.get(category, CATEGORY_STYLE["Software & tools"])
    n = fake.random_int(min=2, max=4)
    sign = 1 if variance_dollars >= 0 else -1
    amounts = split_variance(abs(variance_dollars), n)
    start, end = month_bounds(month)

    transactions = []
    for amount in amounts:
        transactions.append(
            {
                "vendor": style["vendor"](),
                "description": fake.random_element(style["descriptions"]),
                "date": fake.date_between(start_date=start, end_date=end).isoformat(),
                "amount": round(amount * sign, 2),
            }
        )
    transactions.sort(key=lambda t: t["date"])

    _transaction_cache[cache_key] = transactions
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
# this shape -- it never touches _mock_transactions, CATEGORY_STYLE, or
# anything else source-specific. To add evidence from another system later
# (e.g. Slack threads mentioning a category), write a slack_source(category,
# month) that returns [{"type": "slack_message", "content": "..."}] and
# append it below -- format_context() and build_user_prompt() need no changes.
# ---------------------------------------------------------------------------


def transaction_source(category, month):
    transactions = _mock_transactions(category, month)
    return [
        {
            "type": "transaction",
            "content": f"{t['date']} | {t['vendor']} | {t['description']} | {t['amount']:+,.2f}",
        }
        for t in transactions
    ]


context_sources = [transaction_source]


def gather_context(category, month):
    snippets = []
    for source in context_sources:
        snippets.extend(source(category, month))
    return snippets


def format_context(snippets):
    """Group snippets by type and render each group as a labeled block.

    Agnostic to what types show up: with only transaction_source registered
    today this produces one "Transaction line items:" block; if a
    slack_source were added, a second "Slack message line items:" block
    would appear automatically, with no changes needed here.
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

Respond with ONLY a single JSON object, no markdown code fences, no text before or after it, \
matching exactly this schema:

{
  "primary_cause": "one or two plain-English sentences on the most likely driver of this variance, grounded only in the evidence provided",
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
    print("Mocked transactions used as evidence:")
    for t in transactions:
        print(f"  {t['date']}  {t['vendor']:<28} {t['amount']:>12,.2f}  {t['description']}")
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

        # Confidence is scored directly against transaction data, not the
        # generic context_sources snippets -- it needs to stay tied to one
        # auditable dataset even as more sources get added to the list.
        transactions = _mock_transactions(category, month)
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
