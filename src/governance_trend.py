"""Fleet risk and verdict-pressure trend, computed from core.agent_state.

The Risk tab and the fleet snapshot share the eligibility rule for
``governance.risk.mean.7d``. Each chart point covers seven UTC calendar days.
The snapshot uses a trailing 168 hours. Coverage counts include check-ins
without a score, which still contribute to guide and pause totals.

The live table is not an archive: retention thins rows older than about ten
weeks. The window is therefore capped at ``MAX_WINDOW_DAYS`` so that every
point's trailing week lies inside retained history. Chronicler's scrape remains
the long-horizon record for a deployment that runs it.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from src.db.mixins.state import fetch_daily_governance_trend_rows

TRAILING_DAYS = 7
MAX_WINDOW_DAYS = 60
MIN_WINDOW_DAYS = 7


def clamp_window(days: Any) -> int:
    try:
        d = int(days)
    except (TypeError, ValueError):
        d = MAX_WINDOW_DAYS
    return max(MIN_WINDOW_DAYS, min(d, MAX_WINDOW_DAYS))


def rolling_series(
    daily: Iterable[Mapping[str, Any]], *, window_days: int, today: date
) -> dict[str, list[dict[str, Any]]]:
    """Turn per-day sums into seven-calendar-day series, one point per day.

    ``daily`` rows carry ``day`` (a UTC date), ``risk_sum``, ``risk_n``,
    ``unscored``, ``guide`` and ``pause``. Each point aggregates the seven UTC calendar days
    ending on its date. That differs from Chronicler's exact ``now() - 7 days``
    window in one place: the last point ends on ``today``, which is only
    partly elapsed, so it covers six full days plus today so far rather than
    a full 168 hours. The response ``note`` and the Risk view say so. A day
    whose window holds no risk readings gets no risk point rather than a zero.
    """
    by_day = {row["day"]: row for row in daily}
    risk: list[dict[str, Any]] = []
    coverage: list[dict[str, Any]] = []
    guide: list[dict[str, Any]] = []
    pause: list[dict[str, Any]] = []
    for offset in range(window_days - 1, -1, -1):
        end = today - timedelta(days=offset)
        r_sum = 0.0
        r_n = unscored = g = p = 0
        for back in range(TRAILING_DAYS):
            row = by_day.get(end - timedelta(days=back))
            if not row:
                continue
            r_sum += float(row["risk_sum"] or 0.0)
            r_n += int(row["risk_n"] or 0)
            unscored += int(row.get("unscored", 0))
            g += int(row["guide"] or 0)
            p += int(row["pause"] or 0)
        ts = f"{end.isoformat()}T00:00:00Z"
        coverage.append({"ts": ts, "scored": r_n, "unscored": unscored})
        if r_n:
            risk.append({"ts": ts, "value": round(r_sum / r_n, 4)})
        guide.append({"ts": ts, "value": g})
        pause.append({"ts": ts, "value": p})
    return {"risk": risk, "risk_coverage": coverage, "guide": guide, "pause": pause}


async def query_governance_trend(conn, *, window_days: int, now: datetime | None = None) -> dict[str, Any]:
    """Read the daily sums for the window plus its first trailing week."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(timezone.utc).date()
    first = today - timedelta(days=window_days - 1 + TRAILING_DAYS - 1)
    since = datetime(first.year, first.month, first.day, tzinfo=timezone.utc)
    rows = await fetch_daily_governance_trend_rows(conn, since)
    series = rolling_series([dict(r) for r in rows], window_days=window_days, today=today)
    return {
        "success": True,
        "schema": "governance.trend.v1",
        "window_days": window_days,
        "trailing_days": TRAILING_DAYS,
        "source": "core.agent_state",
        "window_kind": "utc_calendar_days",
        "note": (
            "Each point aggregates non-synthetic check-ins over the seven UTC "
            "calendar days ending on its date; the latest point includes the "
            "current, partial day. Risk excludes missing scores and zero placeholders "
            "tagged insufficient_reading. Measured zeros count. Each risk_coverage "
            "point counts scored and unscored check-ins, even in weeks with no mean. "
            "Pause counts are verdicts produced, not "
            "interventions delivered. The window is capped at "
            f"{MAX_WINDOW_DAYS} days because retention thins older rows."
        ),
        **series,
    }
