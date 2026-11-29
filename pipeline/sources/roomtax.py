"""Room (lodging) tax rates in the district's cities, villages, and towns, from the Wisconsin Department of Revenue.

Source: the Department of Revenue's Room Tax Report page. Every town, village, and city that imposes a room tax
under Wis. Stat. § 66.0615 files an annual Room Tax Report (Form SL-304), and the page lists each one by co-muni
code, county, and the rate it reported. The department labels the information unaudited.

The page reads its list from a public address that returns the same records as JSON; the build reads that address
for the latest complete report year and the five years before it, so a rate change shows up.

A municipality can file the report with a rate of zero, meaning it imposed no room tax that year; the department
lists those too. The atlas lists only municipalities with a rate above zero and counts the others.

Collections are not published as a table. They sit inside each municipality's own filed report, one document at a
time, so the atlas shows rates only and says so.

Each record is matched to the atlas's list of the district's municipalities by county, type, and name. Towns share
names across the state, so a town matches only in its own county; cities and villages that cross a county line are
matched by name and type when the department files them under the other county.
"""

from __future__ import annotations

import re
import statistics
from collections import Counter
from datetime import datetime, timezone

from ..config import District
from ..http import Fetcher, FetchError
from ..provenance import Source

PAGE = "https://ww2.revenue.wi.gov/VaultPublic/publish/rt/report.html"
API = "https://ww2.revenue.wi.gov/VaultPublic/rest/rt/publish/{y}"
FIELDS = ("municipality", "county", "municipalityType", "roomTaxRate", "coMuniCode")
HISTORY_YEARS = 5
TYPES = {"CITY": "city", "VILLAGE": "village", "TOWN": "town"}


def norm(name: str) -> str:
    """A municipality name in a form both lists share: capitals, no punctuation, Saint and Mount shortened."""
    s = name.upper().replace(".", " ").replace("'", "").replace("’", "")
    s = re.sub(r"\bSAINT\b", "ST", s)
    s = re.sub(r"\bMOUNT\b", "MT", s)
    return re.sub(r"\s+", " ", s).strip()


def key(name: str) -> str:
    """The name with spaces removed too, so "Grand View" meets "Grandview" and "Land O Lakes" meets "Land O'Lakes"."""
    return norm(name).replace(" ", "")


def records(payload: dict) -> list[dict]:
    """The municipality list inside the department's JSON, or an error that names what changed."""
    subject = payload.get("subject") if isinstance(payload, dict) else None
    rows = (subject or {}).get("comunlist")
    if not isinstance(rows, list) or not rows:
        raise ValueError("Room tax JSON no longer has subject.comunlist; the department may have changed its page")
    missing = [f for f in FIELDS if f not in rows[0]]
    if missing:
        raise ValueError(f"Room tax records are missing fields {missing}; fields now: {sorted(rows[0])}")
    return rows


def code(v) -> str:
    return f"{int(v):05d}"


def match_index(munis: list[dict]) -> tuple[dict, dict]:
    by_county: dict[tuple[str, str, str], list[dict]] = {}
    by_name: dict[tuple[str, str], list[dict]] = {}
    for m in munis:
        k = (m["type"], key(m["name"]))
        by_county.setdefault((m["county"].upper(),) + k, []).append(m)
        by_name.setdefault(k, []).append(m)
    return by_county, by_name


def match(rec: dict, by_county: dict, by_name: dict) -> list[dict]:
    kind = TYPES.get(str(rec["municipalityType"]).upper())
    if not kind:
        return []
    k = (kind, key(str(rec["municipality"])))
    county = str(rec["county"]).upper()
    hit = by_county.get((county,) + k)
    if hit:
        # A city or village in two counties appears once per county in the atlas; keep every part.
        return by_name[k] if kind != "town" else hit
    if kind != "town" and by_name.get(k):
        return by_name[k]
    if kind == "village":
        # A town that incorporated as a village after the 2020 Census still carries the town's Census record.
        return [dict(m, incorporated_note=f"The state lists {m['name']} as a village; the 2020 Census geography the atlas uses lists a town.")
                for m in by_county.get((county, "town", k[1]), [])]
    return []


