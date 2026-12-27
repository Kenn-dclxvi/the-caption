"""Month-end transitions with real local input receipts and fictional amounts."""
from datetime import datetime
import json

import pytest

from src.domain.daily_metrics import build_daily_metrics
from src.domain.shadow_ledger_adapter import ShadowLedgerAdapter
from src.domain.universal_ingester import CanonicalLedgerInputError, UniversalIngester
from src.infra.canonical_ledger_input_repository import CanonicalLedgerInputRepository
from src.infra.frozen_ledger_inputs import FrozenLedgerInputs
from src.infra.market_units_snapshot_repository import ensure_units_snapshot
from src.infra.portfolio_history_repository import PortfolioHistoryRepository
from test_monthly_input_api import MonthlyApi


def timestamp(day, minute):
    return datetime.fromisoformat(f"{day}T18:{minute:02}:00+09:00").timestamp()


def save(api, day, changes, minute=2):
    api.now = timestamp(day, minute)
    current = api.get()
    months = current["body"]["months"]
    months.update(changes)
    saved = api.put({"months": months, "clear_all": False}, current["headers"]["ETag"])
    assert saved["status"] == 200
    assert api.get()["body"] == saved["body"]["resource"]


def history(api, day, basis, received=None):
    received = received or day
    api.now = timestamp(received, 5)
    api.path = "/api/v1/portfolio-history/" + day
    payload = {"scope": "securitiesGeneralAndNisa", "total_amount_jpy": "99999",
               "cumulative_deposits_withdrawals_jpy": basis, "source_sha256": "a" * 64,
               "source_received_at": received + "T18:01:00+09:00"}
    result = api.request("PUT", payload)
    assert result["status"] == 201
    assert result["body"] == api.get()["body"]


def cash(amount):
    return {"name": "Account", "entry_id": None, "category": "CASH_EQUIVALENTS", "amount": amount}


@pytest.fixture
def transition(tmp_path):
    external = MonthlyApi(tmp_path, "external-assets")
    basis = MonthlyApi(tmp_path, "portfolio-basis")
    observations = MonthlyApi(tmp_path, "portfolio-basis")
    observations.api.portfolio_history = PortfolioHistoryRepository(tmp_path / "portfolio_history/history.sqlite3")
    market = tmp_path / "market_units.csv"
    market.write_text("name,asset_class,currency,units,source_symbol,csv_url\nStock,JP_STOCK,JPY,1,1234.T,\n")
    (tmp_path / "Stock.csv").write_text("Date,Close\n2026-12-30,1000\n2027-01-04,1100\n")
    for day in ("2027-01-01", "2027-01-04"):
        ensure_units_snapshot(day, str(market), str(tmp_path))

    def build(day, inputs=None):
        return UniversalIngester(
            funds_csv_path=str(market), external_assets_path=str(external.file),
            portfolio_basis_path=str(basis.file), units_snapshot_dir=str(tmp_path),
            history_dir=str(tmp_path), is_closed_fn=lambda *_: True,
            input_store=inputs or CanonicalLedgerInputRepository(),
        ).build_shadow_ledger(day, units_mode="strict")

    return external, basis, observations, build


def december(transition, amount="175", january=True):
    external, basis, observations, _ = transition
    months = {"2026-12": {"items": [external.row("25"), cash(amount)]},
              "default": {"items": [external.row("30")]},
              "2027-02": {"items": [cash("9000")]}}
    if january:
        months["2027-01"] = {"items": [external.row("40"), external.row("60")]}
    save(external, "2026-12-30", months)
    save(basis, "2026-12-30", {"2026-12": basis.row("800"), "2027-01": basis.row("12345")})
    history(observations, "2026-12-30", "800")


