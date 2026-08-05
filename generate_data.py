"""
generate_data.py

Generates a realistic, MESSY multi-source FP&A dataset for a fictional SaaS
company. Real budget-vs-actual analysis rarely starts from one clean table -
it starts from a budget (which itself mixes vendor-specific line items with
lump "envelope" allocations) and two independent, inconsistently-named
actuals feeds (the corporate card and the AP/GL system). This script
produces all of that:

  1. vendor_budget.csv - the budget. One row per (department, owner,
     category, vendor-or-envelope, month). Vendor-level rows track a single
     named vendor; envelope rows are a lump allocation for a
     department/category with NO vendor named, covering whatever smaller
     vendors weren't worth itemizing. budget_type distinguishes the two, and
     downstream variance/confidence logic has to treat them differently -
     vendor rows can be checked against that vendor's actual transactions,
     envelope rows can only be checked at the rolled-up department/category
     total, since there's no vendor-level detail to compare against.
  2. credit_card_transactions.csv - vendor charges as they'd appear on a
     corporate card statement: inconsistent vendor naming (the same vendor
     shows up under two or three different-looking names across
     transactions), no department/category coding.
  3. gl_ap_transactions.csv - vendor charges as they'd appear in the
     accounting system for invoiced/AP spend, entirely separate from the
     card feed. Coded to a department (AP entry typically is), but still
     with inconsistent vendor naming across entries.
  4. budget_actuals.csv - the OLD aggregate category/month rollup, computed
     from the sources above and kept for backward compatibility with
     calculate_variance.py, generate_commentary.py, and app.py, which don't
     yet consume the richer files above.

Deliberately embedded scenarios (for downstream confidence/variance
testing - see the vendor entries below for exactly how each is built):
  - Coleman Consulting: a large June invoice that IS budgeted for (a planned
    project surge - see month_overrides). The actual lands close to that
    June budget, so a correct downstream reading is "expected", not
    "anomalous", despite being a big dollar swing versus other months.
  - Asana: budgeted every month (zero_actuals=True), but has zero actual
    transactions in either source, all year - a tool that was budgeted but
    never actually used or renewed.
  - GoDaddy: real spend in the credit card file, with exactly the kind of
    inconsistent statement naming that makes vendor matching hard (e.g.
    "GoDaddy *111" vs "GoDaddy *112" - a different suffix per transaction),
    but no budget line anywhere - unplanned/shadow spend.

Faker drives all the randomized noise, aliasing, and dates, seeded once so
the whole dataset is reproducible run to run.
"""

import calendar
import csv
from collections import defaultdict
from datetime import date

from faker import Faker

Faker.seed(42)
fake = Faker()

COMPANY_NAME = fake.company()
YEAR = date.today().year

DEPARTMENTS = ["Engineering", "Marketing", "Sales", "G&A"]

# One budget owner per department, generated once so every budget/vendor row
# for that department (and every transaction attributed to it) uses the same
# name.
DEPARTMENT_OWNERS = {dept: fake.name() for dept in DEPARTMENTS}

# One corporate card per department, reused across all of that department's
# card transactions - realistic (a handful of company cards, not one per
# vendor) and gives a would-be "spend by card" analysis something to key on.
DEPARTMENT_CARD_LAST4 = {dept: str(fake.random_int(min=1000, max=9999)) for dept in DEPARTMENTS}

CATEGORIES = [
    "Salaries & benefits",
    "Software & tools",
    "Contractor spend",
    "Marketing programs",
    "Travel & events",
]

# Mild month-over-month growth rate applied to every budget line (vendor or
# envelope) in that category, so the year isn't perfectly flat.
MONTHLY_GROWTH = {
    "Salaries & benefits": 0.006,
    "Software & tools": 0.010,
    "Contractor spend": 0.003,
    "Marketing programs": 0.004,
    "Travel & events": 0.002,
}

