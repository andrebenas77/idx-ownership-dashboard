# IDX 1% Shareholder Ownership Dashboard

Turns IDX/KSEI's monthly "shareholders holding ≥1%" PDFs into a searchable dashboard:
filter by **shareholder** to see a whale's whole book across every listed company, filter
by **company** to see its full 1% register, and screen for **accumulation vs distribution**
month over month.

Currently loaded: **Apr 2026** and **May 2026** — ~7,170 disclosed positions per month
across 956 companies.

---

## Monthly update (the whole workflow)

```bash
# 1. Put the new filing in data/raw/  (keep IDX's original filename)
#    e.g. data/raw/Jun-26-1% Own.pdf

# 2. Rebuild
python scripts/build_data.py

# 3. Read the summary it prints. Then commit.
git add -A && git commit -m "Add Jun 2026 ownership data" && git push
```

That is the entire process. The pipeline is idempotent — rerunning it on the same inputs
produces identical output — so it is safe to run repeatedly.

### What a good build looks like

```
  Apr-26-1% Own.pdf        2026-04  rows= 7172  tickers= 956  AADI..ZYRX  checksum=100.00%  unparsed=0  repaired=1
  May-26-1% Own.pdf        2026-05  rows= 7161  tickers= 956  AADI..ZYRX  checksum=100.00%  unparsed=0  repaired=0
  positions=7414  unique investors=5221
  OK
```

Check three things: **checksum is 100%**, **unparsed is 0**, and coverage runs
**AADI..ZYRX** (the alphabetical ends of the market — proves no pages were dropped).

The build **fails loudly** on checksum errors, and warns on anything else. It will not
silently emit bad data.

### Things it will tell you about

| Message | Meaning | Action |
|---|---|---|
| `REFUSED - legacy KSEI encoding` | Pre-Mar-2026 file using `CP`/`ID` + `D`/`F` codes | Remove it, or see *Backfilling older months* |
| `ACTION - n row(s) look like an unknown KSEI classification` | KSEI may have added an investor category | Open `qa_report.json` → `possible_new_classification`; if it's a real category, add it to `scripts/classifications.json` and rebuild |
| `n row(s) unparsed` | The source PDF rendered a row badly | Listed in `qa_report.json`; a handful is tolerable, a spike is not |
| `n repaired` | PDF text layer dropped a zero-valued column | Total and stake are sound; the scrip/scripless split is recorded as unknown |

---

## Reading the dashboard

Open `index.html`. It works by double-click (no server) and on GitHub Pages.

**Shareholders** — the landing tab. Search a name, get that holder's entire book: every
company they hold ≥1% of, with month-over-month change in shares and stake.

**Companies** — pick a ticker, see its full 1% register, plus how much of the register is
*not* visible (holders under 1% plus free float).

**Accumulation / Distribution** — ranked screener. Filter by size, classification,
local/foreign. `Streak` counts consecutive months moving the same direction.

**Data Quality** — every integrity number behind the data, and any gaps.

### Three things that will mislead you if you don't know them

**1. Disappearing ≠ selling out.** The filing only lists holders at or above 1%. A holder
who vanishes has fallen *below the 1% disclosure threshold* — they may still hold 0.99%.
The dashboard labels this `Below 1%`, never "exited", and shows the change as `≥` a bound
(the provable minimum move) rather than a measurement. Same in reverse for `New ≥1%`.

**2. Δ shares is split-adjusted.** A bonus issue or split changes everyone's share count
without anyone trading. CYBR doubled its shares outstanding between Apr and May 2026,
which would have shown a flat holder as buying 2.6bn shares. Where a corporate action is
detected the prior month is rebased onto the current share base and the figure is marked
`adj ×n`. Ranking uses the adjusted number.

**3. A streak never spans a gap.** Gaps are detected from the loaded filings themselves,
not hardcoded — if two adjacent months in the series are more than one month apart, the
dashboard says so and no streak carries across the boundary.

---

## History and gaps

