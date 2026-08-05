"""
vendor_matching.py

Matches the messy vendor_raw strings in credit_card_transactions.csv and
gl_ap_transactions.csv back to the canonical vendors in vendor_budget.csv
(or correctly identifies that a transaction is untracked/envelope spend).

Design, and why it looks like this
-----------------------------------------------------------------------
A similarity scan across every vendor's known aliases (see the analysis
that preceded this file) showed that a single fuzzy-match threshold can't
safely separate "same vendor, different spelling" from "different vendor,
coincidentally similar name":

  - "Google Ads" vs "Google Workspace" scores 0.73-0.75 even after
    stripping legal/merchant boilerplate - genuinely different products
    that happen to share a parent brand name.
  - "Coleman Consulting" vs "Davis Consulting" scores 0.71 for the same
    reason ("Consulting" is real shared content, not noise).
  - A legitimate NOVEL variant of a real vendor - e.g. "GITHUB.COM", which
    isn't in GitHub's alias list - scores 0.75 too. It lands in the exact
    same range as the false collisions above.

Since true matches and real collisions overlap in score, there is no safe
single cutoff. So matching works in three tiers instead of one:

  1. Exact, normalized alias lookup (built from generate_data.VENDORS and
     generate_data.ENVELOPE_GL_LABELS) - deterministic, zero ambiguity,
     resolves every transaction this project's own generator produces.
  2. Fuzzy fallback for strings that miss the lookup entirely - genuinely
     novel spellings, or vendors like GoDaddy that were deliberately left
     out of the budget (untracked spend - "no match" is the CORRECT
     answer there, not a failure).
  3. A REVIEW band, not a match/no-match line: scores in
     [REVIEW_THRESHOLD, AUTO_THRESHOLD) are never auto-applied - they come
     back as a best-guess candidate that needs a human to confirm, exactly
     because that band is where "GITHUB.COM" and "Coleman vs. Davis
     Consulting" both live. Only near-exact matches (>= AUTO_THRESHOLD,
     which normalization already gets most legitimate variants to) are
     applied automatically.

KNOWN_DISTINCT_PAIRS is a second, independent guard on top of that: vendor
pairs proven risky by the similarity scan are never auto-matched against
each other, even if some future alias addition pushed a score above
AUTO_THRESHOLD. Belt and suspenders, not a substitute for the review band.
"""

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

import generate_data as gd

AUTO_THRESHOLD = 0.92   # only near-exact / boilerplate-only differences auto-match
REVIEW_THRESHOLD = 0.60  # below this, confidently untracked (e.g. GoDaddy) - no review needed

# Pairs proven to sit dangerously close in similarity even after
# normalization - see the module docstring. A fuzzy match implicating
# either vendor in a pair here is always forced to review, regardless of
# score, as a hard override independent of the threshold band above.
KNOWN_DISTINCT_PAIRS = {
    frozenset({"Google Ads", "Google Workspace"}),
    frozenset({"Coleman Consulting", "Davis Consulting"}),
    frozenset({"Google Ads", "LinkedIn Ads"}),
}

_BOILERPLATE_PATTERNS = [
    r"\bINC\.?\b",
    r"\bLLC\b",
    r"\bCORP\.?\b",
    r"\bGROUP\b",
    r"\bGRP\b",
    r"\bLTD\.?\b",
    r"\*?SUBSCRIPTION\b",
    r"\*?RESV\b",
    r"\bVARIOUS\b",
    r"\bMISC\b",
    r"\bSUNDRY\b",
]
_BOILERPLATE_RE = re.compile("|".join(_BOILERPLATE_PATTERNS))
_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]+")


def normalize_name(raw):
    """Upper-case, strip legal-entity and merchant-descriptor boilerplate,
    collapse to single spaces. This is what similarity is computed on, and
    what the exact-alias lookup is keyed by - never the raw string."""
    s = raw.upper()
    s = _BOILERPLATE_RE.sub("", s)
    s = _NON_ALNUM_RE.sub(" ", s).strip()
    return s


def _is_dangerously_generic(normalized_alias, owner_vendor):
    """True if normalized_alias is a single bare word that's also the
    leading word of a DIFFERENT vendor's name - e.g. "Google LLC" collapses
    to just "GOOGLE" once the legal suffix is stripped, and "GOOGLE" is the
    shared leading word of both Google Ads and Google Workspace. Such an
    alias is too generic to trust as an exact, unambiguous match: it's
    excluded from ALIAS_LOOKUP so it falls through to fuzzy matching
    instead, where the ambiguity correctly surfaces as needs_review rather
    than a silent (and possibly wrong) auto-match."""
    if " " in normalized_alias or not normalized_alias:
        return False
    for vendor in gd.VENDORS:
        if vendor["name"] == owner_vendor:
            continue
        leading_word = normalize_name(vendor["name"]).split(" ")[0]
        if leading_word == normalized_alias:
            return True
    return False


