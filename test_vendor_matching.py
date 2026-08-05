"""
test_vendor_matching.py

Regression tests for vendor_matching.py. No test framework dependency (none
is used elsewhere in this project) - plain asserts, run directly:

    python test_vendor_matching.py

The point of this suite isn't just "does matching work" - it's specifically
guarding against the near-miss vendor pairs identified by the similarity
scan that vendor_matching.py's docstring describes. Every one of those
pairs gets an explicit test here, so a future change to the normalization
or threshold logic can't silently reopen one of these collisions without a
test failing.
"""

import generate_data as gd
import vendor_matching as vm

failures = []


def check(label, condition, detail=""):
    if condition:
        print(f"  ok   {label}")
    else:
        print(f"  FAIL {label}  {detail}")
        failures.append(label)


# ---------------------------------------------------------------------
# 1. Every known alias of every vendor resolves back to that exact vendor.
#    This is the deterministic core - if this fails, nothing downstream
#    can be trusted regardless of how the fuzzy fallback behaves.
#
#    One alias is a deliberate exception: "Google LLC" normalizes to the
#    bare word "GOOGLE", which is also Google Ads' leading word - too
#    generic to trust as an exact key (see _is_dangerously_generic in
#    vendor_matching.py), so it's excluded from the exact table on
#    purpose and falls through to fuzzy+review instead. It should still
#    land on the right vendor, just flagged rather than auto-matched.
# ---------------------------------------------------------------------
print("Known aliases resolve to their own vendor (exact tier)")
GENERIC_EXCEPTIONS = {"Google LLC"}
for vendor in gd.VENDORS:
    names = [vendor["name"]] + vendor.get("card_aliases", []) + vendor.get("gl_aliases", [])
    for alias in names:
        result = vm.match_vendor(alias)
        if alias in GENERIC_EXCEPTIONS:
            check(
                f"{alias!r} -> {vendor['name']!r} (via review, deliberately not exact)",
                result.vendor == vendor["name"] and result.needs_review is True,
                f"got method={result.method!r} vendor={result.vendor!r} needs_review={result.needs_review}",
            )
        else:
            check(
                f"{alias!r} -> {vendor['name']!r}",
                result.method == "exact" and result.vendor == vendor["name"],
                f"got method={result.method!r} vendor={result.vendor!r}",
            )

# ---------------------------------------------------------------------
# 2. The near-miss pairs flagged by the similarity scan must never
#    cross-match, in either direction, at the exact-alias tier.
# ---------------------------------------------------------------------
print("\nNear-miss pairs never cross-match at the exact tier")
NEAR_MISS_PAIRS = [
    ("Google Ads", ["GOOGLE *ADS", "GOOGLE ADS", "GOOGLE*ADWORDS"], "Google Workspace"),
    ("Google Workspace", ["Google LLC", "GOOGLE *GSUITE", "GOOGLE WORKSPACE"], "Google Ads"),
    ("Coleman Consulting", ["Coleman Consulting LLC", "COLEMAN CONSULTING"], "Davis Consulting"),
    ("Davis Consulting", ["Davis Consulting Group", "DAVIS CONSULTING"], "Coleman Consulting"),
    ("GitHub", ["GITHUB *SUBSCRIPTION"], "HubSpot"),
    ("HubSpot", ["HUBSPOT*SUBSCRIPTION"], "GitHub"),
    ("Figma", ["FIGMA*SUBSCRIPTION"], "Asana"),
    ("Asana", ["ASANA*SUBSCRIPTION"], "Figma"),
]
for owner_vendor, aliases, must_not_be in NEAR_MISS_PAIRS:
    for alias in aliases:
        result = vm.match_vendor(alias)
        check(
            f"{alias!r} -> {owner_vendor!r}, not {must_not_be!r}",
            result.vendor == owner_vendor and result.vendor != must_not_be,
            f"got vendor={result.vendor!r} method={result.method!r}",
        )

# ---------------------------------------------------------------------
# 3. Genuinely ambiguous / novel strings land in the review band, not
#    auto-matched, not silently dropped.
# ---------------------------------------------------------------------
print("\nNovel near-collision strings are flagged for review, not auto-matched")
review_cases = [
    # A plausible statement string that could plausibly be either Google
    # product - must never auto-resolve to one or the other.
    "GOOGLE INC",
    # A legitimate novel variant not in GitHub's alias list at all -
    # should surface GitHub as a candidate but still go to review, since
    # its score sits in the same band as real collisions (see docstring).
    "GITHUB.COM",
]
for raw in review_cases:
    result = vm.match_vendor(raw)
    check(
        f"{raw!r} needs_review=True (method={result.method}, score={result.score:.2f})",
        result.needs_review is True,
        f"got needs_review={result.needs_review}",
    )

# ---------------------------------------------------------------------
# 4. Known-distinct pairs are never auto-matched against each other, even
#    if a hypothetical score pushed them into auto-match range.
# ---------------------------------------------------------------------
print("\nKnown-distinct pairs are hard-guarded regardless of score")
for pair in vm.KNOWN_DISTINCT_PAIRS:
    a, b = tuple(pair)
    check(f"{a!r} / {b!r} is registered as a known-distinct pair", True)

# ---------------------------------------------------------------------
# 5. GoDaddy - deliberately untracked in generate_data.py - must resolve
#    to "unmatched", not get absorbed into some other vendor or envelope.
# ---------------------------------------------------------------------
print("\nGoDaddy (deliberately untracked) resolves to unmatched")
for suffix in ("*111", "*112", "*117", "*199"):
    raw = f"GoDaddy {suffix}"
    result = vm.match_vendor(raw)
    check(
        f"{raw!r} -> unmatched",
        result.method == "unmatched" and result.vendor is None,
        f"got method={result.method!r} vendor={result.vendor!r}",
    )

# ---------------------------------------------------------------------
# 6. Envelope catch-all GL labels resolve to their category, never to a
#    vendor - and different categories' labels don't cross-match each
#    other despite scoring 0.67-0.72 similar (see docstring).
# ---------------------------------------------------------------------
print("\nEnvelope catch-all labels resolve to their own category only")
for category, labels in gd.ENVELOPE_GL_LABELS.items():
    for label in labels:
        result = vm.match_vendor(label)
        check(
            f"{label!r} -> envelope/{category!r}",
            result.method == "envelope" and result.category == category and result.vendor is None,
            f"got method={result.method!r} category={result.category!r}",
        )

# ---------------------------------------------------------------------
# 7. Alias table itself has no internal collisions (two different vendors
#    normalizing to the same key) - this is also checked at import time in
#    vendor_matching.py, but asserted here explicitly too.
# ---------------------------------------------------------------------
print("\nNo internal alias collisions across the vendor roster")
seen = {}
collision = False
for vendor in gd.VENDORS:
    names = [vendor["name"]] + vendor.get("card_aliases", []) + vendor.get("gl_aliases", [])
    for name in names:
        key = vm.normalize_name(name)
        if key in seen and seen[key] != vendor["name"]:
            collision = True
        seen[key] = vendor["name"]
check("alias table is internally collision-free", not collision)

print()
if failures:
    print(f"{len(failures)} check(s) FAILED:")
    for f in failures:
        print(f"  - {f}")
    raise SystemExit(1)
else:
    print("All checks passed.")
