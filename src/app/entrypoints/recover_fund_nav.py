"""Restore verified NAV dates only. No network, ledger write, recalculation or mail."""
import argparse
from datetime import date, datetime, timezone
import json
from pathlib import Path

from src.domain.fund_nav import verified_quotes
from src.domain.fund_price_fallback import digest, require
from src.infra.fund_nav_history import save_quotes
from src.infra.fund_price_repository import FundPriceRepository
from src.infra.ledger_repository import LedgerRepository


def recover(state_dir: Path, data_dir: Path, start: date, end: date, *, apply=False, now=None):
    require(start <= end, "invalid_recovery_interval")
    ledger = LedgerRepository(data_dir / "current")
    points = []
    now = now or datetime.now(timezone.utc)
    for target, calc in FundPriceRepository(state_dir).snapshot().items():
        if not start <= date.fromisoformat(target) <= end or calc["status"] != "completed":
            continue
        document = ledger.load_for_price_fallback(target)
        require(document and target == document["meta"]["target_date"]
                and digest(document) == calc["result_digest"], "ledger_readback_mismatch")
        points.extend(q for q in verified_quotes(calc, document, now) if start <= date.fromisoformat(q.day) <= end)
    count = save_quotes(data_dir / "collection" / "history", points, dry_run=not apply) if points else 0
    return {"dry_run": not apply, "verified": len(points), "unique": len({(q.name, q.day) for q in points}),
            "additions": count}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(json.dumps(recover(**vars(args))))


if __name__ == "__main__":
    main()