def _vendor_alias_map():
    """normalized alias -> canonical vendor name, built from every vendor's
    own name plus its card/gl aliases. Raises if two DIFFERENT vendors ever
    normalize to the same string - that would mean the roster itself is
    ambiguous, which should fail loudly at import time, not silently
    misroute transactions later."""
    lookup = {}
    for vendor in gd.VENDORS:
        names = [vendor["name"]] + vendor.get("card_aliases", []) + vendor.get("gl_aliases", [])
        for name in names:
            key = normalize_name(name)
            if _is_dangerously_generic(key, vendor["name"]):
                continue
            if key in lookup and lookup[key] != vendor["name"]:
                raise ValueError(
                    f"Alias collision: {key!r} normalizes to both "
                    f"{lookup[key]!r} and {vendor['name']!r}"
                )
            lookup[key] = vendor["name"]
    return lookup


def _envelope_label_map():
    """normalized catch-all GL label -> category. These rows represent
    envelope spend with no vendor to check them against, by construction -
    they must never enter vendor matching at all, exact or fuzzy."""
    lookup = {}
    for category, labels in gd.ENVELOPE_GL_LABELS.items():
        for label in labels:
            lookup[normalize_name(label)] = category
    return lookup


def _vendor_candidate_names():
    """canonical vendor name -> list of its normalized alias strings, used
    for fuzzy scoring."""
    candidates = {}
    for vendor in gd.VENDORS:
        names = [vendor["name"]] + vendor.get("card_aliases", []) + vendor.get("gl_aliases", [])
        candidates[vendor["name"]] = [normalize_name(n) for n in names]
    return candidates


ALIAS_LOOKUP = _vendor_alias_map()
ENVELOPE_LABEL_LOOKUP = _envelope_label_map()
VENDOR_CANDIDATES = _vendor_candidate_names()


@dataclass
class MatchResult:
    raw: str
    method: str  # "exact" | "fuzzy" | "envelope" | "unmatched"
    vendor: str | None  # canonical vendor name, or None
    category: str | None  # set for "envelope" matches only
    score: float
    needs_review: bool
    candidates: list  # top fuzzy candidates as (vendor, score), for review UIs


def _best_candidates(normalized_raw, top_n=3):
    scored = []
    for vendor, alias_list in VENDOR_CANDIDATES.items():
        best = max(SequenceMatcher(None, normalized_raw, alias).ratio() for alias in alias_list)
        scored.append((vendor, best))
    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored[:top_n]


def match_vendor(vendor_raw):
    """Match a single raw vendor string (from either actuals file) to a
    canonical vendor, an envelope category, or neither. Never raises on an
    unrecognized string - "unmatched" is a normal, expected outcome."""
    normalized = normalize_name(vendor_raw)

    if normalized in ENVELOPE_LABEL_LOOKUP:
        return MatchResult(
            raw=vendor_raw, method="envelope", vendor=None,
            category=ENVELOPE_LABEL_LOOKUP[normalized], score=1.0,
            needs_review=False, candidates=[],
        )

    if normalized in ALIAS_LOOKUP:
        return MatchResult(
            raw=vendor_raw, method="exact", vendor=ALIAS_LOOKUP[normalized],
            category=None, score=1.0, needs_review=False, candidates=[],
        )

    candidates = _best_candidates(normalized)
    top_vendor, top_score = candidates[0]

    if top_score < REVIEW_THRESHOLD:
        return MatchResult(
            raw=vendor_raw, method="unmatched", vendor=None, category=None,
            score=top_score, needs_review=False, candidates=candidates,
        )

    runner_up_vendor = candidates[1][0] if len(candidates) > 1 else None
    is_known_distinct_pair = (
        runner_up_vendor is not None
        and frozenset({top_vendor, runner_up_vendor}) in KNOWN_DISTINCT_PAIRS
    )

    if top_score >= AUTO_THRESHOLD and not is_known_distinct_pair:
        return MatchResult(
            raw=vendor_raw, method="fuzzy", vendor=top_vendor, category=None,
            score=top_score, needs_review=False, candidates=candidates,
        )

    # Confident-ish but not auto-match territory (or a known-risky pair
    # regardless of score): surface the best guess, but flag it - this is
    # exactly the band where real matches and real collisions overlap.
    return MatchResult(
        raw=vendor_raw, method="fuzzy", vendor=top_vendor, category=None,
        score=top_score, needs_review=True, candidates=candidates,
    )
