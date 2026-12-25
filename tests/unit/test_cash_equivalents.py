"""Broker cash is inside the investment account, outside the market return series."""
import json

import pytest

from src.app.monthly_engine import MonthlyEngine
from src.app.renderer.report_monthly import MonthlyRenderer
from src.app.renderer.v4_content_renderer import V4ContentRenderer
from src.app.renderer.v4_view_models import V4MonolithicViewModel
from src.app.renderer.view_models import SummaryViewModel
from src.domain.daily_metrics import build_daily_metrics
from src.domain.monthly_inputs import MonthlyInputError, validate_replacement
from src.domain.shadow_ledger_adapter import ShadowLedgerAdapter
from src.domain.universal_ingester import CanonicalLedgerInputError, UniversalIngester
from src.infra.canonical_ledger_input_repository import CanonicalLedgerInputRepository


def ledger_for(tmp_path, market, cash, bank, basis, *, extra=None):
    market_path = tmp_path / "market_units.csv"
    market_path.write_text(
        "name,asset_class,currency,units,source_symbol,csv_url\n"
        f"Sample,JP_STOCK,JPY,{market},1234.T,\n"
    )
    (tmp_path / "Sample.csv").write_text("Date,Close\n2026-04-17,9000\n2026-04-20,10000\n")
    external_path = tmp_path / "external_assets.json"
    items = [{"name": "Outside", "category": "CASH_EXTERNAL", "amount": bank * 10000}]
    if cash is not None:
        items.append({"name": "Broker balance", "category": "CASH_EQUIVALENTS", "amount": cash * 10000})
    if extra is not None:
        items.append({"name": "Other", "category": extra, "amount": 10})
    external_path.write_text(json.dumps({"2026-04": {"items": items}}))
    basis_path = tmp_path / "portfolio_basis.json"
    basis_path.write_text(json.dumps({"2026-04": {"total_acquisition_cost_jpy": basis * 10000}}))
    return UniversalIngester(
        funds_csv_path=str(market_path), external_assets_path=str(external_path),
        portfolio_basis_path=str(basis_path), history_dir=str(tmp_path),
        is_closed_fn=lambda *_: True, input_store=CanonicalLedgerInputRepository(),
    ).build_shadow_ledger("2026-04-20")


@pytest.mark.parametrize("market,cash,bank,basis", [
    pytest.param(600, 100, 300, 600, id="before-deposit"),
    pytest.param(600, 200, 200, 700, id="deposit"),
    pytest.param(700, 100, 200, 700, id="purchase"),
    pytest.param(600, 200, 200, 700, id="sale"),
    pytest.param(800, 0, 200, 700, id="zero-balance"),
    pytest.param(600, 100, 300, 600, id="withdrawal"),
])
def test_account_transfers_preserve_gain_and_daily_monthly_totals(tmp_path, market, cash, bank, basis):
    ledger = ledger_for(tmp_path, market, cash, bank, basis)
    assert ledger.total_value_jpy == 10_000_000
    assert ledger.return_base_value_jpy == (market + cash) * 10000
    assert ledger.total_return_jpy == 1_000_000
    assert ledger.total_return_pct == pytest.approx(100 / basis * 100)

    adapter = ShadowLedgerAdapter()
    summary = adapter.to_legacy_ledger(ledger).summary
    canonical = adapter.to_canonical_document(ledger)
    assert canonical["summary"]["cash_equivalents_jpy"] == cash * 10000
    assert canonical["assets"][-1]["day_diff_jpy"] == 0
    assert summary.total_diff_jpy == market * 1000
    assert summary.total_diff_pct == pytest.approx(11.11)
    assert summary.total_wtd == "+11.11%"
    metrics = build_daily_metrics(ledger)
    assert metrics["absolute_amount_value_jpy"] == (cash + bank) * 10000
    assert metrics["cash_equivalents_jpy"] == cash * 10000
    assert metrics["iron_bank_jpy"] == bank * 10000
    engine = MonthlyEngine.__new__(MonthlyEngine)
    for source in [metrics, dict(metrics, total_return_jpy=None, total_return_pct=None)]:
        monthly = engine._MonthlyEngine__build_summary_from_daily_metrics([source])
        for s in [summary, monthly]:
            assert s.total_assets_jpy == 10_000_000
            assert s.exposure_jpy == market * 10000
            assert s.cash_equivalents_jpy == cash * 10000
            assert s.iron_bank_jpy == bank * 10000
            assert s.safe_ratio_pct == pytest.approx(bank / 10)
            assert s.total_profit_loss_jpy == 1_000_000
            assert s.total_profit_loss_pct == pytest.approx(100 / basis * 100)
            vm = SummaryViewModel(s)
            assert vm.exposure_width_pct + vm.cash_width_pct + vm.safe_ratio_pct == pytest.approx(100)

    vm = SummaryViewModel(summary)
    daily = V4MonolithicViewModel(ledger, {}, summary_vm=vm)
    assert [r.name for r in daily.exposure_rows] == ["Sample"]
    assert [r.name for r in daily.cash_equivalent_rows] == ["Broker balance"]
    assert [r.name for r in daily.iron_bank_rows] == ["Outside"]
    for html in [V4ContentRenderer().render(daily), MonthlyRenderer().render_v4({}, vm)]:
        assert "Cash Equivalents" in html and "Account Total" in html
        assert f"{(market + cash) * 10000:,}" in html and "+1,000,000" in html
        assert "10,000,000" in html and "Iron Bank" in html


def test_legacy_without_cash_observation_keeps_previous_semantics(tmp_path):
    ledger = ledger_for(tmp_path, 600, None, 300, 600, extra="CASH")
    summary = ShadowLedgerAdapter().to_legacy_ledger(ledger).summary
    assert summary.cash_equivalents_jpy is None
    assert summary.iron_bank_jpy == 3_000_010
    assert ledger.total_return_jpy == 0
    assert "cash_equivalents_jpy" not in build_daily_metrics(ledger)
    assert "Cash Equivalents" not in MonthlyRenderer().render_v4({}, SummaryViewModel(summary))


@pytest.mark.parametrize("extra", ["CASH_EQUIVALENTS", "CASH", "SHORT_TERM"])
def test_rejects_overlapping_cash_in_files_and_api(tmp_path, extra):
    with pytest.raises(CanonicalLedgerInputError, match="overlapping"):
        ledger_for(tmp_path, 600, 100, 300, 600, extra=extra)
    items = [{"entry_id": None, "name": key, "amount": "1", "category": key}
             for key in ["CASH_EQUIVALENTS", extra]]
    with pytest.raises(MonthlyInputError):
        validate_replacement({"months": {"2026-04": {"items": items}}, "clear_all": False},
                             "external-assets", set())
