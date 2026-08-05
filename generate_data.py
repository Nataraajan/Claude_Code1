"""
generate_data.py

Generates a synthetic monthly budget-vs-actual dataset for a fictional SaaS
company's FP&A team, and writes it to budget_actuals.csv.

Design:
- 5 cost categories typical of a SaaS company's opex structure.
- 12 consecutive months (Jan-Dec of the current year).
- Each category has a realistic monthly budget baseline (with a mild upward
  trend across the year, since SaaS opex tends to grow with headcount/scale).
- "Actual" spend is the budget plus noise:
    * Most category/month combinations stay within +/-5% of budget
      (normal day-to-day variance).
    * A small, deliberately chosen set of category/month combos get a
      larger, "planted" variance (>15%) to simulate a real event finance
      would need to investigate (e.g. a contractor surge, a marketing push,
      or a cancelled trip freeing up travel budget).
- Faker is used to (a) generate a synthetic company name for the report
  header/metadata and (b) drive the randomized noise generation, so runs
  are reproducible via Faker.seed().
"""

import csv
from datetime import date

from faker import Faker

# Reproducible randomness: same seed -> same synthetic dataset every run.
Faker.seed(42)
fake = Faker()

COMPANY_NAME = fake.company()

CATEGORIES = [
    "Salaries & benefits",
    "Software & tools",
    "Contractor spend",
    "Marketing programs",
    "Travel & events",
]

# Monthly budget baseline per category, roughly proportional to what a
# ~150-200 person SaaS company might plan for.
BASE_BUDGET = {
    "Salaries & benefits": 450_000,
    "Software & tools": 25_000,
    "Contractor spend": 60_000,
    "Marketing programs": 80_000,
    "Travel & events": 15_000,
}

# Mild month-over-month growth rate applied to the budget baseline, so the
# year isn't perfectly flat (headcount/tooling/marketing spend creep up).
MONTHLY_GROWTH = {
    "Salaries & benefits": 0.006,   # steady hiring
    "Software & tools": 0.010,      # new tool adoption
    "Contractor spend": 0.003,
    "Marketing programs": 0.004,
    "Travel & events": 0.002,
}

YEAR = date.today().year

# Deliberately planted variance spikes: (category, month_number, variance_pct)
# variance_pct is applied as actual = budget * (1 + variance_pct), so a
# negative value means significant underspend (e.g. a cancelled event).
PLANTED_SPIKES = {
    ("Contractor spend", 6): 0.22,     # June: project surge, over budget
    ("Marketing programs", 10): 0.18,  # October: conference push, over budget
    ("Travel & events", 3): -0.17,     # March: event cancelled, under budget
}


def monthly_budget(category: str, month: int) -> float:
    base = BASE_BUDGET[category]
    growth = MONTHLY_GROWTH[category]
    return round(base * ((1 + growth) ** (month - 1)), 2)


def actual_spend(category: str, month: int, budget: float) -> float:
    spike = PLANTED_SPIKES.get((category, month))
    if spike is not None:
        variance_pct = spike
    else:
        # Normal noise: stay within +/-5% of budget. fake.pyfloat draws
        # from Faker's own random generator so the whole dataset is
        # reproducible from a single Faker.seed() call.
        variance_pct = fake.pyfloat(min_value=-0.05, max_value=0.05)
    return round(budget * (1 + variance_pct), 2)


def note_for(category: str, month: int) -> str:
    notes = {
        ("Contractor spend", 6): "One-time contractor surge to finish Q2 platform migration",
        ("Marketing programs", 10): "Extra spend on Q4 industry conference sponsorship",
        ("Travel & events", 3): "Offsite cancelled; travel budget went largely unused",
    }
    return notes.get((category, month), "")


def generate_rows():
    rows = []
    for month in range(1, 13):
        month_label = date(YEAR, month, 1).strftime("%Y-%m")
        for category in CATEGORIES:
            budget = monthly_budget(category, month)
            actual = actual_spend(category, month, budget)
            rows.append(
                {
                    "month": month_label,
                    "category": category,
                    "budget": budget,
                    "actual": actual,
                    "notes": note_for(category, month),
                }
            )
    return rows


def main():
    rows = generate_rows()
    output_path = "budget_actuals.csv"
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["month", "category", "budget", "actual", "notes"])
        writer.writeheader()
        writer.writerows(rows)

    print(f"Synthetic company: {COMPANY_NAME}")
    print(f"Wrote {len(rows)} rows ({len(CATEGORIES)} categories x 12 months) to {output_path}")


if __name__ == "__main__":
    main()
