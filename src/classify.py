"""Commemorative-bill heuristics, progress flags, and Congress.gov links.

Title patterns catch post-office namings and recognition days that inflate
introduction and enactment counts. Progress flags are inferred from GPO
latest-action text so older processed CSVs still get committee/passage
columns; a fresh XML parse overwrites them with the full action history.
"""

from __future__ import annotations

import re
from typing import Any

import pandas as pd

COMMEMORATIVE_RE = re.compile(
    r"post office"
    r"|facility of the united states postal service"
    r"|designate the facility"
    r"|commemorat(?:e|es|ed|ing|ive|ion)"
    r"|to designate (?:a |the )?(?:\w+ ){0,4}(?:day|week|month|year)\b"
    r"|national (?:[A-Za-z'.-]+ ){0,6}(?:day|week|month|year)\b",
    re.IGNORECASE,
)

_PASSED_HOUSE = re.compile(
    r"passed(?:/agreed to)? in house"
    r"|received in the senate"
    r"|presented to the president"
    r"|became public law"
    r"|became private law",
    re.IGNORECASE,
)
_PASSED_SENATE = re.compile(
    r"passed(?:/agreed to)? in senate"
    r"|received in the house"
    r"|presented to the president"
    r"|became public law"
    r"|became private law",
    re.IGNORECASE,
)
_REPORTED = re.compile(
    r"reported to (?:the )?(?:house|senate)"
    r"|reported by"
    r"|committee report filed",
    re.IGNORECASE,
)

CONGRESS_GOV_TYPE = {
    "HR": "house-bill",
    "S": "senate-bill",
    "HJRES": "house-joint-resolution",
    "SJRES": "senate-joint-resolution",
}


def is_commemorative(title: str, policy_area: str = "") -> bool:
    if (policy_area or "").strip().lower() == "commemorations":
        return True
    return bool(COMMEMORATIVE_RE.search(title or ""))


def origin_chamber(bill_type: str) -> str:
    return "House" if (bill_type or "").upper() in {"HR", "HJRES"} else "Senate"


def progress_from_latest_action(
    latest_action: str,
    bill_type: str,
    became_law: bool = False,
) -> dict[str, Any]:
    origin = origin_chamber(bill_type)
    text = latest_action or ""
    passed_house = bool(became_law) or bool(_PASSED_HOUSE.search(text))
    passed_senate = bool(became_law) or bool(_PASSED_SENATE.search(text))
    reported = bool(_REPORTED.search(text))
    return {
        "origin_chamber": origin,
        "reported": reported,
        "passed_origin_chamber": passed_house if origin == "House" else passed_senate,
        "passed_house": passed_house,
        "passed_senate": passed_senate,
    }


def _bool_series(s: pd.Series) -> pd.Series:
    if pd.api.types.is_bool_dtype(s):
        return s.fillna(False)
    if pd.api.types.is_numeric_dtype(s):
        return s.fillna(0).astype(bool)
    return s.fillna("").astype(str).str.strip().str.lower().isin({"true", "1", "yes"})


def _series_or(existing: pd.Series | None, inferred: pd.Series) -> pd.Series:
    if existing is None:
        return inferred.astype(bool)
    return _bool_series(existing) | inferred.astype(bool)


def enrich_bills_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Fill commemorative + progress columns, OR-ing latest-action inference."""
    if df.empty:
        return df
    out = df.copy()
    if "congress" in out.columns:
        out["congress"] = pd.to_numeric(out["congress"], errors="coerce").astype("Int64")
    title = out["title"].fillna("") if "title" in out.columns else pd.Series("", index=out.index)
    policy = (
        out["policy_area"].fillna("") if "policy_area" in out.columns else pd.Series("", index=out.index)
    )
    out["commemorative"] = title.str.contains(COMMEMORATIVE_RE, regex=True, na=False) | (
        policy.str.strip().str.lower() == "commemorations"
    )

    btype = out["bill_type"].fillna("") if "bill_type" in out.columns else pd.Series("", index=out.index)
    origin = btype.map(origin_chamber)
    if "origin_chamber" in out.columns:
        blank = out["origin_chamber"].isna() | (out["origin_chamber"].astype(str).str.strip() == "")
        origin = out["origin_chamber"].astype(str).where(~blank, origin)
    out["origin_chamber"] = origin

    for flag in ("became_law", "incorporated", "enacted_including"):
        if flag in out.columns:
            out[flag] = _bool_series(out[flag])

    action = (
        out["latest_action"].fillna("") if "latest_action" in out.columns else pd.Series("", index=out.index)
    )
    became = (
        out["became_law"] if "became_law" in out.columns else pd.Series(False, index=out.index)
    )
    inferred_house = became | action.str.contains(_PASSED_HOUSE, regex=True, na=False)
    inferred_senate = became | action.str.contains(_PASSED_SENATE, regex=True, na=False)
    inferred_reported = action.str.contains(_REPORTED, regex=True, na=False)

    out["passed_house"] = _series_or(out.get("passed_house"), inferred_house)
    out["passed_senate"] = _series_or(out.get("passed_senate"), inferred_senate)
    out["reported"] = _series_or(out.get("reported"), inferred_reported)
    out["passed_origin_chamber"] = (
        out["origin_chamber"].eq("House") & out["passed_house"]
    ) | (out["origin_chamber"].eq("Senate") & out["passed_senate"])
    if "passed_origin_chamber" in df.columns:
        out["passed_origin_chamber"] = _series_or(df["passed_origin_chamber"], out["passed_origin_chamber"])
    return out


def congress_ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        suf = "th"
    else:
        suf = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf}"


def congress_gov_url(bill_id: str) -> str:
    try:
        congress, btype, number = str(bill_id).split("-", 2)
        slug = CONGRESS_GOV_TYPE.get(btype.upper(), btype.lower())
        return (
            f"https://www.congress.gov/bill/{congress_ordinal(int(congress))}"
            f"-congress/{slug}/{int(number)}"
        )
    except (ValueError, TypeError):
        return ""


def bill_status_label(row: pd.Series) -> str:
    if row.get("became_law"):
        return "Became law"
    if row.get("incorporated"):
        return "Incorporated"
    if row.get("passed_origin_chamber"):
        return "Passed chamber"
    if row.get("reported"):
        return "Reported"
    return "Introduced"
