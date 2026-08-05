"""
app.py

Streamlit dashboard for the variance analyzer. This file is presentation
only: it imports load_rows() and compute_variance() from
calculate_variance.py rather than re-implementing the variance math, so
the dashboard and the CLI report always agree.
"""

import io
import logging
import os

import pandas as pd
import requests
import streamlit as st
from dotenv import load_dotenv
from openpyxl.styles import Alignment, Font, PatternFill

# Loads SLACK_WEBHOOK_URL (and any other local secrets) from a .env file in
# the project root, if one exists. This decouples the app from whichever
# terminal/session happens to start `streamlit run` - a shell-exported env
# var only reaches the app if the server was launched from that exact shell.
load_dotenv()

from calculate_variance import INPUT_PATH, OUTPUT_PATH, THRESHOLD_PCT, compute_variance, load_rows, write_report
from generate_commentary import (
    build_user_prompt,
    call_claude,
    compute_confidence,
    format_context,
    gather_context,
    get_client,
    get_variance_row,
    parse_json_response,
    prior_month_context,
    real_transactions,
)

logger = logging.getLogger(__name__)

st.set_page_config(page_title="Budget vs Actual Variance", layout="wide")
st.title("Budget vs Actual Variance Dashboard")

# Used both in the first-visit explainer below and as the actual "flagged"
# column text further down - defined once, up top, so the instructions and
# the badge they refer to can never drift out of sync with each other.
#
# Row selection in st.dataframe is done via a checkbox at the far LEFT of
# the table, not by clicking a cell - and the "flagged" column sits near
# the right, several columns away from that checkbox. An earlier version of
# this hint said "click to view" directly on the badge, which pointed users
# at the wrong spot entirely (clicking the badge cell itself does nothing).
# Wording now says "select" rather than "click" to match the checkbox
# affordance Streamlit actually renders, not the cell the hint lives in.
FLAGGED_LABEL = "FLAGGED — select row to view"
OK_LABEL = "OK"

# First-time-visitor aid, not a permanent fixture - kept to two short lines
# so it doesn't compete with the actual dashboard below it. st.info() gives
# a theme-aware light background + border for free (adapts correctly in
# both light and dark mode), which is why this uses it instead of a
# hand-rolled colored box - this file has a history of contrast bugs from
# hardcoded colors that don't survive a theme switch.
st.info(
    "**What this is:** A budget-variance dashboard that automatically flags categories running "
    "more than 10% off plan, then drafts an AI explanation for each one — grounded in the real "
    "vendor-level transactions behind the number, not just the category total.\n\n"
    "**Try it:** check the box at the left of any row marked **FLAGGED** below (not the row "
    "itself - the checkbox) to open its commentary panel, where you'll see a confidence level, "
    "the AI's drafted explanation, and an editable Approve button.",
    icon="👋",
)

SLACK_CONFIDENCE_COLORS = {"high": "#16a34a", "medium": "#d97706", "low": "#dc2626"}
SLACK_CONFIDENCE_EMOJI = {"high": "🟢", "medium": "🟠", "low": "🔴"}


def post_approval_to_slack(category, month, variance_dollars, variance_pct, confidence, commentary_text):
    """Post an approved commentary item to Slack as a Block Kit card.

    Reads the webhook URL from SLACK_WEBHOOK_URL rather than hardcoding it.
    If that env var isn't set, this skips the post and just logs - it never
    raises, so a missing webhook can't take down the dashboard.
    """
    webhook_url = os.environ.get("SLACK_WEBHOOK_URL")
    if not webhook_url:
        logger.info("SLACK_WEBHOOK_URL not set; skipping Slack notification for %s - %s.", category, month)
        return False

    confidence = (confidence or "low").lower()
    color = SLACK_CONFIDENCE_COLORS.get(confidence, "#6b7280")
    emoji = SLACK_CONFIDENCE_EMOJI.get(confidence, "⚪")

    payload = {
        "attachments": [
            {
                # Legacy attachment wrapper is what gives Block Kit content
                # the colored sidebar - there's no block-level color property.
                "color": color,
                "blocks": [
                    {
                        "type": "header",
                        "text": {
                            "type": "plain_text",
                            "text": f"Variance approved: {category} — {month}",
                            "emoji": True,
                        },
                    },
                    {
                        "type": "section",
                        "fields": [
                            {"type": "mrkdwn", "text": f"*Variance ($):*\n{variance_dollars:+,.2f}"},
                            {"type": "mrkdwn", "text": f"*Variance (%):*\n{variance_pct:+.1f}%"},
                            {"type": "mrkdwn", "text": f"*Confidence:*\n{emoji} {confidence.capitalize()}"},
                        ],
                    },
                    {"type": "divider"},
                    {
                        "type": "section",
                        "text": {"type": "mrkdwn", "text": f"*Approved commentary:*\n{commentary_text}"},
                    },
                    {
                        "type": "context",
                        "elements": [
                            {"type": "mrkdwn", "text": "Approved via Budget vs Actual Variance Dashboard"}
                        ],
                    },
                ],
            }
        ]
    }

    try:
        response = requests.post(webhook_url, json=payload, timeout=5)
        response.raise_for_status()
    except requests.RequestException as e:
        logger.warning("Failed to post approval to Slack for %s - %s: %s", category, month, e)
        return False

    return True