def fetch(fetcher: Fetcher, d: District, municipalities: dict | None) -> tuple[dict, list[Source], list[dict]]:
    if not municipalities or not municipalities.get("data", {}).get("municipalities"):
        raise RuntimeError("Municipality list unavailable: the municipalities source has never succeeded")
    munis = municipalities["data"]["municipalities"]
    district_counties = {m["county"].upper() for m in munis}
    by_county, by_name = match_index(munis)

    latest = datetime.now(timezone.utc).year - 1  # the current year's reports are still being filed
    years: dict[int, list[dict]] = {}
    for y in range(latest, latest - HISTORY_YEARS - 1, -1):
        try:
            years[y] = records(fetcher.json(API.format(y=y), retries=2))
        except (FetchError, ValueError):
            if y == latest:
                raise
            break
    rows = years[latest]

    rates = [r["roomTaxRate"] for r in rows]
    numeric = all(isinstance(v, (int, float)) for v in rates)
    in_range = numeric and all(0 <= v <= 15 for v in rates)
    positive = sum(1 for v in rates if numeric and v > 0)
    above_cap = sum(1 for v in rates if numeric and v > 8)
    layout_ok = len(rows) >= 300 and in_range and positive >= 200
    checks = [{
        "id": "roomtax-layout", "title": "Room tax list has the expected shape and believable rates",
        "status": "pass" if layout_ok else "fail", "sources": ["wi-dor-room-tax"],
        "values": {"statewide_records": len(rows), "with_a_tax": positive, "rates_numeric": numeric, "above_8_percent": above_cap},
        "detail": f"Report year {latest}: {len(rows)} municipalities statewide filed a report, {positive} with a rate above zero; "
                  f"every rate is {'between 0 and 15 percent' if in_range else 'NOT between 0 and 15 percent'}. "
                  f"{above_cap} report a rate above the usual 8 percent cap, which state law allows for taxes in "
                  f"place before May 13, 1994.",
    }]
    if not layout_ok:
        raise ValueError(checks[0]["detail"])

    history: dict[str, dict[int, float]] = {}
    for y, rs in years.items():
        for r in rs:
            history.setdefault(code(r["coMuniCode"]), {})[y] = r["roomTaxRate"]

    out, unmatched, zero = [], [], 0
    for r in rows:
        if str(r["county"]).upper() not in district_counties:
            continue
        parts = match(r, by_county, by_name)
        if not r["roomTaxRate"]:
            zero += bool([p for p in parts if p["status"] in ("inside", "split")])
            continue
        if not parts:
            unmatched.append(f"{str(r['municipality']).title()} ({str(r['municipalityType']).lower()}, {str(r['county']).title()} County)")
            continue
        inside = [p for p in parts if p["status"] in ("inside", "split")]
        if not inside:
            continue
        h = history.get(code(r["coMuniCode"]), {})
        first = min(h) if h else latest
        out.append({
            "name": inside[0]["name"], "type": TYPES.get(str(r["municipalityType"]).upper(), inside[0]["type"]),
            "type_note": inside[0].get("incorporated_note"),
            "county": ", ".join(sorted({p["county"] for p in inside})),
            "filed_under_county": str(r["county"]).title(),
            "status": "split" if any(p["status"] == "split" for p in inside) else "inside",
            "rate": r["roomTaxRate"],
            "rates_by_year": {str(y): h[y] for y in sorted(h)},
            "changed_since": (str(first) if h.get(first) not in (None, r["roomTaxRate"]) else None),
            "earliest": {"year": first, "rate": h.get(first)},
            "co_muni_code": code(r["coMuniCode"]),
            "last_submission": r.get("lastSubmission"),
        })
    out.sort(key=lambda x: (x["county"], x["name"], x["type"]))
    if not out:
        raise ValueError(f"No room tax record matched a district municipality for report year {latest}")

    checks.append({
        "id": "roomtax-match", "title": "Every room tax record in a district county is placed",
        "status": "pass" if not unmatched else "warn", "sources": ["wi-dor-room-tax"],
        "values": {"matched_in_district": len(out), "unmatched": len(unmatched)},
        "detail": (f"{len(out)} district municipalities report a room tax for {latest}. "
                   + ("Every record filed under a district county matched the atlas's municipality list."
                      if not unmatched else f"Not matched to the atlas list: {'; '.join(unmatched[:12])}.")),
    })

    district_count = sum(1 for m in munis if m["status"] in ("inside", "split"))
    vals = [x["rate"] for x in out]
    common, common_n = Counter(vals).most_common(1)[0]
    payload = {
        "report_year": latest,
        "years": sorted(years),
        "count": len(out),
        "by_type": dict(Counter(x["type"] for x in out)),
        "district_municipalities": district_count,
        "rate_summary": {"min": min(vals), "max": max(vals), "median": statistics.median(vals),
                         "most_common": common, "most_common_count": common_n},
        "changed": sum(1 for x in out if x["changed_since"]),
        "filed_zero": zero,
        "municipalities": out,
        "unmatched": unmatched,
        "note": ("Rates are what each town, village, or city reported on its annual Room Tax Report (Form SL-304), "
                 "which the Department of Revenue publishes unaudited. Municipalities that filed a rate of zero imposed no room "
                 "tax and are counted, not listed; a municipality that did not file is not on the department's list. "
                 "Collections are not published as a table, so they are not shown."),
    }
    src = Source(
        id="wi-dor-room-tax",
        publisher="Wisconsin Department of Revenue",
        title=f"Room tax annual reports (Form SL-304), report year {latest}",
        url=PAGE,
        year=str(latest + 1),
        vintage=f"Report year {latest}",
        query=API.format(y=latest) + (f" (and report years {min(years)}–{latest - 1} for rate history)" if len(years) > 1 else ""),
        notes=("Unaudited, as the department states. The report page reads the same records from this address. "
               "Rates as reported under Wis. Stat. § 66.0615."),
    )
    return payload, [src], checks
