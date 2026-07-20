#!/usr/bin/env python3
"""
Streamlit surface over the same data/processed/ownership.json the HTML dashboard uses.

    pip install -r requirements.txt
    streamlit run streamlit_app.py

There is deliberately no parsing here - ownership.json is the single source of truth, so
the two front ends can never disagree. Regenerate it with: python scripts/build_data.py
"""

from __future__ import annotations

import json
from pathlib import Path

import streamlit as st

DATA = Path(__file__).resolve().parent / "data" / "processed" / "ownership.json"

S_PRESENT, S_NEW, S_ADD, S_HOLD, S_REDUCE, S_BELOW = range(6)
STATUS_LABEL = {S_PRESENT: "Present", S_NEW: "New ≥1%", S_ADD: "Added",
                S_HOLD: "Unchanged", S_REDUCE: "Reduced", S_BELOW: "Below 1%"}


@st.cache_data
def load():
    if not DATA.exists():
        return None
    return json.loads(DATA.read_text(encoding="utf-8"))


def fmt_delta_pp(dp, status):
    if dp is None:
        return "—"
    # NEW and BELOW_1PCT are bounds, not measurements: the filing only covers holders at
    # or above 1%, so the unseen side of the move is unknown.
    prefix = "≥ " if status in (S_NEW, S_BELOW) else ""
    return f"{prefix}{dp:+.2f} pp"


d = load()
st.set_page_config(page_title="IDX 1% Shareholder Ownership", layout="wide")

if d is None:
    st.error("data/processed/ownership.json not found. Run: python scripts/build_data.py")
    st.stop()

dim, positions, periods = d["dim"], d["positions"], d["meta"]["periods"]
labels = [p["label"] for p in periods]

st.title("IDX 1% Shareholder Ownership")
st.caption(f"{labels[0]} – {labels[-1]} · {len(dim['tickers'])} companies · "
           f"{len(dim['investors']):,} shareholders · built {d['meta']['generated_utc']}")

# Only a hole BETWEEN loaded filings is a problem; history starting later than the market
# does is not, and warning about it would devalue the warning that matters.
for gap in d["meta"].get("interior_gaps", []):
    st.warning(f"**Gap in the series** — {', '.join(gap['missing'])} missing between "
               f"{gap['after']} and {gap['before']}. A change across that span covers more "
               f"than one month of trading. Nothing is interpolated and no streak carries "
               f"across the gap.")

pi = st.sidebar.selectbox("Month", range(len(labels)),
                          format_func=lambda i: labels[i], index=len(labels) - 1)
tab_holder, tab_company, tab_screen = st.tabs(
    ["Shareholders", "Companies", "Accumulation / Distribution"])


def ca_factor(t, period_i):
    rows = d.get("ca_factor")
    return rows[period_i][t] if rows else 1.0


def adj_delta(p, period_i):
    """Split-adjusted change in shares; equals the raw change when no corporate action."""
    v = p["dsa"][period_i]
    return v if v is not None else p["ds"][period_i]


# --------------------------------------------------------------- shareholders
with tab_holder:
    q = st.text_input("Search shareholder", placeholder="e.g. SARATOGA, VICTORIA…").strip().upper()
    if len(q) < 2:
        st.info("Type at least two characters.")
    else:
        hits = [i for i, n in enumerate(dim["investors"]) if q in n.upper()]
        hits.sort(key=lambda i: (dim["investors"][i].upper().find(q), dim["investors"][i]))
        if not hits:
            st.info("No match.")
        else:
            who = st.selectbox("Match", hits[:60], format_func=lambda i: dim["investors"][i])
            rows = []
            for p in positions:
                if p["i"] != who:
                    continue
                if p["sh"][pi] is None and p["st"][pi] != S_BELOW:
                    continue
                rows.append({
                    "Ticker": dim["tickers"][p["t"]],
                    "Company": dim["issuers"][p["t"]],
                    labels[pi - 1] if pi else labels[pi]: p["sh"][pi - 1] if pi else None,
                    labels[pi]: p["sh"][pi],
                    "Δ shares (adj)": adj_delta(p, pi),
                    "Δ stake": fmt_delta_pp(p["dp"][pi], p["st"][pi]),
                    "Stake %": p["pc"][pi],
                    "Streak": p["sk"][pi] or None,
                    "Status": STATUS_LABEL.get(p["st"][pi], "—"),
                })
            st.caption(f"{len(rows)} positions held at ≥1%")
            st.dataframe(rows, use_container_width=True, hide_index=True)

