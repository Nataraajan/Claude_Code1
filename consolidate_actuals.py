"""
consolidate_actuals.py

Runs vendor_matching.match_vendor() over every row of
credit_card_transactions.csv and gl_ap_transactions.csv, and reports how
each transaction resolved: to a specific vendor (exact or fuzzy), to an
envelope category (a catch-all GL line, no vendor to check it against), or
unmatched (untracked spend, e.g. GoDaddy).

This is a verification/reporting script, not (yet) wired into
calculate_variance.py or app.py - it exists to prove the matcher behaves
correctly against the real, full dataset before that integration happens,
and to surface anything landing in the review queue.
"""

import csv
from collections import Counter

from vendor_matching import match_vendor

CARD_PATH = "credit_card_transactions.csv"
GL_PATH = "gl_ap_transactions.csv"


def load_rows(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def main():
    card_rows = load_rows(CARD_PATH)
    gl_rows = load_rows(GL_PATH)

    method_counts = Counter()
    review_queue = []
    unmatched = []

    for source, rows in (("card", card_rows), ("gl", gl_rows)):
        for row in rows:
            result = match_vendor(row["vendor_raw"])
            method_counts[result.method] += 1
            if result.needs_review:
                review_queue.append((source, row, result))
            if result.method == "unmatched":
                unmatched.append((source, row, result))

    total = len(card_rows) + len(gl_rows)
    print(f"Matched {total} transactions ({len(card_rows)} card, {len(gl_rows)} GL/AP)\n")
    print("By method:")
    for method in ("exact", "fuzzy", "envelope", "unmatched"):
        print(f"  {method:10} {method_counts[method]}")

    print(f"\nNeeds review: {len(review_queue)}")
    for source, row, result in review_queue:
        print(
            f"  [{source}] {row['date']}  {row['vendor_raw']!r:35} "
            f"-> best guess: {result.vendor!r} (score {result.score:.2f}, "
            f"runner-up: {result.candidates[1] if len(result.candidates) > 1 else None})"
        )

    print(f"\nUnmatched (untracked spend): {len(unmatched)}")
    for source, row, result in unmatched:
        print(f"  [{source}] {row['date']}  {row['vendor_raw']!r:35}  {row['amount']}")


if __name__ == "__main__":
    main()