# Vendor-level budget lines. "pays_by" controls which actuals file the
# vendor's regular spend shows up in ("card" or "invoice") - a vendor never
# splits its RECURRING spend across both, since that would double-count
# against its own monthly budget when the two files get rolled up. A vendor
# can still pick up a one-off entry in the other file via extra_gl_month
# (see HubSpot) without that ambiguity, since that's spend on top of, not
# instead of, its normal monthly amount.
VENDORS = [
    dict(
        name="AWS",
        department="Engineering",
        category="Software & tools",
        base_monthly=9000,
        pays_by="card",
        frequency="monthly",
        card_aliases=["AMAZON WEB SERVICES", "AWS *AMAZON.COM/BILL", "AMAZON WEB SVCS"],
    ),
    dict(
        name="GitHub",
        department="Engineering",
        category="Software & tools",
        base_monthly=600,
        pays_by="card",
        frequency="monthly",
        card_aliases=["GITHUB, INC.", "GITHUB INC", "GITHUB *SUBSCRIPTION"],
    ),
    dict(
        name="Datadog",
        department="Engineering",
        category="Software & tools",
        base_monthly=1800,
        pays_by="invoice",
        frequency="monthly",
        gl_aliases=["Datadog Inc", "DATADOG INC", "Datadog HQ Inc."],
    ),
    dict(
        name="Figma",
        department="Engineering",
        category="Software & tools",
        base_monthly=450,
        pays_by="card",
        frequency="monthly",
        card_aliases=["FIGMA INC", "FIGMA*SUBSCRIPTION", "FIGMA, INC."],
    ),
    dict(
        name="Asana",
        department="Engineering",
        category="Software & tools",
        base_monthly=300,
        pays_by="card",
        frequency="monthly",
        card_aliases=["ASANA INC", "ASANA*SUBSCRIPTION"],
        # Budgeted every month, but deliberately never actually charged -
        # see generate_card_transactions / generate_gl_transactions.
        zero_actuals=True,
    ),
    dict(
        name="Google Workspace",
        department="G&A",
        category="Software & tools",
        base_monthly=1100,
        pays_by="card",
        frequency="monthly",
        card_aliases=["Google LLC", "GOOGLE *GSUITE", "GOOGLE WORKSPACE"],
    ),
    dict(
        name="Zoom",
        department="G&A",
        category="Software & tools",
        base_monthly=380,
        pays_by="card",
        frequency="monthly",
        card_aliases=["ZOOM.US", "ZOOM VIDEO COMM", "ZOOM.US 888-799-9666"],
    ),
    dict(
        name="Salesforce",
        department="Sales",
        category="Software & tools",
        base_monthly=3200,
        pays_by="invoice",
        frequency="monthly",
        gl_aliases=["Salesforce.com Inc", "SALESFORCE INC", "salesforce.com, inc."],
    ),
    dict(
        name="HubSpot",
        department="Marketing",
        category="Software & tools",
        base_monthly=2100,
        pays_by="card",
        frequency="monthly",
        card_aliases=["HUBSPOT   888-482-7768", "HUBSPOT INC", "HUBSPOT*SUBSCRIPTION"],
        gl_aliases=["HubSpot Inc", "HUBSPOT, INC."],
        # A one-off onboarding invoice on top of (not instead of) the normal
        # monthly card subscription - deliberately shows up in GL even
        # though this vendor's regular spend is card-only.
        extra_gl_month=5,
        extra_gl_amount=2400.0,
    ),
    dict(
        name="Coleman Consulting",
        department="Engineering",
        category="Contractor spend",
        base_monthly=18000,
        pays_by="invoice",
        frequency="monthly",
        gl_aliases=["Coleman Consulting LLC", "COLEMAN CONSULTING", "Coleman Cnslt Grp"],
        # Planned June project surge: the budget itself jumps, and the
        # actual is generated with a tight spread around THAT number (see
        # noisy_total's spread argument below) - a big dollar swing that
        # should read as expected, not a red flag.
        month_overrides={6: 32000},
    ),
    dict(
        name="Meza Solutions",
        department="Engineering",
        category="Contractor spend",
        base_monthly=9500,
        pays_by="invoice",
        frequency="monthly",
        gl_aliases=["Meza Solutions LLC", "MEZA SOLUTIONS INC"],
    ),
    dict(
        name="Davis Consulting",
        department="Marketing",
        category="Contractor spend",
        base_monthly=7000,
        pays_by="invoice",
        frequency="monthly",
        gl_aliases=["Davis Consulting Group", "DAVIS CONSULTING"],
    ),
    dict(
        name="Google Ads",
        department="Marketing",
        category="Marketing programs",
        base_monthly=22000,
        pays_by="card",
        frequency="frequent",
        card_aliases=["GOOGLE *ADS", "GOOGLE ADS", "GOOGLE*ADWORDS"],
    ),
    dict(
        name="LinkedIn Ads",
        department="Marketing",
        category="Marketing programs",
        base_monthly=9500,
        pays_by="card",
        frequency="frequent",
        card_aliases=["LINKEDIN ADS", "LNKD*ADVERTISING", "LINKEDIN CORP"],
    ),
    dict(
        name="Delta Air Lines",
        department="Sales",
        category="Travel & events",
        base_monthly=2800,
        pays_by="card",
        frequency="lumpy",
        card_aliases=["DELTA AIR LINES", "DELTA 0062134567", "DELTA AIR"],
    ),
    dict(
        name="Marriott",
        department="Sales",
        category="Travel & events",
        base_monthly=2200,
        pays_by="card",
        frequency="lumpy",
        card_aliases=["MARRIOTT HOTELS", "MARRIOTT INTL", "MARRIOTT*RESV"],
    ),
    dict(
        name="Airbnb for Work",
        department="G&A",
        category="Travel & events",
        base_monthly=900,
        pays_by="card",
        frequency="lumpy",
        card_aliases=["AIRBNB * HMXXX", "AIRBNB FOR WORK", "AIRBNB *2BXXXX"],
    ),
]

