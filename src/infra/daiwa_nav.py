"""Read only the official public-fund PDF linked from Daiwa's current home page."""
from datetime import date
import json
import os
import re
import shutil
import subprocess
import urllib.request

from src.domain.fund_nav import daiwa_pdf_url
from src.domain.fund_price_fallback import require

_HOME = "https://www.daiwa-am.co.jp/"


class _Direct(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _get(url: str, limit: int) -> bytes:
    with urllib.request.build_opener(_Direct).open(url, timeout=10) as response:
        require(response.geturl() == url and response.status == 200, "unexpected_daiwa_response")
        length = response.headers.get("Content-Length")
        raw = response.read(limit + 1)
    require(0 < len(raw) <= limit and (length is None or length.strip() == str(len(raw))),
            "invalid_daiwa_size")
    return raw


def layout(pdf: bytes) -> str:
    require(pdf.startswith(b"%PDF-") and len(pdf) <= 8_000_000, "invalid_daiwa_document")
    executable = shutil.which("pdftotext", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin")
    require(bool(executable), "pdftotext_unavailable")
    result = subprocess.run([executable, "-layout", "-enc", "UTF-8", "-", "-"], input=pdf,
                            env={"LC_ALL": "C"},
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=True)
    return result.stdout.decode()


def fetch_table(day: date) -> str:
    url = daiwa_pdf_url(_get(_HOME, 2_000_000).decode(), day)
    return layout(_get(url, 8_000_000))


def configured_funds(assets):
    """The private allowlist binds application names to issuer IDs and full names."""
    raw = os.environ.get("CAPTION_DAIWA_FUNDS")
    if not raw:
        return {}

    def unique(items):
        require(len(dict(items)) == len(items), "duplicate_daiwa_setting")
        return dict(items)

    rules = json.loads(raw, object_pairs_hook=unique)
    require(isinstance(rules, dict), "invalid_daiwa_settings")
    selected = {}
    for asset in assets:
        name = asset["name"]
        if name not in rules:
            continue
        rule = rules[name]
        require(isinstance(rule, dict) and set(rule) == {"code", "official_name"}
                and isinstance(rule["code"], str) and re.fullmatch(r"[0-9]{4}", rule["code"])
                and isinstance(rule["official_name"], str) and rule["official_name"].strip()
                and name not in selected and asset["asset_class"] == "MUTUAL_FUNDS"
                and asset["currency"] == "JPY"
                and asset["csv_url"] == _HOME + "funds/detail/csv_out.php?code=" + rule["code"],
                "daiwa_configuration_mismatch")
        selected[name] = rule
    require(set(selected) == set(rules), "daiwa_configuration_mismatch")
    require(len({r["code"] for r in selected.values()}) == len(selected), "duplicate_daiwa_code")
    return selected
