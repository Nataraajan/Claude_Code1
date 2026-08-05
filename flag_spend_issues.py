"""
flag_spend_issues.py

Surfaces four kinds of budget/actuals mismatch, grouped by department and
owner so it's clear at a glance who to follow up with:

  - missing_spend: a vendor-level budget line with real dollars behind it,
    but zero actuals matched to it anywhere in the card or GL data all
    year (e.g. Asana - budgeted every month, never actually charged).
  - untracked_spend: real transactions that vendor_matching.py couldn't
    match to ANY budget line (e.g. GoDaddy - real card spend, no budget
    entry anywhere). Grouped by a code-stripped key so recurring charges
    with a different reference suffix each time (GoDaddy *117 vs *163)
    still roll up into one line, not one per transaction.
  - envelope_zero_actuals: an envelope-type budget line (a lump allocation
    with no named vendor) that has zero actuals mapped to it at all.
  - envelope_exceeds_budget: an envelope with real actuals, but more
    dollars than were budgeted for it across the year.

Vendor-level and envelope-level lines get different checks on purpose - an
envelope has no named vendor to check spend against, so it can only be
evaluated at its rolled-up (department, category) total, never per-vendor.
That's also why envelope_exceeds_budget explicitly says so in its message:
whoever follows up on it can't drill into "which vendor" the way they can
for a flagged vendor-level line.

needs_review matches from vendor_matching.py (see the review queue) are
counted toward their best-guess vendor here, not excluded - excluding them
would risk a false missing_spend flag on a vendor that actually has spend,
just pending confirmation. That's a reasonable default for a summary report
like this one, but it does mean a flag here can shift after review-queue
items get resolved.
"""

import csv
from collections import Counter, defaultdict

import generate_data as gd
from calculate_variance import THRESHOLD_PCT
from vendor_matching import match_vendor, normalize_name

BUDGET_PATH = "vendor_budget.csv"
CARD_PATH = "credit_card_transactions.csv"
GL_PATH = "gl_ap_transactions.csv"

# Card transactions only carry a cardholder name, not a department - this
# reverses generate_data.DEPARTMENT_OWNERS so an untracked charge can still
# be attributed to a department via whoever's card it was on.
PERSON_TO_DEPARTMENT = {name: dept for dept, name in gd.DEPARTMENT_OWNERS.items()}


