"""Daily quotes in JPY per 10,000 units. No price inference or revision."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser
import re
import unicodedata

from src.domain.fund_price_fallback import decimal, digest, require, uuid, validate_candidate


@dataclass(frozen=True)
class Quote:
    name: str
    day: str
    price: str
    source: str

    def __post_init__(self):
        require(isinstance(self.name, str) and self.name.strip() and
                not re.search(r"[/\\\x00-\x1f]", self.name) and self.name not in {".", ".."}, "invalid_fund_name")
        require(date.fromisoformat(self.day).isoformat() == self.day, "invalid_nav_date")
        decimal(self.price)
        require(self.source in {"csv", "daiwa_pdf", "primary", "monex_fund_detail", "sbi_securities_nav_history"},
                "invalid_price_source")


def merge_quotes(existing: dict[str, Quote], additions: list[Quote]) -> dict[str, Quote]:
    combined = existing.copy()
    for point in additions:
        old = combined.setdefault(point.day, point)
        require(old.name == point.name and Decimal(old.price) == Decimal(point.price), "nav_history_conflict")
    return combined


def verified_quotes(calculation, document, now) -> list[Quote]:
    """Match a saved quote to the frozen request and independently read ledger."""
    context = calculation["context"]
    require(digest(context) == calculation["input_digest"] and
            digest(document) == digest(calculation["prepared_document"]), "frozen_input_digest_mismatch")
    require(document["meta"]["integrity_status"] == "VERIFIED" and
            document["meta"]["target_date"] == context["shadow"]["target_date"], "invalid_nav_ledger")
    result = []
    for key, request in calculation["requests"].items():
        uuid(key)
        uuid(request["asset_id"])
        candidate = request["candidate"]
        require(request["request_id"] == key and request["request_revision"] == calculation["input_digest"]
                and request["currency"] == "JPY" and request["price_quote_units"] == 10000
                and request["target_price_date"] == context["shadow"]["jp_market_date"], "price_request_mismatch")
        if request["status"] == "adopted":
            validate_candidate(candidate, request, now)
            receipt = request.get("receipt")
            require(isinstance(receipt, dict) and receipt.get("candidate_digest") == digest(candidate),
                    "price_receipt_mismatch")
            uuid(receipt.get("idempotency_key"))
        else:
            require(request["status"] == "primary" and candidate["source"] == "primary"
                    and request["receipt"] is None, "invalid_price_source")
        hits = [a for a in document["assets"] if a["name"] == request["name"] and a["source"] == "MARKET_UNITS"]
        require(len(hits) == 1 and hits[0]["asset_class"] == "MUTUAL_FUNDS" and hits[0]["currency"] == "JPY"
                and hits[0]["pricing_status"] == "PRICED" and hits[0]["source_date"] == request["target_price_date"]
                and decimal(str(hits[0]["price"])) == decimal(candidate["price"]), "nav_ledger_mismatch")
        result.append(Quote(request["name"], request["target_price_date"], candidate["price"], candidate["source"]))
    return result


def _compact(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).split())


class _FundLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.anchor = None

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.anchor = (dict(attrs).get("href") or "", [])

    def handle_data(self, data):
        if self.anchor is not None:
            self.anchor[1].append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.anchor is not None:
            url, parts = self.anchor
            self.links.append((url, _compact("".join(parts))))
            self.anchor = None


def daiwa_pdf_url(html: str, day: date) -> str:
    """Accept only the dated public-fund link published by the issuer."""
    links = _FundLinks()
    links.feed(html)
    links.close()
    path = day.strftime("/doc/funds/fund_price_%Y%m%d.pdf")
    official = "https://www.daiwa-am.co.jp" + path
    labels = {f"基準価額(公募投資信託){day.year}年{month}月{dom}日時点"
              for month in (str(day.month), f"{day.month:02d}") for dom in (str(day.day), f"{day.day:02d}")}
    found = [url for url, title in links.links if title in labels]
    require(len(found) == 1 and found[0] in (path, official), "daiwa_listing_unavailable")
    return official


def daiwa_quote(table: str, day: date, code: str, official_name: str, name: str) -> Quote:
    """Read Poppler's layout text. The third column is NAV, the fifth reinvests distributions."""
    require(bool(re.fullmatch(r"[0-9]{4}", code)), "invalid_fund_code")
    rows = [(page, row) for page in table.split("\f") for row in page.splitlines()
            if row.split(maxsplit=1)[:1] == [code]]
    require(len(rows) == 1, "daiwa_fund_not_unique")
    page, row = rows[0]
    lines = page.strip().splitlines()
    require(len(lines) >= 3 and re.findall(r"基準日\s+([0-9]{8})\b", lines[0]) == [day.strftime("%Y%m%d")],
            "daiwa_date_mismatch")
    require(_compact(lines[1]) == "ファンド回次ファンド名称基準価額(円)前日比(円)分配金再投資基準価額(円)純資産総額(億円)",
            "daiwa_columns_changed")
    cells = re.split(r"\s{2,}", row.strip())
    require(len(cells) == 6 and cells[0] == code and _compact(cells[1]) == _compact(official_name),
            "daiwa_identity_mismatch")
    require(bool(re.fullmatch(r"[1-9][0-9]{0,2}(?:,[0-9]{3})*|[1-9][0-9]*", cells[2])),
            "invalid_price")
    return Quote(name, day.isoformat(), cells[2].replace(",", ""), "daiwa_pdf")
