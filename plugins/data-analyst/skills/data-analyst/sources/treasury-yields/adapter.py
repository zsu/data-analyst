"""treasury-yields adapter: the archive CSVs that hold the requested years, stacked into one tidy table per request.

home.treasury.gov serves each interest-rate feed as static CSV archive files (verified 2026-12-02; the old
daily-treasury-rates.csv/<year>/all and pages/xml URLs now answer HTTP 404):
  https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rate-archives/<file>
where <file> is "<archive>-<year>.csv" for each year from 2024 (the current year grows daily) and
"<archive>-<first>-<last>.csv" for earlier years, in decade blocks cut at the feed's first year and at 2023
(par-yield-curve-rates-1990-1999.csv, ...-2020-2023.csv; bill-rates-2002-2009.csv). The site's manifest
(https://home.treasury.gov/api/rates/manifest.json) lists them. Each file has a "Date" column: MM/DD/YYYY and
newest first in the yearly files; oldest first in the decade files, some with M/D/YY dates (1990-1999,
2000-2009 and 2010-2019 par and bill files) and the 2020-2023 files with lower-case headers. This adapter
  - fetches each archive file that holds a year from start_year to end_year (default: the current year) once,
    and keeps only the rows of the requested years,
  - writes `date` as YYYY-MM-DD (the published date converted; nothing else is changed) and keeps every
    maturity column with the current published header ("1 Mo", "1.5 Month", "10 Yr", "4 WEEKS BANK DISCOUNT" ...),
  - stacks the years oldest first; maturities a year did not publish (2 Mo before Oct 2018, 30 Yr from Feb
    2002 to Feb 2006, 4 Mo before Oct 2022, 1.5 Month before 2025) are empty cells; a published 0.00 is a real
    value and is kept as published.
"""
from __future__ import annotations

import csv
import io
import os
import sys
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scripts"))
from core import generic_rest as gr  # noqa: E402
from core import packfiles  # noqa: E402
from core.http import DataError  # noqa: E402

SPEC_ONLY = ("start_year", "end_year", "year")
YEARLY_FROM = 2024          # one archive file per year from here on; earlier years sit in decade files


def archive_file(ep: dict, year: int) -> str:
    """The archive file name that holds `year` of this feed."""
    base = ep.get("archive") or ""
    if year >= YEARLY_FROM:
        return f"{base}-{year}.csv"
    first = max(year - year % 10, int(ep.get("first_year") or 0))
    last = min(year - year % 10 + 9, YEARLY_FROM - 1)
    return f"{base}-{first}-{last}.csv"


def _files(ep: dict, years: list[int]) -> list[tuple[str, list[int]]]:
    """[(file, the requested years it holds)] in year order, each file once."""
    out: dict[str, list[int]] = {}
    for y in years:
        out.setdefault(archive_file(ep, y), []).append(y)
    return list(out.items())


def _years(req: dict, ep: dict) -> list[int]:
    p = req.get("params") or {}
    this = date.today().year
    if p.get("year") not in (None, ""):
        y0 = y1 = int(p["year"])
    else:
        y0 = int(p.get("start_year") or this)
        y1 = int(p.get("end_year") or (this if p.get("start_year") else y0))
    return list(range(y0, y1 + 1))


def _iso(v: str) -> str:
    """MM/DD/YYYY (or M/D/YY, as some archive files before 2020 write it) -> YYYY-MM-DD."""
    parts = str(v or "").strip().split("/")
    if len(parts) == 3 and all(x.isdigit() for x in parts):
        m, d, y = (int(x) for x in parts)
        if len(parts[2]) <= 2:                       # two-digit years: the feeds start in 1990
            y += 1900 if y >= 50 else 2000
        return f"{y:04d}-{m:02d}-{d:02d}"
    return str(v or "").strip()


def _canon(ep: dict, rows: list[dict]) -> list[dict]:
    """Published headers with Treasury's current spelling: the 2020-2023 archive files write them in lower case
    ("date", "10 yr", "lt composite (>10 yrs)"). Headers not in the endpoint's `columns` are kept as published."""
    names = {c.lower(): c for c in ["Date", *(ep.get("columns") or [])]}
    return [{names.get(str(k).strip().lower(), str(k).strip()): v for k, v in r.items()} for r in rows]


def _tidy(chunks: list[list[dict]]) -> list[dict]:
    """Stack yearly chunks (each newest first) into one table, oldest first, with `date` first and the union of
    the maturity columns in the order the latest year publishes them."""
    cols: list[str] = []
    for rows in sorted(chunks, key=lambda rs: max((_iso(r.get("Date", "")) for r in rs), default=""), reverse=True):
        for r in rows:
            for k in r:
                if k != "Date" and k not in cols:
                    cols.append(k)
    out, seen = [], set()
    for rows in chunks:
        for r in rows:
            d = _iso(r.get("Date", ""))
            if not d or d in seen:
                continue
            seen.add(d)
            out.append({"date": d, **{c: r.get(c, "") for c in cols}})
    return sorted(out, key=lambda r: r["date"])