# --------------------------------------------------------------- companies
with tab_company:
    ti = st.selectbox("Company", range(len(dim["tickers"])),
                      format_func=lambda i: f"{dim['tickers'][i]} · {dim['issuers'][i]}")
    f = ca_factor(ti, pi)
    if f != 1.0:
        st.warning(f"Shares outstanding changed by ×{f:.2f} this month (split, bonus or "
                   f"rights issue). Δ shares below is split-adjusted; raw share counts "
                   f"are not comparable across this month.")
    rows, disclosed = [], 0.0
    for p in positions:
        if p["t"] != ti:
            continue
        if p["sh"][pi] is None and p["st"][pi] != S_BELOW:
            continue
        disclosed += p["pc"][pi] or 0
        rows.append({
            "Shareholder": dim["investors"][p["i"]],
            "Classification": dim["classifications"][p["c"]] if p["c"] >= 0 else "—",
            "L/F": {"L": "Local", "F": "Foreign"}.get(p["lf"], "—"),
            "Domicile": dim["domiciles"][p["d"]] if p["d"] >= 0 else "—",
            labels[pi]: p["sh"][pi],
            "Δ shares (adj)": adj_delta(p, pi),
            "Δ stake": fmt_delta_pp(p["dp"][pi], p["st"][pi]),
            "Stake %": p["pc"][pi],
            "Status": STATUS_LABEL.get(p["st"][pi], "—"),
        })
    rows.sort(key=lambda r: r["Stake %"] or 0, reverse=True)
    c1, c2 = st.columns(2)
    c1.metric("Disclosed ≥1%", f"{disclosed:.2f}%")
    c2.metric("Not disclosed", f"{100 - disclosed:.2f}%", help="Holders under 1% + free float")
    st.dataframe(rows, use_container_width=True, hide_index=True)

# --------------------------------------------------------------- screener
with tab_screen:
    if pi == 0:
        st.info(f"{labels[0]} is the earliest month loaded — nothing to compare against.")
    else:
        direction = st.radio("Direction", ["Accumulation", "Distribution"], horizontal=True)
        acc = direction == "Accumulation"
        c1, c2, c3 = st.columns(3)
        min_sh = c1.number_input("Min Δ shares", min_value=0, value=0, step=100_000)
        min_pp = c2.number_input("Min Δ stake (pp)", min_value=0.0, value=0.10, step=0.05)
        min_st = c3.number_input("Min stake (%)", min_value=0.0, value=0.0, step=0.5)

        rows = []
        for p in positions:
            stt = p["st"][pi]
            if acc and stt not in (S_ADD, S_NEW):
                continue
            if not acc and stt not in (S_REDUCE, S_BELOW):
                continue
            ds, dp = adj_delta(p, pi), p["dp"][pi]
            stake = p["pc"][pi] if p["pc"][pi] is not None else (p["pc"][pi - 1] or 0)
            if min_st and stake < min_st:
                continue
            if min_sh and (ds is None or abs(ds) < min_sh):
                continue
            if min_pp and (dp is None or abs(dp) < min_pp):
                continue
            rows.append({
                "Shareholder": dim["investors"][p["i"]],
                "Ticker": dim["tickers"][p["t"]],
                "Company": dim["issuers"][p["t"]],
                "Classification": dim["classifications"][p["c"]] if p["c"] >= 0 else "—",
                "L/F": {"L": "Local", "F": "Foreign"}.get(p["lf"], "—"),
                "Δ shares (adj)": ds,
                "Δ stake": fmt_delta_pp(dp, stt),
                "Prev stake %": p["pc"][pi - 1],
                "Stake %": p["pc"][pi],
                "Streak": p["sk"][pi] or None,
                "Status": STATUS_LABEL.get(stt, "—"),
            })
        rows.sort(key=lambda r: abs(r["Δ shares (adj)"] or 0), reverse=True)
        st.caption(f"{len(rows):,} {direction.lower()} positions in {labels[pi]} "
                   f"vs {labels[pi-1]}")
        st.dataframe(rows[:300], use_container_width=True, hide_index=True)

st.caption(
    "Holders below 1% are not disclosed, so a position that disappears has fallen below "
    "the 1% threshold — not necessarily sold out. Those moves are shown as '≥' a bound. "
    "Δ shares is split-adjusted where a corporate action was detected."
)
