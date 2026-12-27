import csv
from datetime import date
from http.client import IncompleteRead
import json
from unittest.mock import patch

import pytest

from src.domain.fund_nav import Quote, daiwa_pdf_url, daiwa_quote
from src.domain.fund_price_fallback import FundPriceError
from src.infra.collection_history_updater import CollectionHistoryUpdater
from src.infra.daiwa_nav import _get
from src.infra.fund_nav_history import save_quotes


DAY = date(2026, 5, 7)
PATH = "/doc/funds/fund_price_20260507.pdf"
LINK = f'<a href="{PATH}"><span>基準価額（公募投資信託）</span><span>2026年05月07日 時点</span></a>'
TABLE = """基準価額一覧       基準日  20260507     注意
ファンド回次   ファンド名称   基準価額（円）   前日比（円）  分配金再投資基準価額（円）  純資産総額(億円）
  0001  Ａ ファンド  12,348  -3  77,777  2.22
  0002  Bファンド  9,000  +4  99,999  4.00
"""


def test_listing_is_dated_and_never_leaves_official_origin():
    assert daiwa_pdf_url(LINK, DAY) == "https://www.daiwa-am.co.jp" + PATH
    assert daiwa_pdf_url(LINK.replace("05月07日", "5月7日"), DAY).endswith(PATH)
    for bad in [LINK * 2, LINK.replace("公募投資信託", "ETF"), LINK.replace("05月", "06月"),
                LINK.replace(PATH, "https://example.org" + PATH), LINK.replace("0507.pdf", "0506.pdf")]:
        with pytest.raises(FundPriceError):
            daiwa_pdf_url(bad, DAY)


def test_exact_nav_not_reinvestment_price():
    assert daiwa_quote(TABLE, DAY, "0001", "Aファンド", "A").price == "12348"
    for bad in [TABLE + "\f" + TABLE, TABLE.replace("20260507", "20260506"), TABLE.replace("Ａ", "Ｃ"),
                TABLE.replace("12,348", "0"), TABLE.replace("12,348", "12,34"),
                TABLE.replace("12,348", ""), TABLE.replace("前日比", "別の列")]:
        with pytest.raises(FundPriceError):
            daiwa_quote(bad, DAY, "0001", "Aファンド", "A")


def test_daiwa_does_not_parse_short_http_body():
    url = "https://www.daiwa-am.co.jp/"
    with patch("src.infra.daiwa_nav.urllib.request.build_opener") as opener:
        response = opener.return_value.open.return_value.__enter__.return_value
        response.geturl.return_value = url
        response.status = 200
        response.read.return_value = b"abc"
        response.headers = {"Content-Length": "4"}
        with pytest.raises(FundPriceError, match="invalid_daiwa_size"):
            _get(url, 10)
        response.headers = {}
        assert _get(url, 10) == b"abc"


def test_csv_selects_only_the_unambiguous_ordinary_nav():
    parse = CollectionHistoryUpdater()._parse_nav_bytes
    for col in ("基準価額", "基準価額（円）", "基準価額(円)"):
        raw = f"基準日,基準価額（分配金再投資）,{col}\n20260507,77777,12348\n"
        assert parse(raw.encode())["基準価額"].tolist() == [12348]
    for columns in ("基準価額,基準価額", "基準価額(円),基準価額", "基準価額(再投資),前日比"):
        assert parse(f"基準日,{columns}\n20260507,111,222\n".encode()) is None


@pytest.mark.parametrize("failure", [OSError(), IncompleteRead(b"partial")])
def test_single_pdf_per_refresh_and_partial_availability(monkeypatch, tmp_path, failure):
    rows = ["name,asset_class,currency,units,source_symbol,audit_match_key,csv_url"]
    rules = {}
    for i, name in enumerate(("A", "B"), 1):
        rows.append(f"{name},MUTUAL_FUNDS,JPY,1000,{name},,https://www.daiwa-am.co.jp/funds/detail/csv_out.php?code={i:04d}")
        rules[name] = dict(code=f"{i:04d}", official_name=name + "ファンド")
    monkeypatch.setenv("CAPTION_DAIWA_FUNDS", json.dumps(rules))
    master = tmp_path / "master.csv"
    master.write_text("\n".join(rows) + "\n")
    hist = tmp_path / "history"
    update = CollectionHistoryUpdater(str(master), str(hist), jp_market_date=lambda _: DAY.isoformat())
    with patch("src.infra.collection_history_updater.fetch_table",
               side_effect=[failure, TABLE.replace("Bファンド", "別ファンド"), TABLE]) as read:
        update.refresh("2026-05-09")
        read.assert_called_once_with(DAY)
        assert not hist.exists()
        update.refresh(DAY.isoformat())
        assert (hist / "A.csv").exists() and not (hist / "B.csv").exists()
        update.refresh(DAY.isoformat())
        assert read.call_count == 3
    for name in ("A", "B"):
        with (hist / (name + ".csv")).open() as stream:
            row, = csv.DictReader(stream)
            assert row["取得元"] == "daiwa_pdf" and row["基準日"] == DAY.isoformat()
    master.write_text(master.read_text().replace("code=0001", "code=0099"))
    with pytest.raises(FundPriceError, match="daiwa_configuration_mismatch"):
        update.refresh(DAY.isoformat())
    monkeypatch.setenv("CAPTION_DAIWA_FUNDS", '{"A":{},"A":{}}')
    with pytest.raises(FundPriceError, match="duplicate_daiwa_setting"):
        update.refresh(DAY.isoformat())


def test_existing_history_never_overwritten_on_conflict(tmp_path):
    p = tmp_path / "A.csv"
    p.write_text("基準日,基準価額\n2026-05-06,18000\n")
    old = p.read_bytes()
    a = Quote("A", "2026-05-06", "18000.0", "monex_fund_detail")
    assert save_quotes(tmp_path, [a]) == 0 and p.read_bytes() == old
    with pytest.raises(FundPriceError, match="nav_history_conflict"):
        save_quotes(tmp_path, [Quote("B", "2026-05-06", "2", "csv"),
                               Quote("A", "2026-05-06", "19000", "daiwa_pdf")])
    assert not (tmp_path / "B.csv").exists() and p.read_bytes() == old