def check_spec(spec):
    probs = []
    this = date.today().year
    for r in spec.get("requests") or []:
        p = r.get("params") or {}
        try:
            for k in SPEC_ONLY:
                if p.get(k) not in (None, ""):
                    int(p[k])
        except (TypeError, ValueError):
            probs.append(f"request {r.get('name')!r}: year, start_year and end_year are four-digit years")
            continue
        ep = (_ENDPOINTS or {}).get(r.get("endpoint") or "") or {}
        ys = _years(r, ep)
        if not ys:
            probs.append(f"request {r.get('name')!r}: end_year is before start_year")
            continue
        first = ep.get("first_year")
        if first and ys[0] < first:
            probs.append(f"request {r.get('name')!r}: {r.get('endpoint')} starts in {first} (asked from {ys[0]})")
        if ys[-1] > this:
            probs.append(f"request {r.get('name')!r}: {ys[-1]} is in the future")
        if len(ys) > 40:
            probs.append(f"request {r.get('name')!r}: {len(ys)} years is one request each; split it or narrow it")
    return probs


_ENDPOINTS: dict | None = None
try:
    _ENDPOINTS = packfiles.read_json(os.path.dirname(os.path.abspath(__file__)), "endpoints.json")["endpoints"]
except (OSError, ValueError, KeyError, TypeError):
    _ENDPOINTS = None


def fetch(spec, pack, route):
    client = gr.client_for(pack)
    tables, notes = {}, []
    for r in spec["requests"]:
        ep, params, probs = gr.resolve(pack, r)
        if probs:
            raise DataError("; ".join(probs), kind="bad_request")
        base = {k: v for k, v in params.items() if k not in SPEC_ONLY}
        years = _years(r, ep)
        chunks, empty = [], []
        for fname, ys in _files(ep, years):
            rows, _ = gr.fetch_request(client, ep, {**base, "file": fname})
            rows = _canon(ep, rows)
            for y in ys:
                got = [x for x in rows if _iso(x.get("Date", ""))[:4] == str(y)]
                (chunks.append(got) if got else empty.append(y))
        if empty:
            notes.append(f"{r['name']}: no rows published for {', '.join(map(str, empty))}")
        rows = _tidy(chunks)
        if not rows and not r.get("allow_empty"):
            raise DataError(f"request {r['name']!r} returned no rows for {years} (see source.md: feed "
                            "start years)", kind="bad_request")
        if rows:
            notes.append(f"{r['name']}: {rows[0]['date']} to {rows[-1]['date']}, {len(rows):,} days")
        tables[r["name"]] = rows
    return tables, notes


def manual_items(spec, pack):
    base = (pack.endpoints or {}).get("base_url", "").rstrip("/")
    items = []
    for r in spec.get("requests") or []:
        ep, params, probs = gr.resolve(pack, r)
        if probs:
            continue
        for fname, ys in _files(ep, _years(r, ep)):
            span = str(ys[0]) if len(ys) == 1 else f"{ys[0]}-{ys[-1]}"
            items.append({"name": f"{r['name']}#{span}", "request": r["name"],
                          "url": f"{base}/daily-treasury-rate-archives/{fname}",
                          "filename": f"{r['name']}_{fname}", "needs_key": False, "method": "GET", "body": None,
                          "note": f"holds {fname[len(ep.get('archive', '')) + 1:-4]}; only {span} is kept. Or: "
                                  "Interest Rate Statistics page > choose the rate type > Daily Treasury Rate "
                                  "Archives"})
    return items


def parse_upload(pack, req, paths):
    ep, _, probs = gr.resolve(pack, req)
    chunks = []
    for p in paths:
        with open(p, encoding="utf-8-sig", newline="") as f:
            rows = _canon(ep, list(csv.DictReader(io.StringIO(f.read()))))
        if rows and "Date" not in rows[0]:
            raise DataError(f"{os.path.basename(p)} has no Date column: upload the CSV from the download link",
                            kind="bad_request")
        chunks.append([{k: ("" if v is None or str(v).strip() in ("", "N/A") else v) for k, v in r.items()}
                       for r in rows])
    if not probs:                       # an archive file can hold more years than the request asked for
        keep = {str(y) for y in _years(req, ep)}
        chunks = [[r for r in rows if _iso(r.get("Date", ""))[:4] in keep] for rows in chunks]
    return _tidy(chunks)
