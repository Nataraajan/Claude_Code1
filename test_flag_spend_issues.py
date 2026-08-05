"""
test_flag_spend_issues.py

Regression tests for flag_spend_issues.py. No test framework dependency
(none is used elsewhere in this project) - plain asserts, run directly:

    python test_flag_spend_issues.py

Two kinds of coverage on purpose:
  1. Integration checks against the real generated files - confirms the
     known scenarios (Asana, GoDaddy) actually get flagged correctly end
     to end, and that a vendor with real spend (Coleman Consulting) does
     NOT get a false missing_spend flag.
  2. Isolated unit tests of build_flags() with small synthetic inputs -
     specifically for the envelope materiality threshold, which the real
     dataset currently never crosses (nothing this year exceeds 10%). That
     makes it a fact about this run's random seed, not a guarantee - an
     isolated test proves the threshold logic itself is correct regardless
     of what the generator happens to produce.
"""

from flag_spend_issues import (
    build_budget_totals,
    build_flags,
    consolidate_actuals,
    load_rows,
    BUDGET_PATH,
    CARD_PATH,
    GL_PATH,
)

failures = []


def check(label, condition, detail=""):
    if condition:
        print(f"  ok   {label}")
    else:
        print(f"  FAIL {label}  {detail}")
        failures.append(label)


# ---------------------------------------------------------------------
# 1. Integration: real generated files produce the expected flags.
# ---------------------------------------------------------------------
print("Integration: flags against the real generated dataset")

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

missing_spend_flags = [f for f in flags if f["kind"] == "missing_spend"]
untracked_flags = [f for f in flags if f["kind"] == "untracked_spend"]

check(
    "Asana flagged as missing_spend, owned by Brian Yang / Engineering",
    any(
        f["owner"] == "Brian Yang" and f["department"] == "Engineering" and "Asana" in f["message"]
        for f in missing_spend_flags
    ),
    f"missing_spend flags: {missing_spend_flags}",
)
check(
    "Exactly one missing_spend flag (only Asana)",
    len(missing_spend_flags) == 1,
    f"got {len(missing_spend_flags)}: {missing_spend_flags}",
)
check(
    "GoDaddy flagged as untracked_spend, owned by Leslie Johnson / Marketing, as ONE grouped line",
    len(untracked_flags) == 1
    and untracked_flags[0]["owner"] == "Leslie Johnson"
    and untracked_flags[0]["department"] == "Marketing"
    and "GoDaddy" in untracked_flags[0]["message"]
    and "3 txns" in untracked_flags[0]["message"],
    f"untracked_spend flags: {untracked_flags}",
)
check(
    "Coleman Consulting (has real actuals) is NOT flagged as missing_spend",
    not any("Coleman Consulting" in f["message"] for f in missing_spend_flags),
    f"missing_spend flags: {missing_spend_flags}",
)
check(
    # vendor_actual only gains a key when a transaction actually matches to
    # it, so a vendor with zero real spend is simply absent - .get(..., 0.0)
    # is the correct way to read that, matching build_flags() itself.
    "No vendor with real spend is falsely flagged missing_spend",
    all(vendor_actual.get(f["subject"], 0.0) == 0.0 for f in missing_spend_flags),
    f"missing_spend flags: {missing_spend_flags}",
)

# ---------------------------------------------------------------------
# 2. Isolated unit tests of build_flags() - synthetic inputs, independent
#    of whatever the current generated dataset's random noise happens to
#    do this run.
# ---------------------------------------------------------------------
print("\nUnit: missing_spend fires only when actual is exactly zero")
vb = {"Widget Co": 12000.0}
vo = {"Widget Co": "Test Owner"}
vd = {"Widget Co": "Engineering"}
eb, eo = {}, {}

flags_zero = build_flags(vb, vo, vd, eb, eo, {"Widget Co": 0.0}, {}, {})
check("zero actual -> flagged", len(flags_zero) == 1 and flags_zero[0]["kind"] == "missing_spend")

flags_nonzero = build_flags(vb, vo, vd, eb, eo, {"Widget Co": 500.0}, {}, {})
check("nonzero actual -> not flagged", len(flags_nonzero) == 0, f"got {flags_nonzero}")

print("\nUnit: untracked_spend groups by code-stripped key and attributes to cardholder")
unmatched = {
    "ACME WIDGETS": {
        "total": 150.0, "count": 2, "example": "Acme Widgets #204",
        "people": __import__("collections").Counter({"David Guzman": 2}),
    }
}
flags_untracked = build_flags({}, {}, {}, {}, {}, {}, {}, unmatched)
check(
    "untracked vendor attributed to its cardholder's department",
    len(flags_untracked) == 1
    and flags_untracked[0]["owner"] == "David Guzman"
    and flags_untracked[0]["department"] == "Sales",
    f"got {flags_untracked}",
)

print("\nUnit: envelope_zero_actuals fires when nothing at all is mapped to the envelope")
eb2 = {("Sales", "Travel & events"): 8000.0}
eo2 = {("Sales", "Travel & events"): "Test Owner"}
flags_env_zero = build_flags({}, {}, {}, eb2, eo2, {}, {}, {})
check(
    "zero envelope actuals -> flagged",
    len(flags_env_zero) == 1 and flags_env_zero[0]["kind"] == "envelope_zero_actuals",
    f"got {flags_env_zero}",
)

print("\nUnit: envelope_exceeds_budget respects the materiality threshold (10%)")
eb3 = {("Sales", "Travel & events"): 10000.0}
eo3 = {("Sales", "Travel & events"): "Test Owner"}

flags_under = build_flags({}, {}, {}, eb3, eo3, {}, {("Sales", "Travel & events"): 10499.0}, {})
check("5% over budget -> NOT flagged (below threshold)", len(flags_under) == 0, f"got {flags_under}")

flags_over = build_flags({}, {}, {}, eb3, eo3, {}, {("Sales", "Travel & events"): 11500.0}, {})
check(
    "15% over budget -> flagged (above threshold)",
    len(flags_over) == 1 and flags_over[0]["kind"] == "envelope_exceeds_budget",
    f"got {flags_over}",
)

flags_under_budget = build_flags({}, {}, {}, eb3, eo3, {}, {("Sales", "Travel & events"): 9000.0}, {})
check("under budget -> not flagged at all", len(flags_under_budget) == 0, f"got {flags_under_budget}")

print()
if failures:
    print(f"{len(failures)} check(s) FAILED:")
    for f in failures:
        print(f"  - {f}")
    raise SystemExit(1)
else:
    print("All checks passed.")