@pytest.mark.parametrize("amount,january,bank", [("175", True, 100), ("0", False, 30)])
def test_new_year_uses_last_verified_pair_and_only_current_manual_rows(transition, amount, january, bank):
    external, basis, observations, build = transition
    december(transition, amount, january)
    files = (external.file, basis.file, external.repo.state_path, basis.repo.state_path,
             observations.api.portfolio_history.path)
    before = [p.read_bytes() for p in files]
    ledger = build("2027-01-01")
    assert ledger.jp_market_date == "2026-12-30"
    assert ledger.ssot_b_active_key == ("2027-01" if january else "default")
    assert ledger.basis_active_key == "2026-12"
    assert ledger.total_acquisition_cost_jpy == 800
    assert ledger.total_return_jpy == 1000 + int(amount) - 800
    assert ledger.total_value_jpy == 1000 + int(amount) + bank
    metrics = build_daily_metrics(ledger)
    assert metrics["cash_equivalents_jpy"] == int(amount)
    assert metrics["iron_bank_jpy"] == bank
    assert [item.current_value_jpy for item in ledger.assets if item.category == "CASH_EXTERNAL"] == (
        [40, 60] if january else [30])
    canonical = ShadowLedgerAdapter().to_canonical_document(ledger)
    assert canonical["assets"][-1]["source_date"] == "2026-12-30"
    assert observations.api.portfolio_history.get("2027-01-01") is None
    assert [p.read_bytes() for p in files] == before


def test_failed_first_session_then_first_verified_zero_and_frozen_evening(transition):
    external, basis, observations, build = transition
    december(transition)
    history(observations, "2026-12-31", "123", received="2027-01-01")
    history(observations, "2027-01-01", "12345")
    assert build("2027-01-01").total_acquisition_cost_jpy == 800
    rows = external.get()["body"]["months"]["2027-01"]["items"]
    save(external, "2027-01-04", {"2027-01": {"items": rows + [cash("0")]}})
    inputs = FrozenLedgerInputs(CanonicalLedgerInputRepository())
    waiting = build("2027-01-04", inputs)
    assert waiting.total_acquisition_cost_jpy == 800 and waiting.return_base_value_jpy == 1275
    save(basis, "2027-01-04", {"2027-01": basis.row("850")}, minute=3)
    assert build("2027-01-04").total_acquisition_cost_jpy == 800
    history(observations, "2027-01-04", "850")
    current = build("2027-01-04")
    assert current.total_acquisition_cost_jpy == 850 and current.return_base_value_jpy == 1100
    assert current.basis_active_key == "2027-01"
    assert build_daily_metrics(current)["cash_equivalents_jpy"] == 0
    assert build("2027-01-01").total_acquisition_cost_jpy == 800
    replay = build("2027-01-04", FrozenLedgerInputs(calls=json.loads(json.dumps(inputs.calls))))
    assert replay.assets == waiting.assets and replay.total_return_jpy == waiting.total_return_jpy


@pytest.mark.parametrize("history_only", [True, False])
def test_prefilled_month_cannot_replace_missing_verified_pair(transition, history_only):
    external, basis, observations, build = transition
    save(external, "2026-12-30", {"2026-12": {"items": [cash("20")]},
                                  "2027-01": {"items": [cash("999")]}})
    save(basis, "2026-12-30", {"2027-01": basis.row("12345")})
    if history_only:
        history(observations, "2027-01-01", "12345")
    with pytest.raises(CanonicalLedgerInputError, match="Cannot verify previous account balance"):
        build("2027-01-01")


@pytest.mark.parametrize("problem", ["mismatch", "multiple", "missing", "legacy"])
def test_does_not_infer_a_balance_from_inconsistent_receipts(transition, problem):
    external, basis, observations, build = transition
    rows = {"2026-12": {"items": [cash("20")]}}
    if problem == "legacy":
        rows["2027-01"] = {"items": [dict(external.row("3"), category="CASH")]}
    save(external, "2026-12-30", rows)
    if problem == "multiple":
        save(external, "2026-12-30", {}, minute=3)
    save(basis, "2026-12-30", {"2026-12": basis.row("800")}, minute=0 if problem == "missing" else 3)
    history(observations, "2026-12-30", "801" if problem == "mismatch" else "800")
    with pytest.raises(CanonicalLedgerInputError):
        build("2027-01-01")