def load_rows(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _unmatched_group_key(vendor_raw):
    """Strip a trailing purely-numeric reference code so recurring charges
    from the same untracked vendor (GoDaddy *117, GoDaddy *163, ...) group
    into one report line instead of fragmenting per transaction."""
    tokens = normalize_name(vendor_raw).split(" ")
    while tokens and tokens[-1].isdigit():
        tokens.pop()
    return " ".join(tokens) or normalize_name(vendor_raw)


def build_budget_totals(budget_rows):
    vendor_budget = defaultdict(float)
    vendor_owner = {}
    vendor_department = {}
    envelope_budget = defaultdict(float)  # (department, category) -> annual total
    envelope_owner = {}

    for row in budget_rows:
        amount = float(row["budgeted_amount"])
        if row["budget_type"] == "vendor":
            vendor_budget[row["vendor"]] += amount
            vendor_owner[row["vendor"]] = row["owner"]
            vendor_department[row["vendor"]] = row["department"]
        else:
            key = (row["department"], row["category"])
            envelope_budget[key] += amount
            envelope_owner[key] = row["owner"]

    return vendor_budget, vendor_owner, vendor_department, envelope_budget, envelope_owner


def consolidate_actuals(card_rows, gl_rows):
    vendor_actual = defaultdict(float)
    envelope_actual = defaultdict(float)  # (department, category) -> annual total
    unmatched = defaultdict(lambda: {"total": 0.0, "count": 0, "people": Counter(), "example": None})

    for row in card_rows + gl_rows:
        amount = float(row["amount"])
        result = match_vendor(row["vendor_raw"])

        if result.method in ("exact", "fuzzy"):
            vendor_actual[result.vendor] += amount
        elif result.method == "envelope":
            department = row.get("department")
            envelope_actual[(department, result.category)] += amount
        else:  # unmatched
            key = _unmatched_group_key(row["vendor_raw"])
            bucket = unmatched[key]
            bucket["total"] += amount
            bucket["count"] += 1
            bucket["example"] = bucket["example"] or row["vendor_raw"]
            person = row.get("cardholder") or row.get("submitted_by")
            if person:
                bucket["people"][person] += 1

    return vendor_actual, envelope_actual, unmatched


def build_flags(vendor_budget, vendor_owner, vendor_department, envelope_budget, envelope_owner,
                 vendor_actual, envelope_actual, unmatched):
    flags = []

    for vendor, budget_total in vendor_budget.items():
        actual_total = vendor_actual.get(vendor, 0.0)
        if budget_total > 0 and actual_total == 0.0:
            flags.append({
                "department": vendor_department[vendor],
                "owner": vendor_owner[vendor],
                "kind": "missing_spend",
                "subject": vendor,
                "message": f"{vendor} budgeted (${budget_total:,.0f}/yr) but unused - zero actuals matched all year.",
            })

    for key, bucket in unmatched.items():
        owner = bucket["people"].most_common(1)[0][0] if bucket["people"] else "Unknown"
        department = PERSON_TO_DEPARTMENT.get(owner, "Unknown")
        flags.append({
            "department": department,
            "owner": owner,
            "kind": "untracked_spend",
            "subject": key,
            "message": (
                f"{bucket['example']!r}-style spend (${bucket['total']:,.2f} across "
                f"{bucket['count']} txn{'s' if bucket['count'] != 1 else ''}) has no budget line anywhere."
            ),
        })

    for key, budget_total in envelope_budget.items():
        department, category = key
        actual_total = envelope_actual.get(key, 0.0)
        owner = envelope_owner[key]
        if actual_total == 0.0:
            flags.append({
                "department": department,
                "owner": owner,
                "kind": "envelope_zero_actuals",
                "subject": category,
                "message": f"{category} envelope budgeted (${budget_total:,.0f}/yr) but zero actuals mapped to it.",
            })
        elif actual_total > budget_total:
            over_pct = (actual_total - budget_total) / budget_total * 100
            # A cent-for-cent "exceeds" test fires on routine month-to-month
            # noise (every envelope's actual is generated as budget +/- 5%
            # per month, so the annual sum lands close to budget either way
            # about half the time) - not a real signal. Reuse the same
            # materiality bar the rest of the app already flags on, so this
            # only surfaces envelopes actually worth someone's attention.
            if over_pct <= THRESHOLD_PCT * 100:
                continue
            flags.append({
                "department": department,
                "owner": owner,
                "kind": "envelope_exceeds_budget",
                "subject": category,
                "message": (
                    f"{category} envelope actuals (${actual_total:,.0f}) exceed budget "
                    f"(${budget_total:,.0f}) by {over_pct:.1f}% - no vendor-level breakdown "
                    "exists for this spend."
                ),
            })

    return flags


def group_and_print(flags):
    grouped = defaultdict(list)
    for flag in flags:
        grouped[(flag["owner"], flag["department"])].append(flag)

    print(f"{len(flags)} flag(s) across {len(grouped)} owner(s)\n")
    for (owner, department) in sorted(grouped, key=lambda k: (k[1], k[0])):
        print(f"{owner}, {department}:")
        for flag in grouped[(owner, department)]:
            print(f"  [{flag['kind']}] {flag['message']}")
        print()


def main():
    budget_rows = load_rows(BUDGET_PATH)
    card_rows = load_rows(CARD_PATH)
    gl_rows = load_rows(GL_PATH)

    vendor_budget, vendor_owner, vendor_department, envelope_budget, envelope_owner = build_budget_totals(
        budget_rows
    )
    vendor_actual, envelope_actual, unmatched = consolidate_actuals(card_rows, gl_rows)

    flags = build_flags(
        vendor_budget, vendor_owner, vendor_department, envelope_budget, envelope_owner,
        vendor_actual, envelope_actual, unmatched,
    )
    group_and_print(flags)


if __name__ == "__main__":
    main()