# Envelope-level budget lines: a lump allocation for a department/category
# with no vendor named. Salaries & benefits is envelope-only across the
# board (payroll isn't tracked per-vendor); the rest cover the smaller,
# not-worth-itemizing spend in departments/categories that also have named
# vendors above.
ENVELOPES = [
    dict(department="Engineering", category="Salaries & benefits", base_monthly=205_000),
    dict(department="Sales", category="Salaries & benefits", base_monthly=115_000),
    dict(department="Marketing", category="Salaries & benefits", base_monthly=70_000),
    dict(department="G&A", category="Salaries & benefits", base_monthly=68_000),
    dict(department="Marketing", category="Software & tools", base_monthly=900),
    dict(department="Sales", category="Software & tools", base_monthly=1300),
    dict(department="G&A", category="Software & tools", base_monthly=700),
    dict(department="Sales", category="Contractor spend", base_monthly=2500),
    dict(department="G&A", category="Contractor spend", base_monthly=1800),
    dict(department="Sales", category="Marketing programs", base_monthly=3000),
    dict(department="G&A", category="Marketing programs", base_monthly=1500),
    dict(department="Engineering", category="Travel & events", base_monthly=700),
    dict(department="Marketing", category="Travel & events", base_monthly=1100),
]

# Envelope spend still has to actually show up SOMEWHERE in the actuals, or
# an envelope category (e.g. Salaries & benefits, which is envelope-only)
# would show 0 actual and a false -100% variance downstream. Real GL systems
# do carry catch-all AP lines for spend that isn't worth itemizing by vendor
# - a generic label here (never a real vendor name) is what tells downstream
# logic "this is envelope-level spend, there's no vendor to check it
# against."
ENVELOPE_GL_LABELS = {
    "Salaries & benefits": ["Payroll Run - Gusto", "PAYROLL - ADP TOTALSOURCE", "Payroll Processing - Various"],
    "Software & tools": ["Misc SaaS - Various Vendors", "MISC SOFTWARE SPEND", "Sundry Software Subscriptions"],
    "Contractor spend": ["Misc Contractor Spend - Various", "SUNDRY CONTRACTOR INVOICES"],
    "Marketing programs": ["Misc Marketing Spend - Various", "SUNDRY MARKETING VENDORS"],
    "Travel & events": ["Misc Travel & Expense - Various", "SUNDRY T&E REIMBURSEMENTS"],
}

# GoDaddy is deliberately NOT in VENDORS - it has real spend (below) but no
# budget line anywhere, i.e. untracked/shadow spend. Its vendor_raw is
# generated per-transaction with a different numeric suffix each time
# (matching real card-statement behavior for recurring merchant charges),
# not drawn from a fixed alias list like the budgeted vendors above.
GODADDY_MONTHS = (2, 7, 11)


def month_bounds(month, year=YEAR):
    start = date(year, month, 1)
    end = date(year, month, calendar.monthrange(year, month)[1])
    return start, end


def vendor_budget_for_month(vendor, month):
    growth = MONTHLY_GROWTH[vendor["category"]]
    amount = vendor["base_monthly"] * ((1 + growth) ** (month - 1))
    override = vendor.get("month_overrides", {}).get(month)
    return override if override is not None else amount


def envelope_budget_for_month(envelope, month):
    growth = MONTHLY_GROWTH[envelope["category"]]
    return envelope["base_monthly"] * ((1 + growth) ** (month - 1))


def noisy_total(budget_amount, spread=0.05):
    """budget_amount, perturbed by +/- spread (e.g. 0.05 = +/-5%)."""
    variance_pct = fake.pyfloat(min_value=-spread, max_value=spread)
    return round(budget_amount * (1 + variance_pct), 2)