@st.cache_data
def get_results():
    rows = load_rows(INPUT_PATH)
    return compute_variance(rows)


results = get_results()
df = pd.DataFrame(results)

# generate_commentary.py reads variance rows from OUTPUT_PATH on disk rather
# than from this in-memory df, so keep that file in sync with what's actually
# displayed before any commentary lookup can read it.
write_report(results, OUTPUT_PATH)

if "reviewer_notes" not in st.session_state:
    st.session_state.reviewer_notes = {}
if "selected_item" not in st.session_state:
    st.session_state.selected_item = None


@st.cache_data(show_spinner="Generating AI commentary...")
def get_commentary(category, month):
    row = get_variance_row(category, month)
    if row is None:
        return None

    variance_dollars = float(row["variance_dollars"])
    transactions = real_transactions(category, month)
    confidence, _ = compute_confidence(transactions, variance_dollars)
    prior_month, prior_variance_pct = prior_month_context(category, month)
    context_text = format_context(gather_context(category, month))

    client = get_client()
    if client is None:
        prior_text = f"{prior_variance_pct:+.1f}%" if prior_variance_pct is not None else "no data available"
        return {
            "primary_cause": "ANTHROPIC_API_KEY not set - showing the pre-computed confidence tier only; "
            "no AI narrative available in dry-run mode.",
            "confidence": confidence,
            "supporting_evidence": [t["content"] for t in gather_context(category, month)],
            "alternate_cause": None,
            "trend_context": f"Prior month ({prior_month}) variance for this category: {prior_text}.",
        }

    user_prompt = build_user_prompt(row, context_text, confidence, prior_month, prior_variance_pct)
    raw_text = call_claude(client, user_prompt)
    return parse_json_response(raw_text)


HEADER_FILL = PatternFill(start_color="1F2937", end_color="1F2937", fill_type="solid")
HEADER_FONT = Font(bold=True, color="FFFFFF")
HEADER_ALIGN = Alignment(horizontal="center", vertical="center", wrap_text=True)
WRAP_ALIGN = Alignment(vertical="top", wrap_text=True)
CONFIDENCE_COLORS = {"High": "16A34A", "Medium": "D97706", "Low": "DC2626"}


def _style_header_row(worksheet, ncols):
    for col_idx in range(1, ncols + 1):
        cell = worksheet.cell(row=1, column=col_idx)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = HEADER_ALIGN
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions


def build_excel_export(display_df):
    """Build a formatted .xlsx (Data + Commentary tabs) as bytes for download."""
    data_export = display_df[
        ["month", "category", "budget", "actual", "variance_dollars", "variance_pct", "flagged"]
    ].copy()
    # The on-screen "flagged" value carries a "click to view" hint meant for
    # the interactive table - meaningless in a static spreadsheet, so it's
    # normalized back to a plain FLAGGED/OK here before export.
    data_export["flagged"] = data_export["flagged"].map(lambda v: "FLAGGED" if v == FLAGGED_LABEL else "OK")
    data_export["variance_pct"] = data_export["variance_pct"] / 100
    data_export.columns = ["Month", "Category", "Budget", "Actual", "Variance ($)", "Variance (%)", "Flagged"]

    commentary_records = []
    for _, r in display_df[display_df["flagged"] == FLAGGED_LABEL].iterrows():
        category, month = r["category"], r["month"]
        commentary = get_commentary(category, month) or {}
        evidence = commentary.get("supporting_evidence") or []
        commentary_records.append(
            {
                "Month": month,
                "Category": category,
                "Variance ($)": r["variance_dollars"],
                "Variance (%)": r["variance_pct"] / 100,
                "Confidence": commentary.get("confidence", "").capitalize(),
                "Reviewer Notes (Approved)": st.session_state.reviewer_notes.get((category, month), "Pending review"),
                "Supporting Evidence": "\n".join(f"- {e}" for e in evidence),
            }
        )
    commentary_export = pd.DataFrame(
        commentary_records,
        columns=[
            "Month",
            "Category",
            "Variance ($)",
            "Variance (%)",
            "Confidence",
            "Reviewer Notes (Approved)",
            "Supporting Evidence",
        ],
    )

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        data_export.to_excel(writer, sheet_name="Data", index=False)
        commentary_export.to_excel(writer, sheet_name="Commentary", index=False)

        data_ws = writer.sheets["Data"]
        _style_header_row(data_ws, len(data_export.columns))
        for row_idx, flagged in enumerate(data_export["Flagged"], start=2):
            for col_idx in range(1, len(data_export.columns) + 1):
                cell = data_ws.cell(row=row_idx, column=col_idx)
                if col_idx in (3, 4, 5):
                    cell.number_format = "$#,##0.00"
                elif col_idx == 6:
                    cell.number_format = "0.0%"
                if flagged == "FLAGGED":
                    cell.font = Font(bold=True, color="7A1F1F")
        for letter, width in {"A": 12, "B": 22, "C": 16, "D": 16, "E": 16, "F": 14, "G": 12}.items():
            data_ws.column_dimensions[letter].width = width

        commentary_ws = writer.sheets["Commentary"]
        _style_header_row(commentary_ws, len(commentary_export.columns))
        for row_idx in range(2, len(commentary_export) + 2):
            row_data = commentary_export.iloc[row_idx - 2]
            for col_idx, col_name in enumerate(commentary_export.columns, start=1):
                cell = commentary_ws.cell(row=row_idx, column=col_idx)
                if col_name == "Variance ($)":
                    cell.number_format = "$#,##0.00"
                elif col_name == "Variance (%)":
                    cell.number_format = "0.0%"
                elif col_name == "Confidence":
                    cell.font = Font(bold=True, color=CONFIDENCE_COLORS.get(row_data["Confidence"], "6B7280"))
                elif col_name in ("Reviewer Notes (Approved)", "Supporting Evidence"):
                    cell.alignment = WRAP_ALIGN
            commentary_ws.row_dimensions[row_idx].height = 60
        for letter, width in {"A": 12, "B": 22, "C": 16, "D": 14, "E": 14, "F": 45, "G": 55}.items():
            commentary_ws.column_dimensions[letter].width = width

    return buffer.getvalue()


total_budget = df["budget"].sum()
total_actual = df["actual"].sum()
# Net variance: favorable and unfavorable line items offset each other, so
# this can look small even when individual categories swing hard - that's
# expected for a net figure, not a bug. Total absolute variance below is the
# complementary "how much moved, regardless of direction" figure.
net_variance_pct = (total_actual - total_budget) / total_budget * 100 if total_budget else 0.0
total_abs_variance_pct = df["variance_dollars"].abs().sum() / total_budget * 100 if total_budget else 0.0
flagged_count = int(df["flagged"].sum())

col1, col2, col3, col4, col5 = st.columns(5)
col1.metric("Total Budget", f"${total_budget:,.0f}")
col2.metric("Total Actual", f"${total_actual:,.0f}")
col3.metric(
    "Net Variance %",
    f"{net_variance_pct:+.1f}%",
    help="(Total actual - total budget) / total budget. Favorable and "
    "unfavorable line items offset each other, so this can be small even "
    "when individual categories vary a lot - see Total Absolute Variance %.",
)
col4.metric(
    "Total Absolute Variance %",
    f"{total_abs_variance_pct:.1f}%",
    help="Sum of |actual - budget| across all line items, divided by total "
    "budget. Captures the overall magnitude of variance without positive "
    "and negative items canceling out.",
)
col5.metric("Flagged Items", flagged_count)

st.subheader(f"Line items (flagged threshold: ±{THRESHOLD_PCT * 100:.0f}%)")


def highlight_flagged(row):
    style = "background-color: #7a1f1f; color: #ffffff; font-weight: 600" if row["flagged"] == FLAGGED_LABEL else ""
    return [style if col != "flagged" else "" for col in row.index]


def badge_flagged(value):
    if value == FLAGGED_LABEL:
        return "color: #dc2626; font-weight: 700"
    return "color: #9ca3af"


display_df = df[["month", "category", "budget", "actual", "variance_dollars", "variance_pct", "flagged"]].copy()
# Streamlit infers a checkbox column for bool dtype regardless of Styler
# formatting, so the "flagged" column needs to actually be text data (not a
# bool with a display format) to render as a plain label instead of a widget.
# Keeping a second hidden bool column doesn't work either - Streamlit reads
# columns straight off the underlying DataFrame and ignores Styler.hide(), so
# the row-highlight check below compares against the text label directly
# instead of carrying a separate boolean column. FLAGGED_LABEL carries a
# "click to view" hint so a flagged row's clickability doesn't depend on
# someone having read the explainer box above the table first.
display_df["flagged"] = display_df["flagged"].map({True: FLAGGED_LABEL, False: OK_LABEL})
display_df["reviewer_notes"] = [
    st.session_state.reviewer_notes.get((row.category, row.month), "") for row in display_df.itertuples()
]

