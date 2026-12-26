"""Serialize NAV publishers across the daily process and the local API worker."""
from collections import defaultdict
from contextlib import contextmanager, nullcontext
import csv
import fcntl
import io
import os
from pathlib import Path

from src.domain.fund_nav import Quote, merge_quotes
from src.domain.fund_price_fallback import require
from src.infra.market_units_input_repository import _replace_bytes


def _read(file: Path, name: str) -> dict[str, Quote]:
    require(not file.is_symlink(), "invalid_history_path")
    if not file.exists():
        return {}
    with file.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream, strict=True)
        require(rows.fieldnames in (["基準日", "基準価額"], ["基準日", "基準価額", "取得元"]),
                "invalid_history_columns")
        history = {}
        for row in rows:
            require(None not in row and row["基準日"] not in history, "invalid_history_row")
            history[row["基準日"]] = Quote(name, row["基準日"], row["基準価額"], row.get("取得元", "csv"))
    return history


def _encode(points: dict[str, Quote]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["基準日", "基準価額", "取得元"])
    writer.writerows([day, points[day].price, points[day].source] for day in sorted(points))
    return buf.getvalue().encode()


@contextmanager
def _writer(root: Path):
    root.mkdir(exist_ok=True, parents=True)
    fd = os.open(root / ".nav.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def save_quotes(directory, points: list[Quote], *, dry_run=False, before_write=None) -> int:
    """Check every conflict before publication. A retry adds only missing dates."""
    root = Path(directory)
    require(not root.is_symlink(), "invalid_history_path")
    pending = defaultdict(list)
    for point in points:
        pending[point.name].append(point)
    additions = 0
    writes = {}
    with nullcontext() if dry_run else _writer(root):
        for name, quotes in pending.items():
            path = root / (name + ".csv")
            old = _read(path, name)
            combined = merge_quotes(old, quotes)
            if len(combined) != len(old):
                additions += len(combined) - len(old)
                writes[path] = _encode(combined)
        if not dry_run:
            if before_write is not None:
                before_write()
            for path, raw in writes.items():
                _replace_bytes(path, raw)
                require(path.read_bytes() == raw, "nav_history_readback_failed")
    return additions