def split_amount(total, n):
    """Split total into n positive parts via random stick-breaking."""
    if n <= 1:
        return [round(total, 2)]
    cuts = sorted(fake.pyfloat(min_value=0, max_value=1) for _ in range(n - 1))
    bounds = [0.0] + cuts + [1.0]
    return [round(total * (bounds[i + 1] - bounds[i]), 2) for i in range(n)]


def transaction_count(frequency):
    if frequency == "monthly":
        return 1
    if frequency == "frequent":
        return fake.random_int(min=2, max=4)
    if frequency == "lumpy":
        # Travel is lumpy even though it's budgeted evenly every month -
        # some months have none, most have one, occasionally two.
        return fake.random_element([0, 0, 1, 1, 2])
    return 1


def generate_budget_rows():
    rows = []
    for month in range(1, 13):
        month_label = date(YEAR, month, 1).strftime("%Y-%m")
        for vendor in VENDORS:
            rows.append(
                {
                    "month": month_label,
                    "department": vendor["department"],
                    "owner": DEPARTMENT_OWNERS[vendor["department"]],
                    "category": vendor["category"],
                    "vendor": vendor["name"],
                    "budget_type": "vendor",
                    "budgeted_amount": round(vendor_budget_for_month(vendor, month), 2),
                }
            )
        for envelope in ENVELOPES:
            amount = envelope_budget_for_month(envelope, month)
            rows.append(
                {
                    "month": month_label,
                    "department": envelope["department"],
                    "owner": DEPARTMENT_OWNERS[envelope["department"]],
                    "category": envelope["category"],
                    "vendor": "",
                    "budget_type": "envelope",
                    "budgeted_amount": round(amount, 2),
                }
            )
    return rows


def generate_card_transactions(rollup_actuals):
    rows = []
    for month in range(1, 13):
        start, end = month_bounds(month)
        for vendor in VENDORS:
            if vendor.get("zero_actuals") or vendor["pays_by"] != "card":
                continue
            budget_amount = vendor_budget_for_month(vendor, month)
            spread = 0.03 if month in vendor.get("month_overrides", {}) else 0.05
            total = noisy_total(budget_amount, spread)
            n = transaction_count(vendor["frequency"])
            if n == 0:
                continue
            for amount in split_amount(total, n):
                rows.append(
                    {
                        "date": fake.date_between(start_date=start, end_date=end).isoformat(),
                        "cardholder": DEPARTMENT_OWNERS[vendor["department"]],
                        "vendor_raw": fake.random_element(vendor["card_aliases"]),
                        "amount": amount,
                        "card_last4": DEPARTMENT_CARD_LAST4[vendor["department"]],
                    }
                )
                rollup_actuals[(date(YEAR, month, 1).strftime("%Y-%m"), vendor["category"])] += amount

    month_label_by_num = {m: date(YEAR, m, 1).strftime("%Y-%m") for m in range(1, 13)}
    for month in GODADDY_MONTHS:
        start, end = month_bounds(month)
        amount = round(fake.pyfloat(min_value=14, max_value=45), 2)
        rows.append(
            {
                "date": fake.date_between(start_date=start, end_date=end).isoformat(),
                "cardholder": DEPARTMENT_OWNERS["Marketing"],
                "vendor_raw": f"GoDaddy *{fake.random_int(min=100, max=199)}",
                "amount": amount,
                "card_last4": DEPARTMENT_CARD_LAST4["Marketing"],
            }
        )
        # GoDaddy has no budget line, but its real spend still has to land
        # somewhere in the legacy category/month rollup - Software & tools
        # is the closest fit.
        rollup_actuals[(month_label_by_num[month], "Software & tools")] += amount

    return rows