styled = (
    display_df.style.apply(highlight_flagged, axis=1)
    .map(badge_flagged, subset=["flagged"])
    .format(
        {
            "budget": "{:,.2f}",
            "actual": "{:,.2f}",
            "variance_dollars": "{:,.2f}",
            "variance_pct": "{:+.1f}%",
        }
    )
)

event = st.dataframe(
    styled,
    width="stretch",
    hide_index=True,
    column_config={"reviewer_notes": st.column_config.TextColumn("Reviewer notes")},
    on_select="rerun",
    selection_mode="single-row",
    key="line_items_table",
)

st.download_button(
    "Download as Excel",
    data=build_excel_export(display_df),
    file_name="variance_report.xlsx",
    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    help="Formatted .xlsx with a Data tab (full table) and a Commentary tab "
    "(flagged items with approved reviewer notes, confidence tier, and supporting evidence).",
)

st.subheader("Item detail")

# Approving a row rewrites that row's "reviewer_notes" cell, which changes
# the table's data on the very next rerun - and st.dataframe drops its row
# selection whenever the underlying data changes, even with an explicit key.
# That was the actual bug behind "Approve does nothing": the click handler
# ran fine, but the table's selection reset on the immediately-following
# rerun, so the whole Item Detail branch (including the toast and the
# Slack post) got skipped before it could show anything. Tracking the
# selected (category, month) in session_state - updated only when the table
# reports a fresh, non-empty selection - decouples "what to show" from the
# table's own selection widget, so it survives the data change from Approve.
selected_rows = event["selection"]["rows"] if event else []
if selected_rows:
    fresh_selection = display_df.iloc[selected_rows[0]]
    st.session_state.selected_item = (fresh_selection["category"], fresh_selection["month"])

if not st.session_state.selected_item:
    st.caption("Select a flagged row above to view its AI-drafted commentary.")
else:
    sel_category, sel_month = st.session_state.selected_item
    matches = display_df[(display_df["category"] == sel_category) & (display_df["month"] == sel_month)]

    if matches.empty:
        st.caption("Selected item is no longer in the data; select a row above again.")
    else:
        selected = matches.iloc[0]
        category, month = selected["category"], selected["month"]

        if selected["flagged"] != FLAGGED_LABEL:
            st.caption(
                f"{category} - {month} is within threshold; AI commentary is only generated for flagged rows."
            )
        else:
            commentary = get_commentary(category, month)

            if commentary is None:
                st.error(f"No variance data found for {category} - {month}; run calculate_variance.py to refresh it.")
            else:
                confidence = commentary.get("confidence", "low")
                badge_color = {"high": "#16a34a", "medium": "#d97706", "low": "#dc2626"}.get(confidence, "#6b7280")

                st.markdown(f"#### {category} — {month}")
                st.markdown(
                    f'<span style="background-color:{badge_color}; color:#ffffff; padding:2px 10px; '
                    f'border-radius:4px; font-weight:700; font-size:0.85rem;">{confidence.upper()} CONFIDENCE</span>',
                    unsafe_allow_html=True,
                )

                st.markdown("**Primary cause**")
                st.write(commentary.get("primary_cause", ""))

                st.markdown("**Supporting evidence**")
                for item in commentary.get("supporting_evidence", []):
                    st.markdown(f"- {item}")

                alternate_cause = commentary.get("alternate_cause")
                if alternate_cause:
                    st.markdown("**Alternate cause**")
                    st.write(alternate_cause)

                st.markdown("**Trend context**")
                st.write(commentary.get("trend_context", ""))

                edited_note = st.text_area(
                    "Reviewer notes (editable, pre-filled with the AI's primary cause)",
                    value=commentary.get("primary_cause", ""),
                    key=f"note_edit_{category}_{month}",
                )

                already_approved = (category, month) in st.session_state.reviewer_notes
                # A toast alone is transient and easy to miss, especially right
                # before the immediate st.rerun() below - so the approval also
                # needs a persistent, always-visible confirmation in the panel
                # itself, not just a message that can disappear unnoticed.
                if already_approved:
                    st.success("✅ Approved - this note is saved to the Reviewer notes column above.")

                button_label = "Re-approve with edited note" if already_approved else "Approve"
                if st.button(button_label, key=f"approve_{category}_{month}"):
                    st.session_state.reviewer_notes[(category, month)] = edited_note
                    posted = post_approval_to_slack(
                        category,
                        month,
                        variance_dollars=selected["variance_dollars"],
                        variance_pct=selected["variance_pct"],
                        confidence=confidence,
                        commentary_text=edited_note,
                    )
                    if posted:
                        st.toast(f"Posted approval for {category} - {month} to Slack.", icon="✅")
                    elif os.environ.get("SLACK_WEBHOOK_URL"):
                        st.toast(f"Approved, but the Slack post failed for {category} - {month}.", icon="⚠️")
                    st.rerun()
