"""
calculate_variance.py

Reads budget_actuals.csv (produced by generate_data.py) and computes, for
every category/month row:

    variance_dollars = actual - budget
    variance_pct     = (actual - budget) / budget

Any row where the *absolute* variance_pct exceeds a configurable threshold
(default 10%) is flagged for FP&A review. Results are printed to the
console as a readable report and also written to variance_report.csv so
they can be dropped into a deck or forwarded to category owners.
"""

import csv

INPUT_PATH = "budget_actuals.csv"
OUTPUT_PATH = "variance_report.csv"
THRESHOLD_PCT = 0.10  # 10%


def load_rows(path):
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        return list(reader)


def compute_variance(rows):
    results = []
    for row in rows:
        budget = float(row["budget"])
        actual = float(row["actual"])

        variance_dollars = actual - budget
        # Guard against a zero budget so a real dataset can't divide by zero;
        # not expected with our synthetic data, but keeps this robust.
        variance_pct = variance_dollars / budget if budget else 0.0

        results.append(
            {
                "month": row["month"],
                "category": row["category"],
                "budget": round(budget, 2),
                "actual": round(actual, 2),
                "variance_dollars": round(variance_dollars, 2),
                "variance_pct": round(variance_pct * 100, 2),
                "flagged": abs(variance_pct) > THRESHOLD_PCT,
                "notes": row.get("notes", ""),
            }
        )
    return results


def print_report(results):
    flagged = [r for r in results if r["flagged"]]

    print(f"Loaded {len(results)} category/month rows from {INPUT_PATH}")
    print(f"Threshold: +/-{THRESHOLD_PCT * 100:.0f}%")
    print(f"Flagged rows: {len(flagged)}\n")

    if not flagged:
        print("No variances exceeded the threshold.")
        return

    header = f"{'Month':8} {'Category':22} {'Budget':>12} {'Actual':>12} {'Var $':>12} {'Var %':>8}"
    print(header)
    print("-" * len(header))
    for r in sorted(flagged, key=lambda r: (r["month"], r["category"])):
        print(
            f"{r['month']:8} {r['category']:22} "
            f"{r['budget']:>12,.2f} {r['actual']:>12,.2f} "
            f"{r['variance_dollars']:>12,.2f} {r['variance_pct']:>7.1f}%"
        )
        if r["notes"]:
            print(f"    note: {r['notes']}")


def write_report(results, path):
    fieldnames = [
        "month",
        "category",
        "budget",
        "actual",
        "variance_dollars",
        "variance_pct",
        "flagged",
        "notes",
    ]
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(results)


def main():
    rows = load_rows(INPUT_PATH)
    results = compute_variance(rows)
    print_report(results)
    write_report(results, OUTPUT_PATH)
    print(f"\nFull variance detail written to {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
