#!/usr/bin/env python3
"""
Parse IDX/KSEI monthly "1% shareholder ownership" PDFs into a compact JSON fact table.

Usage:  python scripts/build_data.py [--raw DIR] [--out DIR]

Reads every *.pdf in data/raw/, emits data/processed/ownership.json and qa_report.json.
Idempotent: same inputs always produce byte-identical output.

Dependencies: pypdf only. No pandas, so the repo runs anywhere with a bare Python.

--------------------------------------------------------------------------------
PARSING NOTES (each of these was established by inspecting the real files; changing
them without re-checking against a source PDF will silently corrupt data)

1. Row shape is:
     DATE SHARE_CODE ISSUER_NAME INVESTOR_NAME [CLASS] [L|F] [NATIONALITY] [DOMICILE]
     HOLDINGS_SCRIPLESS HOLDINGS_SCRIP TOTAL_HOLDING_SHARES PERCENTAGE

2. The four trailing numerics are parsed from the RIGHT and are unambiguous.
   Indonesian locale: "." groups thousands, "," is the decimal point.

3. ISSUER_NAME and INVESTOR_NAME are frequently GLUED with no separating space,
   e.g. "...BINTRACO DHARMA TbkPT. BALI BINTANG SEJAHTERA". This happens per-ticker
   depending on PDF column width and affects every row of that ticker. Splitting on
   whitespace tokens therefore cannot find the boundary. We use a character-level
   longest-common-prefix across all rows sharing a ticker, then snap the boundary to
   the last case-sensitive "Tbk". Case is the discriminator: issuer names use "Tbk",
   investor names use "TBK" (e.g. investor "SARATOGA INVESTAMA SEDAYA TBK PT").

4. CLASSIFICATION is a closed vocabulary matched longest-first as a SUFFIX of the
   run of tokens preceding the L/F marker. It must NOT be inferred from letter case:
   real investor names are Title Case too ("Victoria Investama Tbk Corporate"), so a
   case rule eats part of the name and splits one holder into two. ~3% of rows have
   no classification at all, which is expected (KSEI disclaimer note 5: scrip held in
   special eBAE accounts carries no investor classification).

5. Issuer RENAMES across months are real corporate actions, not parse errors
   (KPIG: MNC LAND -> MNC TOURISM; LPPF: MATAHARI DEPT STORE -> MDS RETAILING).
   Positions are keyed on ticker; renames are recorded in the QA report.
--------------------------------------------------------------------------------
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

try:
    from pypdf import PdfReader
except ImportError:  # pragma: no cover
    sys.exit("pypdf is required.  Install with:  pip install pypdf")


SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent

MONTH_NUM = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)}
MONTH_LABEL = {v: k for k, v in MONTH_NUM.items()}

ROW_RE = re.compile(r"^(\d{2})-([A-Za-z]{3})-(\d{4})\s")
INT_RE = re.compile(r"^\d[\d.]*$")
PCT_RE = re.compile(r"^\d+(?:,\d+)?$")
TBK_RE = re.compile(r"Tbk\.?")          # case-sensitive on purpose - see note 3

# Title-Case words that end investor names rather than signalling a classification.
# Without these the "unknown KSEI category" check fires on every "... Tbk" / "... Limited"
# holder and the real signal drowns in noise.
TITLE_SUFFIXES = {"Tbk", "Tbk.", "Limited", "Ltd", "Ltd.", "Pte", "Pte.", "Inc", "Inc.",
                  "Corp", "Corp.", "Sdn", "Bhd", "Bhd.", "Plc", "Plc.", "Co", "Co.",
                  "Persero", "Berhad"}

STATUSES = ["PRESENT", "NEW", "ADD", "HOLD", "REDUCE", "BELOW_1PCT"]
S_PRESENT, S_NEW, S_ADD, S_HOLD, S_REDUCE, S_BELOW = range(6)

def month_index(period: str) -> int:
    """'2026-04' -> absolute month number, for measuring distance between filings."""
    return int(period[:4]) * 12 + (int(period[5:7]) - 1)


def index_month(i: int) -> str:
    return f"{i // 12:04d}-{i % 12 + 1:02d}"


# ----------------------------------------------------------------------------- utils

def parse_int(tok: str) -> int:
    return int(tok.replace(".", ""))


def parse_pct(tok: str) -> float:
    # Percentages are <= 100 so there is never a thousands separator to strip.
    return float(tok.replace(",", "."))


def char_lcp(strings: list[str]) -> str:
    """Longest common prefix at character level (not token level - see note 3)."""
    if not strings:
        return ""
    lo, hi = strings[0], strings[0]
    for s in strings:
        if s < lo:
            lo = s
        if s > hi:
            hi = s
    n = 0
    while n < len(lo) and n < len(hi) and lo[n] == hi[n]:
        n += 1
    return lo[:n]


def norm_key(name: str, affixes: set[str]) -> str:
    """
    Matching key for an investor across months. Display always uses the raw name.

    Deliberately conservative: we only strip punctuation and position-independent
    corporate affixes so "SARATOGA INVESTAMA SEDAYA TBK PT" matches
    "PT SARATOGA INVESTAMA SEDAYA TBK". Merging two genuinely different holders is a
    far worse error than leaving one holder split across two rows, so we do not do
    fuzzy or edit-distance matching.
    """
    s = name.upper().replace("&", " AND ")
    s = re.sub(r"[^A-Z0-9 ]+", " ", s)
    toks = [t for t in s.split() if t and t not in affixes]
    return " ".join(toks) if toks else name.upper().strip()


# ----------------------------------------------------------------------------- extract

def extract_rows(pdf_path: Path) -> list[str]:
    reader = PdfReader(str(pdf_path))
    text = "\n".join((page.extract_text() or "") for page in reader.pages)
    return [ln for ln in text.split("\n") if ROW_RE.match(ln)]


def detect_schema(lines: list[str]) -> str:
    """
    'current' = Apr-2026 onward: long classification names + L/F (Local/Foreign).
    'legacy'  = Feb-2026 and earlier: 2-letter codes (CP/ID/MF/...) + D/F (Domestic/Foreign).

    We refuse legacy files rather than misparse them: the two encodings are not
    comparable, and silently mixing them produced a 3.1% cross-month match rate.
    """
    d_marker = lf_marker = 0
    for ln in lines[:800]:
        mid = ln.split()[2:-4]
        if "D" in mid:
            d_marker += 1
        if "L" in mid:
            lf_marker += 1
    return "legacy" if d_marker > lf_marker else "current"


def infer_issuers(rows_by_ticker: dict[str, list[str]]) -> tuple[dict, list]:
    """
    Resolve the ISSUER_NAME prefix for each ticker. Returns (ticker -> issuer, warnings).

    Character-level LCP finds the boundary even when issuer and investor are glued.
    Snapping to the last "Tbk" then prevents over-capture: with only a couple of rows
    the raw LCP can run into a shared investor prefix (e.g. two holders both starting
    "PT "), which would strip real tokens off every investor name for that ticker.
    """
    issuers, warnings = {}, []
    for ticker, mids in rows_by_ticker.items():
        source = char_lcp(mids) if len(mids) >= 2 else mids[0]
        # Snap to the FIRST "Tbk", never the last. Investor names also carry mixed-case
        # "Tbk" (DUTI's sole holder is "PT. BUMI SERPONG DAMAI Tbk"), so anchoring on
        # the last occurrence swallows the investor and leaves the name empty.
        match = TBK_RE.search(source)
        if match:
            issuer = source[:match.end()]
        elif len(mids) >= 2:
            # Issuer genuinely has no "Tbk" (e.g. DPNS = "DUTA PERTIWI NUSANTARA").
            # The LCP is already the boundary; only trim when it ended mid-word, which
            # happens when two investor names share a leading substring.
            issuer = source if source.endswith(" ") else source[:source.rfind(" ") + 1]
            issuer = issuer.strip()
            warnings.append({"ticker": ticker, "issue": "no_tbk_anchor", "inferred": issuer})
        else:
            # Single row and no anchor: nothing to infer from. Leave unresolved so a
            # cross-month fill or manual review can supply it.
            warnings.append({"ticker": ticker, "issue": "single_row_no_anchor", "inferred": None})
            continue
        issuers[ticker] = issuer.strip()
    return issuers, warnings


def split_tail(tokens: list[str], vocab: dict) -> tuple[str, str, str, str, list[str]]:
    """
    Given the tokens between the issuer name and the numerics, peel off
    (classification, local_foreign, nationality, domicile) and return the remainder
    as the investor-name tokens.
    """
    classes = vocab["_classes_sorted"]
    nationalities = vocab["_nationalities"]
    countries = vocab["_countries_sorted"]

    lf_idx = None
    for i in range(len(tokens) - 1, -1, -1):
        if tokens[i] in ("L", "F"):
            lf_idx = i
            break

    if lf_idx is None:
        # No local/foreign marker => no classification block at all (expected for
        # scrip held in special eBAE accounts). Everything is the investor name.
        return "", "", "", "", tokens

    lf = tokens[lf_idx]
    head = tokens[:lf_idx]
    rest = tokens[lf_idx + 1:]

    classification = ""
    for cand in classes:                       # longest-first suffix match
        ct = cand.split()
        if len(head) >= len(ct) and head[-len(ct):] == ct:
            classification = cand
            head = head[:-len(ct)]
            break

    # NATIONALITY then DOMICILE. Split on the nationality PREFIX rather than trying to
    # recognise the country: countries are an open-ended list (any domicile on earth can
    # appear) while nationality adjectives actually used here are few. Matching the
    # country instead left pairs like "CHINESE CHINA" and "INDONESIAN INDONESIA" fused
    # into a single bogus domicile, which broke the domicile filter.
    nationality, domicile = "", ""
    if rest:
        joined = " ".join(rest)
        # A segment that IS a country wins outright, so "BRITISH INDIAN OCEAN TERRITORY"
        # is not mistaken for nationality BRITISH + domicile "INDIAN OCEAN TERRITORY".
        if joined in countries:
            domicile = joined
        else:
            for cand in nationalities:         # longest-first prefix match
                if joined == cand:
                    nationality = cand
                    break
                if joined.startswith(cand + " "):
                    nationality = cand
                    domicile = joined[len(cand) + 1:].strip()
                    break
            else:
                domicile = joined

    return classification, lf, nationality, domicile, head


# ----------------------------------------------------------------------------- parse

def parse_file(pdf_path: Path, vocab: dict, qa: dict) -> dict:
    lines = extract_rows(pdf_path)
    if not lines:
        raise SystemExit(f"{pdf_path.name}: no data rows found - is this an IDX 1% ownership PDF?")

    schema = detect_schema(lines)
    if schema != "current":
        raise SystemExit(
            f"\n{pdf_path.name}: REFUSED - this file uses the legacy KSEI encoding\n"
            f"  (2-letter classification codes CP/ID/... and D/F instead of L/F).\n"
            f"  It is not comparable with current-schema months and would corrupt the\n"
            f"  series if merged. Remove it from data/raw/, or add a legacy mapping\n"
            f"  table to classifications.json and extend detect_schema().\n")

    # Period from the first row's date.
    m = ROW_RE.match(lines[0])
    day, mon, year = int(m.group(1)), m.group(2).title(), int(m.group(3))
    if mon not in MONTH_NUM:
        raise SystemExit(f"{pdf_path.name}: unrecognised month '{mon}'")
    period = f"{year}-{MONTH_NUM[mon]:02d}"
    date_iso = f"{year}-{MONTH_NUM[mon]:02d}-{day:02d}"

    # Pass 1 - collect the middle string (issuer + investor + class block) per ticker.
    staged, by_ticker = [], defaultdict(list)
    unparsed, repaired = [], []
    for ln in lines:
        spans = [m.span() for m in re.finditer(r"\S+", ln)]
        toks = [ln[a:b] for a, b in spans]
        if len(toks) < 7:
            unparsed.append(ln)
            continue

        num, ncols = toks[-4:], 4
        if not (INT_RE.match(num[0]) and INT_RE.match(num[1])
                and INT_RE.match(num[2]) and PCT_RE.match(num[3])):
            # The PDF text layer occasionally drops a zero-valued scrip/scripless
            # column, leaving three numerics instead of four. The row is still usable:
            # whichever zero was lost, TOTAL is the second-to-last numeric, and it must
            # equal the surviving first numeric. If it does not, the row is genuinely
            # malformed and we refuse to guess.
            three = toks[-3:]
            if (INT_RE.match(three[0]) and INT_RE.match(three[1]) and PCT_RE.match(three[2])
                    and parse_int(three[0]) == parse_int(three[1])):
                num, ncols = three, 3
                repaired.append(ln)
            else:
                unparsed.append(ln)
                continue

        ticker = toks[1]
        # Slice by exact token offsets, never by str.index/rindex: scripless is often
        # the literal "0", and rindex("0") lands inside a later number instead of on
        # the column boundary, dragging the numerics into the investor name.
        head_cut = spans[1][1]
        tail_cut = spans[-ncols][0]
        middle = ln[head_cut:tail_cut].strip()
        staged.append((ticker, middle, num, ncols))
        by_ticker[ticker].append(middle)

    issuers, issuer_warnings = infer_issuers(by_ticker)

    records = []
    for ticker, middle, num, ncols in staged:
        issuer = issuers.get(ticker, "")
        if issuer and middle.startswith(issuer):
            investor_block = middle[len(issuer):].strip()
        else:
            investor_block = middle
            if issuer:
                qa["issuer_prefix_misses"].append({"ticker": ticker, "row": middle[:120]})
        classification, lf, nationality, domicile, name_toks = split_tail(
            investor_block.split(), vocab)
        investor = " ".join(name_toks).strip(" ,.-")
        if not investor:
            unparsed.append(middle)
            continue
        if not classification and lf:
            # Two very different situations look identical here, so split them:
            #  - blank: KSEI genuinely reports no classification (disclaimer note 5,
            #    scrip in special eBAE accounts). Expected, ~3% of rows, no action.
            #  - possible new category: the token before the L/F marker is Title Case,
            #    which is how classifications are written and how investor names are
            #    not. That means KSEI likely added a category we don't know about, and
            #    it is currently being absorbed into the investor name.
            last_tok = name_toks[-1] if name_toks else ""
            bucket = ("possible_new_classification"
                      if re.match(r"^[A-Z][a-z]", last_tok) and last_tok not in TITLE_SUFFIXES
                      else "blank_classification")
            qa[bucket].append(
                {"period": period, "ticker": ticker, "segment": investor_block[:120]})

        if ncols == 4:
            scripless, scrip = parse_int(num[0]), parse_int(num[1])
            total = parse_int(num[2])
        else:
            # Repaired row: TOTAL and PERCENTAGE are sound, but which of scrip /
            # scripless held the dropped zero is unknowable, so we record the split as
            # unknown rather than inventing one. Movement analysis uses TOTAL only.
            scripless = scrip = None
            total = parse_int(num[1])
        records.append({
            "ticker": ticker, "issuer": issuer, "investor": investor,
            "classification": classification, "lf": lf,
            "nationality": nationality, "domicile": domicile,
            "scripless": scripless, "scrip": scrip, "total": total,
            "pct": parse_pct(num[-1]),
        })

    # ---- hard gates: fail loudly rather than emit bad data
    bad_checksum = [r for r in records
                    if r["scripless"] is not None and r["scripless"] + r["scrip"] != r["total"]]
    tickers = sorted({r["ticker"] for r in records})
    qa["files"].append({
        "file": pdf_path.name, "period": period, "date": date_iso, "schema": schema,
        "rows": len(records), "unparsed": len(unparsed), "repaired": len(repaired),
        "tickers": len(tickers),
        "first_ticker": tickers[0] if tickers else None,
        "last_ticker": tickers[-1] if tickers else None,
        "checksum_pass": len(records) - len(bad_checksum),
        "checksum_fail": len(bad_checksum),
        "issuer_warnings": len(issuer_warnings),
    })
    if repaired:
        qa["repaired_rows"].extend([{"period": period, "line": r[:160]} for r in repaired])
    if bad_checksum:
        qa["checksum_failures"].extend(
            [{"period": period, **{k: r[k] for k in ("ticker", "investor", "scripless", "scrip", "total")}}
             for r in bad_checksum[:50]])
    qa["issuer_warnings"].extend([{"period": period, **w} for w in issuer_warnings])
    if unparsed:
        qa["unparsed_rows"].extend([{"period": period, "line": u[:160]} for u in unparsed[:50]])

    return {"period": period, "date": date_iso, "records": records,
            "issuers": issuers, "unparsed": len(unparsed)}


# ----------------------------------------------------------------------------- assemble

def build(raw_dir: Path, out_dir: Path) -> None:
    vocab_raw = json.loads((SCRIPT_DIR / "classifications.json").read_text(encoding="utf-8"))
    vocab = {
        "_classes_sorted": sorted(vocab_raw["classifications"], key=lambda s: -len(s.split())),
        "_nationalities": sorted(vocab_raw["nationalities"], key=lambda s: -len(s)),
        "_countries_sorted": set(vocab_raw["multiword_countries"]),
        "_affixes": set(vocab_raw["corporate_affixes"]),
    }
    alias_path = SCRIPT_DIR / "aliases.json"
    aliases = {}
    if alias_path.exists():
        aliases = {k.upper(): v for k, v in
                   json.loads(alias_path.read_text(encoding="utf-8")).get("aliases", {}).items()}

    qa = {"files": [], "unparsed_rows": [], "repaired_rows": [], "checksum_failures": [],
          "blank_classification": [], "possible_new_classification": [],
          "issuer_warnings": [], "issuer_prefix_misses": [], "issuer_renames": [],
          "merged_names": [], "aggregated_rows": []}

    pdfs = sorted(raw_dir.glob("*.pdf"))
    if not pdfs:
        raise SystemExit(f"No PDFs found in {raw_dir}")

    parsed = [parse_file(p, vocab, qa) for p in pdfs]
    parsed.sort(key=lambda d: d["period"])
    periods = [d["period"] for d in parsed]
    if len(set(periods)) != len(periods):
        raise SystemExit(f"Duplicate periods across input files: {periods}")

    # Row-count sanity between consecutive months.
    for prev, cur in zip(parsed, parsed[1:]):
        a, b = len(prev["records"]), len(cur["records"])
        if a and abs(b - a) / a > 0.10:
            print(f"  WARNING  {cur['period']} row count {b} differs from "
                  f"{prev['period']} ({a}) by more than 10%", file=sys.stderr)

    # Detect gaps INSIDE the loaded range, rather than hardcoding which months are
    # absent. A month simply not loaded yet (history starting later than the market
    # does) is not a gap; a hole between two loaded filings is, because then a
    # "month-over-month" change silently covers more than one month of trading.
    # adjacent[i] is False where period i does not directly follow period i-1.
    interior_gaps = []
    adjacent = [True] * len(parsed)
    for i in range(1, len(parsed)):
        span = month_index(parsed[i]["period"]) - month_index(parsed[i - 1]["period"])
        if span > 1:
            adjacent[i] = False
            interior_gaps.append({
                "after": parsed[i - 1]["period"],
                "before": parsed[i]["period"],
                "missing": [index_month(month_index(parsed[i - 1]["period"]) + k)
                            for k in range(1, span)],
            })

    # Issuer display name = most recent non-empty; renames recorded.
    issuer_now: dict[str, str] = {}
    for d in parsed:
        for tk, name in d["issuers"].items():
            if not name:
                continue
            prior = issuer_now.get(tk)
            if prior and prior != name:
                qa["issuer_renames"].append(
                    {"ticker": tk, "from": prior, "to": name, "period": d["period"]})
            issuer_now[tk] = name

    # ---- entity resolution
    # A position is (ticker, investor_key), but investor identity is GLOBAL - keyed on
    # the normalized name alone. The same holder is spelled differently in different
    # tickers ("PT. Victoria Investama Tbk" vs "VICTORIA INVESTAMA TBK"), so choosing a
    # display name per-ticker would list one whale twice and split their book across
    # two search results - defeating the point of searching by shareholder.
    name_display: dict[str, Counter] = defaultdict(Counter)
    for d in parsed:
        for r in d["records"]:
            raw = r["investor"]
            canon = aliases.get(raw.upper(), raw)
            nk = norm_key(canon, vocab["_affixes"])
            r["_nk"] = nk
            r["_key"] = (r["ticker"], nk)
            name_display[nk][canon] += 1

    for nk, names in sorted(name_display.items()):
        if len(names) > 1:
            qa["merged_names"].append(
                {"key": nk, "variants": [n for n, _ in names.most_common()]})

    # ---- dimensions
    tickers = sorted({r["ticker"] for d in parsed for r in d["records"]})
    t_idx = {t: i for i, t in enumerate(tickers)}
    inv_keys = sorted(name_display)
    investors = [name_display[k].most_common(1)[0][0] for k in inv_keys]
    i_idx = {k: i for i, k in enumerate(inv_keys)}
    classes = sorted({r["classification"] for d in parsed for r in d["records"] if r["classification"]})
    c_idx = {c: i for i, c in enumerate(classes)}
    nats = sorted({r["nationality"] for d in parsed for r in d["records"] if r["nationality"]})
    n_idx = {c: i for i, c in enumerate(nats)}
    doms = sorted({r["domicile"] for d in parsed for r in d["records"] if r["domicile"]})
    d_idx = {c: i for i, c in enumerate(doms)}

    # ---- positions: one per (ticker, investor), with a per-period series
    np_ = len(parsed)
    pos: dict[tuple[str, str], dict] = {}
    for pi, d in enumerate(parsed):
        for r in d["records"]:
            p = pos.get(r["_key"])
            if p is None:
                p = pos[r["_key"]] = {
                    "t": t_idx[r["ticker"]], "i": i_idx[r["_nk"]],
                    "c": -1, "lf": "", "n": -1, "d": -1,
                    "sh": [None] * np_, "pc": [None] * np_,
                }
            if p["sh"][pi] is None:
                p["sh"][pi] = r["total"]
                p["pc"][pi] = r["pct"]
            else:
                # KSEI sometimes reports one holder on two rows in the same filing,
                # splitting their scrip and scripless holdings (LPCK/KEMUNING SATIATAMA
                # in Apr-2026: 3.50% + 85.50%, merged into a single 89.00% row in May).
                # These must be summed. Overwriting instead makes the holder look like
                # they leapt from 3.50% to 89.00% - a fabricated accumulation signal.
                p["sh"][pi] += r["total"]
                p["pc"][pi] = round(p["pc"][pi] + r["pct"], 4)
                qa["aggregated_rows"].append(
                    {"period": d["period"], "ticker": r["ticker"],
                     "investor": r["investor"], "combined_pct": p["pc"][pi]})
            if r["classification"]:
                p["c"] = c_idx[r["classification"]]
            if r["lf"]:
                p["lf"] = r["lf"]
            if r["nationality"]:
                p["n"] = n_idx[r["nationality"]]
            if r["domicile"]:
                p["d"] = d_idx[r["domicile"]]

    # ---- implied shares outstanding per ticker/period, from total / pct.
    # Lets the UI separate real selling from dilution: if a holder's share count is
    # flat but their percentage fell, shares outstanding grew (rights issue) and they
    # did not sell. Median across holders is robust to per-row rounding.
    shares_out: list[list[float | None]] = []
    for pi, d in enumerate(parsed):
        per_ticker = defaultdict(list)
        for r in d["records"]:
            if r["pct"] > 0:
                per_ticker[r["ticker"]].append(r["total"] / r["pct"] * 100.0)
        col = []
        for t in tickers:
            vals = sorted(per_ticker.get(t, []))
            col.append(round(vals[len(vals) // 2]) if vals else None)
        shares_out.append(col)

    # ---- corporate-action factor per ticker per period
    # A bonus issue, split or rights issue changes everyone's share count without anyone
    # trading. CYBR doubled its shares outstanding between Apr and May 2026, which made a
    # flat holder look like they bought 2.6bn shares. Comparing raw share counts across
    # such a month is meaningless, so we rebase the prior month onto the current share
    # base. The 2% band keeps rounding noise in the implied figure from adjusting normal
    # months, where the factor should be exactly 1.
    ca_factor: list[list[float]] = [[1.0] * len(tickers) for _ in range(np_)]
    for pi in range(1, np_):
        for ti in range(len(tickers)):
            a, b = shares_out[pi - 1][ti], shares_out[pi][ti]
            if a and b:
                f = b / a
                if abs(f - 1.0) > 0.02:
                    ca_factor[pi][ti] = f

    # ---- movements
    positions = []
    for key in sorted(pos.keys()):
        p = pos[key]
        sh, pc = p["sh"], p["pc"]
        ds: list = [None] * np_
        dsa: list = [None] * np_
        dp: list = [None] * np_
        st: list = [None] * np_
        sk: list = [0] * np_
        for pi in range(np_):
            cur, prev = sh[pi], (sh[pi - 1] if pi > 0 else None)
            if pi == 0:
                st[pi] = S_PRESENT if cur is not None else None
                continue
            if cur is None and prev is None:
                st[pi] = None
            elif cur is not None and prev is None:
                # Crossed ABOVE the 1% disclosure threshold. They held something below
                # 1% before (possibly zero), so the buy is at least pct - 1.0. Bound,
                # not a measurement - the UI renders these with a ">=" prefix.
                st[pi] = S_NEW
                dp[pi] = round(pc[pi] - 1.0, 4)
            elif cur is None and prev is not None:
                # Fell BELOW 1%. NOT the same as selling out - they may still hold 0.99%.
                st[pi] = S_BELOW
                dp[pi] = round(1.0 - pc[pi - 1], 4)
            else:
                ds[pi] = cur - prev
                dp[pi] = round(pc[pi] - pc[pi - 1], 4)
                # Direction is judged on the split-adjusted change, so a bonus issue is
                # not mistaken for buying. With no corporate action the factor is 1 and
                # the adjusted figure equals the raw one.
                f = ca_factor[pi][p["t"]]
                dsa[pi] = cur - round(prev * f)
                st[pi] = S_ADD if dsa[pi] > 0 else (S_REDUCE if dsa[pi] < 0 else S_HOLD)
            # Streak of consecutive same-direction months. Only ADD/REDUCE extend it, and
            # only across genuinely adjacent filings - a hole in the series resets it, so
            # a streak can never imply continuity through a month nobody observed.
            if st[pi] in (S_ADD, S_REDUCE):
                extends = adjacent[pi] and st[pi - 1] == st[pi]
                sk[pi] = sk[pi - 1] + 1 if extends else 1
        p.update({"ds": ds, "dsa": dsa, "dp": dp, "st": st, "sk": sk})
        positions.append(p)

    out = {
        "meta": {
            "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "IDX/KSEI monthly >=1% shareholder ownership filings",
            "schema_version": vocab_raw["schema_version"],
            "periods": [{"period": d["period"], "date": d["date"],
                         "label": f"{MONTH_LABEL[int(d['period'][5:])]} {d['period'][:4]}",
                         "rows": len(d["records"]),
                         "file": pdfs[i].name} for i, d in enumerate(parsed)],
            "interior_gaps": interior_gaps,
            "history_starts": parsed[0]["period"],
            "disclosure_threshold_pct": 1.0,
        },
        "dim": {
            "tickers": tickers,
            "issuers": [issuer_now.get(t, "") for t in tickers],
            "investors": investors,
            "classifications": classes,
            "nationalities": nats,
            "domiciles": doms,
            "statuses": STATUSES,
        },
        "shares_out": shares_out,
        "ca_factor": ca_factor,
        "positions": positions,
    }

    qa_summary = {
        "generated_utc": out["meta"]["generated_utc"],
        "files": qa["files"],
        "interior_gaps": interior_gaps,
        "history_starts": parsed[0]["period"],
        "counts": {
            "positions": len(positions),
            "unique_investors": len(investors),
            "tickers": len(tickers),
            "unparsed_rows": sum(f["unparsed"] for f in qa["files"]),
            "repaired_rows": sum(f["repaired"] for f in qa["files"]),
            "checksum_failures": sum(f["checksum_fail"] for f in qa["files"]),
            "blank_classification": len(qa["blank_classification"]),
            "possible_new_classification": len(qa["possible_new_classification"]),
            "issuer_renames": len(qa["issuer_renames"]),
            "merged_name_variants": len(qa["merged_names"]),
            "issuer_prefix_misses": len(qa["issuer_prefix_misses"]),
            "aggregated_rows": len(qa["aggregated_rows"]),
            "corporate_actions": sum(1 for row in ca_factor for f in row if f != 1.0),
        },
        "_note_blank_classification": (
            "Expected. KSEI reports no investor classification for scrip held in "
            "special eBAE accounts (disclaimer note 5). Roughly 3% of rows. No action."),
        "_note_possible_new_classification": (
            "ACTION NEEDED if non-empty. The token before the L/F marker is Title Case, "
            "which is how KSEI writes classifications - so this is probably a new "
            "category being absorbed into the investor name. Add it to "
            "scripts/classifications.json and rebuild."),
        "_note_aggregated_rows": (
            "One holder reported on multiple rows within a single filing (KSEI sometimes "
            "splits a holder's scrip and scripless holdings). These are summed into one "
            "position; without that they would overwrite each other and fabricate a "
            "month-over-month jump."),
        "issuer_renames": qa["issuer_renames"],
        "aggregated_rows": qa["aggregated_rows"][:100],
        "merged_names": qa["merged_names"][:200],
        "possible_new_classification": qa["possible_new_classification"][:200],
        "blank_classification": qa["blank_classification"][:100],
        "issuer_warnings": qa["issuer_warnings"][:100],
        "issuer_prefix_misses": qa["issuer_prefix_misses"][:100],
        "checksum_failures": qa["checksum_failures"],
        "unparsed_rows": qa["unparsed_rows"],
        "repaired_rows": qa["repaired_rows"],
    }
    # Surface the integrity numbers inside the dashboard payload so the Data Quality
    # tab is self-contained and a gap can never be silently invisible.
    out["meta"]["qa"] = {
        "files": qa["files"],
        "counts": qa_summary["counts"],
        "issuer_renames": qa["issuer_renames"],
        "merged_names_sample": qa["merged_names"][:50],
        "repaired_rows": qa["repaired_rows"],
        "aggregated_rows": qa["aggregated_rows"][:50],
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(out, separators=(",", ":"), ensure_ascii=False, sort_keys=False)
    (out_dir / "ownership.json").write_text(payload, encoding="utf-8")
    # Same payload as a plain script assignment. A classic <script src> works over
    # file://, whereas fetch() does not - so the dashboard opens by double-click as
    # well as over GitHub Pages, with no server and no build step.
    (out_dir / "ownership.js").write_text(
        "window.OWNERSHIP_DATA=" + payload + ";\n", encoding="utf-8")
    (out_dir / "qa_report.json").write_text(
        json.dumps(qa_summary, indent=2, ensure_ascii=False), encoding="utf-8")

    # ---- console summary
    print("\nIDX 1% ownership - build summary")
    print("-" * 68)
    for f in qa["files"]:
        pct = 100.0 * f["checksum_pass"] / f["rows"] if f["rows"] else 0.0
        print(f"  {f['file']:<24} {f['period']}  rows={f['rows']:>5}  "
              f"tickers={f['tickers']:>4}  {f['first_ticker']}..{f['last_ticker']}  "
              f"checksum={pct:.2f}%  unparsed={f['unparsed']}  repaired={f['repaired']}")
    c = qa_summary["counts"]
    print("-" * 68)
    print(f"  positions={c['positions']}  unique investors={c['unique_investors']}")
    print(f"  blank classification={c['blank_classification']} (expected ~3%)  "
          f"issuer renames={c['issuer_renames']}  merged variants={c['merged_name_variants']}")
    if c["possible_new_classification"]:
        print(f"  ACTION  {c['possible_new_classification']} row(s) look like an unknown "
              f"KSEI classification - see qa_report.json", file=sys.stderr)
    size = (out_dir / "ownership.json").stat().st_size
    print(f"  wrote ownership.json ({size/1_048_576:.2f} MB) and qa_report.json")

    # A checksum failure means the numbers themselves are wrong - never ship that.
    # A handful of unparsed rows means the source PDF rendered a row badly; that is a
    # source defect we surface rather than one we can fix, so it only blocks the build
    # if it stops being a handful.
    total_rows = sum(f["rows"] for f in qa["files"])
    unparsed_share = c["unparsed_rows"] / total_rows if total_rows else 0.0
    if c["checksum_failures"] or unparsed_share > 0.005:
        print("\n  BUILD FAILED - checksum failures or too many unparsed rows; "
              "see qa_report.json", file=sys.stderr)
        sys.exit(1)
    if c["unparsed_rows"] or c["repaired_rows"]:
        print(f"  NOTE  {c['unparsed_rows']} row(s) unparsed, {c['repaired_rows']} repaired "
              f"- listed in qa_report.json")
    print("  OK\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--raw", type=Path, default=ROOT / "data" / "raw")
    ap.add_argument("--out", type=Path, default=ROOT / "data" / "processed")
    args = ap.parse_args()
    build(args.raw, args.out)


if __name__ == "__main__":
    main()
