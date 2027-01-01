"""Download official sources and write processed member/bill tables.

Examples:
    python scripts/build_dataset.py
    python scripts/build_dataset.py --career          # 108–119 (2003–present)
    python scripts/build_dataset.py --congresses 118 119
    python scripts/build_dataset.py --congresses 108 109 110 111 112 113 114 115 116 117 118 119
    python scripts/build_dataset.py --force
    python scripts/build_dataset.py --career --force-congresses 118 119
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.bills import MISSING_FEEDS, load_bills, mark_incorporation  # noqa: E402
from src.classify import enrich_bills_frame  # noqa: E402
from src.config import (  # noqa: E402
    PROCESSED_DIR,
    career_congresses,
    default_congresses,
    new_congress_started,
)
from src.config import PERIODS
from src.members import members_frame  # noqa: E402
from src.metrics import all_period_metrics, bills_frame, summary_stats  # noqa: E402


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Build the Congress accomplishments dataset.")
    p.add_argument(
        "--congresses",
        nargs="+",
        type=int,
        default=None,
        help="Congress numbers to download (default: 118 119).",
    )
    p.add_argument(
        "--career",
        action="store_true",
        help="Download 108th–119th Congresses so career totals cover 2003–present (GPO bulk availability).",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Re-download cached ZIPs and the member roster for every requested Congress.",
    )
    p.add_argument(
        "--force-congresses",
        nargs="+",
        type=int,
        default=None,
        help="Re-download ZIPs only for these Congresses (historical years stay cached).",
    )
    p.add_argument(
        "--no-merge",
        action="store_true",
        help="Replace data/processed/bills.csv instead of keeping other Congresses already on disk.",
    )
    return p.parse_args()


def _load_existing_bills() -> pd.DataFrame:
    path = PROCESSED_DIR / "bills.csv"
    if not path.exists() or path.stat().st_size == 0:
        return pd.DataFrame()
    try:
        existing = pd.read_csv(path)
    except (pd.errors.ParserError, UnicodeDecodeError) as exc:
        print(f"Warning: could not read existing {path}: {exc}")
        return pd.DataFrame()
    if "congress" not in existing.columns or "bill_id" not in existing.columns:
        print(f"Warning: {path} is missing required columns; ignoring it")
        return pd.DataFrame()
    existing["congress"] = pd.to_numeric(existing["congress"], errors="coerce")
    existing = existing.dropna(subset=["congress"])
    existing["congress"] = existing["congress"].astype(int)
    return existing


def merge_bills(existing: pd.DataFrame, new: pd.DataFrame, congresses: tuple[int, ...]) -> pd.DataFrame:
    if existing.empty:
        return new
    refreshed = set(int(c) for c in congresses)
    keep = existing[~existing["congress"].isin(refreshed)].copy()
    combined = pd.concat([keep, new], ignore_index=True, sort=False)
    combined = combined.drop_duplicates(subset=["bill_id"], keep="last")
    print(
        f"Merged bills: kept {len(keep):,} from other Congresses, "
        f"wrote {len(new):,} for {', '.join(map(str, congresses))} "
        f"({len(combined):,} total)"
    )
    return combined


def _json_safe(obj):
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if hasattr(obj, "item"):
        try:
            return obj.item()
        except Exception:  # noqa: BLE001
            return str(obj)
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


def main() -> None:
    args = parse_args()
    if args.congresses:
        congresses = tuple(args.congresses)
    elif args.career:
        congresses = career_congresses()
    else:
        congresses = default_congresses()

    if args.force_congresses and new_congress_started() and 120 in congresses:
        args.force_congresses = sorted(set(args.force_congresses) | {120})

    print(f"Building dataset for Congresses: {', '.join(map(str, congresses))}")
    members = members_frame(force=True)
    print(f"Current members: {len(members)}  voting: {int(members['voting_member'].sum())}")

    raw_bills = load_bills(
        congresses,
        force=args.force,
        force_congresses=args.force_congresses,
    )
    raw_bills = mark_incorporation(raw_bills)
    new_bills = bills_frame(raw_bills)

    if args.no_merge:
        bills = new_bills
    else:
        existing = _load_existing_bills()
        bills = merge_bills(existing, new_bills, congresses)
        if not existing.empty and MISSING_FEEDS:
            missing = pd.Series(False, index=existing.index)
            for congress, bill_type in MISSING_FEEDS:
                missing |= (existing["congress"] == congress) & (
                    existing["bill_type"].astype(str).str.upper() == bill_type
                )
            if missing.any():
                bills = pd.concat([bills, existing[missing]], ignore_index=True, sort=False)
    bills = enrich_bills_frame(bills)
    bills = bills.sort_values(["congress", "bill_type", "number"], kind="mergesort").reset_index(drop=True)

    metrics = all_period_metrics(members, bills)
    if not new_congress_started() or not (metrics["period"] == "120").any():
        metrics = metrics[metrics["period"] != "120"].reset_index(drop=True)

    PROCESSED_DIR.mkdir(parents=True, exist_ok=True)
    members_path = PROCESSED_DIR / "members.csv"
    bills_path = PROCESSED_DIR / "bills.csv"
    metrics_path = PROCESSED_DIR / "member_metrics.csv"
    meta_path = PROCESSED_DIR / "build_meta.json"

    prev: dict = {}
    if meta_path.exists():
        try:
            prev = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            prev = {}

    members.to_csv(members_path, index=False)
    bills.to_csv(bills_path, index=False)
    metrics.to_csv(metrics_path, index=False)

    rel_types: dict[str, int] = {}
    for rec in raw_bills:
        for rel in rec.get("related") or []:
            key = (rel.get("rel_type") or "unknown").strip()
            rel_types[key] = rel_types.get(key, 0) + 1

    period_summaries = {}
    for period in metrics["period"].unique():
        period_summaries[str(period)] = summary_stats(metrics[metrics["period"] == period])

    on_disk = sorted(int(c) for c in bills["congress"].dropna().unique())
    delta: dict[str, dict[str, int]] = {}
    for period, stats in period_summaries.items():
        previous_summaries = prev.get("period_summaries") or {}
        if period == "120" and period not in previous_summaries:
            continue
        old = previous_summaries.get(period) or {}
        delta[period] = {
            "bills_introduced_total": int(stats["bills_introduced_total"])
            - int(old.get("bills_introduced_total") or 0),
            "laws_enacted_total": int(stats["laws_enacted_total"])
            - int(old.get("laws_enacted_total") or 0),
        }

    meta = {
        "built_at": datetime.now(timezone.utc).isoformat(),
        "previous_built_at": prev.get("built_at"),
        "congresses": on_disk,
        "refreshed_congresses": list(congresses),
        "member_count": int(len(members)),
        "voting_member_count": int(members["voting_member"].sum()),
        "bill_count": int(len(bills)),
        "bills_became_law": int(bills["became_law"].sum()) if not bills.empty else 0,
        "bills_incorporated_only": int(bills["incorporated"].sum()) if not bills.empty else 0,
        "bills_commemorative": int(bills["commemorative"].sum()) if "commemorative" in bills.columns else 0,
        "related_type_counts": dict(sorted(rel_types.items(), key=lambda kv: (-kv[1], kv[0]))),
        "period_summaries": period_summaries,
        "delta": delta,
        "sources": {
            "members": "https://unitedstates.github.io/congress-legislators/legislators-current.json",
            "bills": "https://www.govinfo.gov/bulkdata/BILLSTATUS",
        },
    }
    meta_path.write_text(json.dumps(_json_safe(meta), indent=2), encoding="utf-8")

    print()
    print(f"Wrote {members_path}")
    print(f"Wrote {bills_path} ({len(bills):,} rows)")
    print(f"Wrote {metrics_path} ({len(metrics):,} rows)")
    print(f"Wrote {meta_path}")
    print()
    for key in PERIODS:
        s = period_summaries.get(key, {})
        if not s:
            continue
        print(
            f"{key}: n={s.get('members')}  intro={s.get('bills_introduced_total')}  "
            f"enacted+related={s.get('laws_enacted_total')}  "
            f"success={s.get('overall_success_rate', 0):.2f}%  "
            f"zero_enacted={s.get('pct_zero_enacted', 0):.1f}%"
        )


if __name__ == "__main__":
    main()