def generate_gl_transactions(rollup_actuals):
    rows = []
    invoice_counter = 1000
    for month in range(1, 13):
        start, end = month_bounds(month)
        month_label = date(YEAR, month, 1).strftime("%Y-%m")
        for vendor in VENDORS:
            if vendor.get("zero_actuals"):
                continue

            if vendor["pays_by"] == "invoice":
                budget_amount = vendor_budget_for_month(vendor, month)
                spread = 0.03 if month in vendor.get("month_overrides", {}) else 0.05
                amount = noisy_total(budget_amount, spread)
                invoice_counter += 1
                rows.append(
                    {
                        "date": fake.date_between(start_date=start, end_date=end).isoformat(),
                        "department": vendor["department"],
                        "vendor_raw": fake.random_element(vendor["gl_aliases"]),
                        "invoice_number": f"INV-{invoice_counter}",
                        "amount": amount,
                        "submitted_by": DEPARTMENT_OWNERS[vendor["department"]],
                    }
                )
                rollup_actuals[(month_label, vendor["category"])] += amount

            if vendor.get("extra_gl_month") == month:
                invoice_counter += 1
                amount = vendor["extra_gl_amount"]
                rows.append(
                    {
                        "date": fake.date_between(start_date=start, end_date=end).isoformat(),
                        "department": vendor["department"],
                        "vendor_raw": fake.random_element(vendor["gl_aliases"]),
                        "invoice_number": f"INV-{invoice_counter}",
                        "amount": amount,
                        "submitted_by": DEPARTMENT_OWNERS[vendor["department"]],
                    }
                )
                rollup_actuals[(month_label, vendor["category"])] += amount

        for envelope in ENVELOPES:
            budget_amount = envelope_budget_for_month(envelope, month)
            amount = noisy_total(budget_amount, spread=0.05)
            invoice_counter += 1
            rows.append(
                {
                    "date": fake.date_between(start_date=start, end_date=end).isoformat(),
                    "department": envelope["department"],
                    "vendor_raw": fake.random_element(ENVELOPE_GL_LABELS[envelope["category"]]),
                    "invoice_number": f"INV-{invoice_counter}",
                    "amount": amount,
                    "submitted_by": DEPARTMENT_OWNERS[envelope["department"]],
                }
            )
            rollup_actuals[(month_label, envelope["category"])] += amount

    return rows


def generate_legacy_rollup(budget_rows, rollup_actuals):
    """Roll the new multi-source data up into the old month/category
    budget_actuals.csv shape, so calculate_variance.py, generate_commentary.py,
    and app.py - none of which know about the richer files yet - keep working
    unchanged."""
    budget_totals = defaultdict(float)
    for row in budget_rows:
        budget_totals[(row["month"], row["category"])] += row["budgeted_amount"]

    # Kept simple and vendor-specific rather than trying to re-derive a
    # generic anomaly note from the rollup: the one scenario worth calling
    # out here is Coleman Consulting's planned June surge, so a category/
    # month reader has the same context the original single-file dataset
    # used to carry in its "notes" column.
    coleman_month = date(YEAR, 6, 1).strftime("%Y-%m")

    rows = []
    for month in range(1, 13):
        month_label = date(YEAR, month, 1).strftime("%Y-%m")
        for category in CATEGORIES:
            key = (month_label, category)
            budget = round(budget_totals.get(key, 0.0), 2)
            actual = round(rollup_actuals.get(key, 0.0), 2)
            note = ""
            if key == (coleman_month, "Contractor spend"):
                note = "Includes Coleman Consulting's planned June project surge (budgeted for)."
            rows.append(
                {
                    "month": month_label,
                    "category": category,
                    "budget": budget,
                    "actual": actual,
                    "notes": note,
                }
            )
    return rows


def write_csv(path, rows, fieldnames):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def main():
    budget_rows = generate_budget_rows()
    write_csv(
        "vendor_budget.csv",
        budget_rows,
        ["month", "department", "owner", "category", "vendor", "budget_type", "budgeted_amount"],
    )

    rollup_actuals = defaultdict(float)
    card_rows = generate_card_transactions(rollup_actuals)
    write_csv(
        "credit_card_transactions.csv",
        card_rows,
        ["date", "cardholder", "vendor_raw", "amount", "card_last4"],
    )

    gl_rows = generate_gl_transactions(rollup_actuals)
    write_csv(
        "gl_ap_transactions.csv",
        gl_rows,
        ["date", "department", "vendor_raw", "invoice_number", "amount", "submitted_by"],
    )

    legacy_rows = generate_legacy_rollup(budget_rows, rollup_actuals)
    write_csv("budget_actuals.csv", legacy_rows, ["month", "category", "budget", "actual", "notes"])

    vendor_count = len(VENDORS)
    envelope_count = len(ENVELOPES)
    print(f"Synthetic company: {COMPANY_NAME}")
    print(f"Wrote {len(budget_rows)} budget rows to vendor_budget.csv ({vendor_count} vendors, {envelope_count} envelopes, x 12 months)")
    print(f"Wrote {len(card_rows)} rows to credit_card_transactions.csv")
    print(f"Wrote {len(gl_rows)} rows to gl_ap_transactions.csv")
    print(f"Wrote {len(legacy_rows)} rows to budget_actuals.csv (legacy rollup for the existing dashboard)")


if __name__ == "__main__":
    main()