History currently starts **April 2026**. That is not a gap — it is just where the loaded
data begins. Drop earlier filings into `data/raw/` and rebuild to extend it backwards.

A *gap* means a hole between two loaded months, and the build detects those automatically:
load Feb and Apr without March and the dashboard will flag `2026-03` as missing, because a
Feb→Apr change covers two months of trading and is not comparable with a true
month-over-month move. With Apr and May loaded there is no gap — they are consecutive.

**March 2026 is not loaded, by choice.** The copy on hand is truncated (no `%%EOF`, no
`startxref`, and none of its 402 recoverable content streams hold table data), so it is
unreadable rather than mis-parsed. Nothing depends on it: Apr→May is a clean consecutive
pair. If you ever want the extra history, re-download it from IDX, drop it in `data/raw/`,
and rerun — it backfills and the streak logic extends on its own.

**February 2026 is excluded by choice.** KSEI changed its encoding between Feb and Apr
2026: Feb uses two-letter codes (`CP`, `ID`) with `D`/`F` for Domestic/Foreign, while Apr
onward uses full names (`Corporate`, `Individual`) with `L`/`F` for Local/Foreign. Merging
them naively matches only 3.1% of holders. The loader detects and **refuses** legacy files
rather than misparse them.

### Backfilling older months

To ingest Feb-2026 or earlier, add a legacy code mapping (`CP`→`Corporate`, `ID`→
`Individual`, `MF`→`Mutual Funds`, `IB`→`Financial Institutional`, `IS`→`Insurance`,
`SC`→`Securities Company`, `PF`→`Pension Funds`, `D`→`L`) to `scripts/classifications.json`
and extend `detect_schema()` in `scripts/build_data.py` to normalise rather than refuse.
It is a mapping table, not a rewrite.

---

## Publishing

**GitHub Pages** — push the repo, then Settings → Pages → deploy from branch, root.
`index.html` and `data/processed/` are all it needs.

**Streamlit** — `streamlit_app.py` reads the same `data/processed/ownership.json`, so
there is no second data model to maintain. Point share.streamlit.io at the repo.

```bash
pip install -r requirements.txt
streamlit run streamlit_app.py
```

---

## Repo layout

```
data/raw/                 IDX source PDFs — drop new months here
data/processed/
  ownership.json          fact table (Streamlit / any consumer)
  ownership.js            same payload for the browser; works over file://
  qa_report.json          full integrity report
scripts/
  build_data.py           the whole pipeline; stdlib + pypdf only
  classifications.json    frozen KSEI vocabularies (classification, nationality, country)
  aliases.json            manual shareholder-name overrides
index.html                the dashboard, single file, no external dependencies
streamlit_app.py          same data, Streamlit surface
```

### Why the parser looks the way it does

Four things in these PDFs are easy to get wrong, and each one silently corrupts data
rather than raising an error. They are documented at the top of `scripts/build_data.py`;
the short version:

- **Issuer and investor names are often glued together** with no space
  (`...BINTRACO DHARMA TbkPT. BALI BINTANG SEJAHTERA`), so the boundary cannot be found by
  splitting on whitespace.
- **Classification is a closed vocabulary matched as a suffix**, never inferred from
  letter case — real investor names are Title Case too (`Victoria Investama Tbk`).
- **One holder can occupy two rows** in a single filing (scrip and scripless reported
  separately). They must be summed, not overwritten.
- **`scripless + scrip = total`** on every row. This arithmetic identity is the checksum
  that proves the columns are aligned, and it is enforced on every build.

Shareholder-name matching normalises punctuation, casing and corporate affixes (`PT`,
`TBK`, `LTD`…) so `SARATOGA INVESTAMA SEDAYA TBK PT` and `PT SARATOGA INVESTAMA SEDAYA TBK`
resolve to one holder. It is deliberately conservative — no fuzzy matching — because
merging two genuinely different holders is a worse error than leaving one split. Every
merge is listed in `qa_report.json`; override anything it gets wrong in `scripts/aliases.json`.
