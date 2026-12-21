"""What every section shares: the window, read-only database access, the default locations, tables."""

from __future__ import annotations

import json
import re
import sqlite3
import statistics
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

# scripts/arch_baseline/common.py -> the repository root
REPO_ROOT = Path(__file__).resolve().parents[2]

if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from aiteam import paths  # noqa: E402 - after making the source tree importable
from aiteam.clock import utc_now  # noqa: E402

TESTLOCK_HINT = "testlock run --site local -- python3 scripts/arch_baseline {section}"


@dataclass(frozen=True)
class Window:
    """A run of whole local days, [start, end), the way the baseline report counts "30 days".

    The database stores UTC; ``start_utc`` / ``end_utc`` are its text form, comparable
    with stored timestamps ('YYYY-MM-DD HH:MM:SS.ffffff').
    """

    start: datetime  # local, aware
    end: datetime  # local, aware

    @classmethod
    def ending(cls, until: date | None, days: int) -> Window:
        """``days`` local days ending at the start of ``until`` (default: today)."""
        last = until or utc_now().astimezone().date()
        # A naive local midnight, then astimezone(): each date gets its own offset,
        # so a window across a DST change still starts and ends at local midnight.
        end = datetime.combine(last, time(0)).astimezone()
        start = datetime.combine(last - timedelta(days=days), time(0)).astimezone()
        return cls(start, end)

    def last(self, days: int) -> Window:
        """The final ``days`` local days of this window."""
        return Window.ending(self.end.date(), days)

    @property
    def days(self) -> float:
        return (self.end - self.start).total_seconds() / 86400

    @property
    def start_utc(self) -> str:
        return _utc_text(self.start)

    @property
    def end_utc(self) -> str:
        return _utc_text(self.end)

    @property
    def start_epoch(self) -> float:
        return self.start.timestamp()

    @property
    def end_epoch(self) -> float:
        return self.end.timestamp()

    def label(self) -> str:
        local = f"本机 {self.start:%m-%d %H:%M} 至 {self.end:%m-%d %H:%M}"
        return f"{local}（UTC {self.start_utc[:16]} 至 {self.end_utc[:16]}）"

    def as_dict(self) -> dict:
        return {
            "start_local": self.start.isoformat(),
            "end_local": self.end.isoformat(),
            "start_utc": self.start_utc,
            "end_utc": self.end_utc,
            "days": self.days,
        }


def _utc_text(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def default_db() -> Path:
    """The OS database this machine's API serves."""
    return paths.os_data_dir() / paths.DB_NAME


def open_ro(db: Path) -> sqlite3.Connection:
    """The database, opened read-only: these sections never write."""
    if not db.is_file():
        raise SystemExit(f"数据库不存在: {db}")
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True)


SCRIPT_SUFFIXES = (".py", ".sh")
# Splits a command into words and path parts. A split, not a regex search for "<name>.py":
# such a search backtracks quadratically over long runs of word characters (inline scripts).
_COMMAND_PARTS = re.compile(r"[\s\"'/\\=;|&()`]+")


def script_name(command: str | None) -> str | None:
    """The last .py/.sh file a hook command names ("send_event.py"), or None."""
    for part in reversed(_COMMAND_PARTS.split(command or "")):
        if part.endswith(SCRIPT_SUFFIXES) and len(part) > 3:
            return part
    return None


def md_table(headers: Sequence[str], rows: Iterable[Sequence[object]]) -> str:
    """A Markdown table; cells are stringified (a "|" inside is escaped), None becomes an empty cell."""
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    for row in rows:
        lines.append("| " + " | ".join("" if cell is None else str(cell).replace("|", "\\|") for cell in row) + " |")
    return "\n".join(lines)


def num(value: float | int | None, digits: int = 0) -> str:
    """A number with thousands separators; the empty-cell placeholder for None."""
    if value is None:
        return "—"
    return f"{value:,.{digits}f}"


def ranked(counts: Mapping[str, float], limit: int | None = None) -> str:
    """ "name count、name count" from the largest count down; "无" for none."""
    items = sorted(counts.items(), key=lambda item: -item[1])[:limit]
    return "、".join(f"{name} {num(count)}" for name, count in items) or "无"


def pct(part: float, whole: float, digits: int = 1) -> str:
    return "—" if not whole else f"{100 * part / whole:.{digits}f}%"


def mib(size: float | int | None) -> str:
    return "—" if size is None else f"{size / 1048576:,.1f} MiB"


def gib(size: float | int | None) -> str:
    return "—" if size is None else f"{size / 1073741824:,.2f} GiB"


def quantile(values: Sequence[float], q: float) -> float | None:
    """The q-quantile (0..1) by the inclusive method; None for no values."""
    if not values:
        return None
    if len(values) == 1:
        return float(values[0])
    return statistics.quantiles(sorted(values), n=100, method="inclusive")[max(0, min(98, round(q * 100) - 1))]


def median(values: Sequence[float]) -> float | None:
    return statistics.median(values) if values else None


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
