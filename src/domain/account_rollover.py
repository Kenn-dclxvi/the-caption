"""Validate the last completed same-day import before a month boundary."""
from datetime import datetime
import re
from typing import TypedDict
from uuid import UUID
from zoneinfo import ZoneInfo

from src.domain.ledger_schema import CASH_EQUIVALENTS, valid_cash_categories
from src.domain.portfolio_history import history_date


class AccountCarry(TypedDict):
    source_date: str
    name: str
    amount: int
    basis: int


def receipt_window(entry: dict, target_date: str) -> tuple[float, float]:
    """Backfilled history must never stand in for a same-day portfolio sync."""
    day = history_date(entry["date"])
    start = datetime.fromisoformat(entry["source_received_at"])
    end = datetime.fromisoformat(entry["registered_at"])
    tokyo = ZoneInfo("Asia/Tokyo")
    if (entry["scope"] != "securitiesGeneralAndNisa" or UUID(entry["receipt_id"]).version != 4
            or day > history_date(target_date) or start.tzinfo is None or end.tzinfo is None
            or start > end or start.astimezone(tokyo).date() != day or end.astimezone(tokyo).date() != day):
        raise ValueError("invalid same-day portfolio receipt")
    return start.timestamp(), end.timestamp()


def _yen(value: str) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"0|[1-9][0-9]{0,15}", value) or int(value) > 2**53 - 1:
        raise ValueError("invalid imported yen amount")
    return int(value)


def verified_carry(entry: dict, external: dict, basis: dict) -> AccountCarry:
    """Use the actual PUT receipts, never a default, an estimate or a sum of old rows."""
    month = entry["date"][:7]
    rows = external["months"][month]["items"]
    cash = [item for item in rows if item["category"] == CASH_EQUIVALENTS]
    cost = basis["months"][month]["total_acquisition_cost_jpy"]
    amount = _yen(cost)
    if (len(cash) != 1 or not valid_cash_categories([item["category"] for item in rows])
            or not isinstance(cash[0]["name"], str) or not cash[0]["name"].strip()
            or cost != entry["cumulative_deposits_withdrawals_jpy"] or amount <= 0):
        raise ValueError("unverified portfolio balance")
    return AccountCarry(source_date=entry["date"], name=cash[0]["name"],
                        amount=_yen(cash[0]["amount"]), basis=amount)
