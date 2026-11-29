"""Read-only remote MCP server (Streamable HTTP) over the HealthSync Postgres DB.

Auth: every request except GET /healthz needs `Authorization: Bearer $MCP_TOKEN`.
DB: connect with a SELECT-only role (MCP_DATABASE_URL).
"""
from __future__ import annotations

import hmac
import os
import statistics
from datetime import date, datetime, timedelta, timezone
from typing import Any

import psycopg
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from psycopg.rows import dict_row

DB_URL = os.environ["MCP_DATABASE_URL"]
TOKEN = os.environ["MCP_TOKEN"]
TZ = os.environ.get("MCP_TIMEZONE", "Europe/London")
PORT = int(os.environ.get("MCP_PORT", "8090"))

mcp = FastMCP(
    "healthsync-coach",
    stateless_http=True,
    json_response=True,
    host="0.0.0.0",
    port=PORT,
    # Bearer auth is enforced below; Host-header allow-listing would break tunnel hostnames.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

ASLEEP_STAGES = ("asleep_core", "asleep_deep", "asleep_rem", "asleep_unspecified")


def q(sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
    with psycopg.connect(DB_URL, row_factory=dict_row) as conn:
        return list(conn.execute(sql, params).fetchall())


def _today() -> date:
    return q("SELECT (now() AT TIME ZONE %s)::date AS d", (TZ,))[0]["d"]


def _r(x: float | None, n: int = 1) -> float | None:
    return None if x is None else round(float(x), n)


def _daily_avg(mtype: str, days: int) -> dict[str, float]:
    rows = q(
        """SELECT (start_at AT TIME ZONE %(tz)s)::date AS d, avg(value) AS v
           FROM health_metrics
           WHERE type = %(t)s AND start_at >= now() - make_interval(days => %(days)s)
           GROUP BY 1 ORDER BY 1""",
        {"tz": TZ, "t": mtype, "days": days},
    )
    return {str(r["d"]): float(r["v"]) for r in rows}


def _sleep_by_night(days: int) -> list[dict[str, Any]]:
    """Group sleep_analysis segments by wake-up date; use the single source with the most asleep time."""
    rows = q(
        """SELECT (end_at AT TIME ZONE %(tz)s)::date AS night, source_name,
                  metadata->>'sleep_stage' AS stage, sum(value) AS secs,
                  min(start_at) AS first_start, max(end_at) AS last_end
           FROM health_metrics
           WHERE type = 'sleep_analysis' AND end_at >= now() - make_interval(days => %(days)s)
           GROUP BY 1, 2, 3 ORDER BY 1""",
        {"tz": TZ, "days": days + 1},
    )
    nights: dict[str, dict[str, dict[str, Any]]] = {}
    for r in rows:
        src = nights.setdefault(str(r["night"]), {}).setdefault(
            r["source_name"], {"stages": {}, "start": r["first_start"], "end": r["last_end"]}
        )
        src["stages"][r["stage"] or "unknown"] = float(r["secs"])
        src["start"] = min(src["start"], r["first_start"])
        src["end"] = max(src["end"], r["last_end"])
    out = []
    for night, sources in sorted(nights.items()):
        best_name, best = max(
            sources.items(), key=lambda kv: sum(kv[1]["stages"].get(s, 0) for s in ASLEEP_STAGES)
        )
        st = best["stages"]
        asleep = sum(st.get(s, 0) for s in ASLEEP_STAGES)
        out.append(
            {
                "night": night,
                "source": best_name,
                "asleep_hours": _r(asleep / 3600, 2),
                "in_bed_hours": _r(st.get("in_bed", 0) / 3600, 2) if "in_bed" in st else None,
                "core_hours": _r(st.get("asleep_core", 0) / 3600, 2),
                "deep_hours": _r(st.get("asleep_deep", 0) / 3600, 2),
                "rem_hours": _r(st.get("asleep_rem", 0) / 3600, 2),
                "unspecified_hours": _r(st.get("asleep_unspecified", 0) / 3600, 2),
                "awake_hours": _r(st.get("awake", 0) / 3600, 2),
                "sleep_start": best["start"].isoformat(),
                "sleep_end": best["end"].isoformat(),
            }
        )
    return out


def _baseline(series: dict[str, float], ref: date, window: int, exclude_ref: bool = True) -> float | None:
    vals = [
        v
        for d, v in series.items()
        if (ref - timedelta(days=window)) <= date.fromisoformat(d) < ref + timedelta(days=0 if exclude_ref else 1)
    ]
    return _r(statistics.fmean(vals)) if vals else None


@mcp.tool()
def get_daily_recovery_summary(day: str | None = None) -> dict[str, Any]:
    """Recovery snapshot for a local date (YYYY-MM-DD, default today): last night's sleep
    (duration + stages), HRV SDNN (ms) and resting HR (bpm) vs 7-day and 30-day baselines
    (baselines exclude the day itself), with % deltas. Missing data is returned as null."""
    ref = date.fromisoformat(day) if day else _today()
    hrv = _daily_avg("hrv_sdnn", 45)
    rhr = _daily_avg("resting_heart_rate", 45)
    sleep = {n["night"]: n for n in _sleep_by_night(45)}

    def block(series: dict[str, float]) -> dict[str, Any]:
        cur = series.get(str(ref))
        b7, b30 = _baseline(series, ref, 7), _baseline(series, ref, 30)
        pct = lambda b: None if cur is None or not b else _r((cur - b) / b * 100)  # noqa: E731
        return {"today": _r(cur), "baseline_7d": b7, "baseline_30d": b30,
                "delta_vs_7d_pct": pct(b7), "delta_vs_30d_pct": pct(b30)}

    asleep7 = [n["asleep_hours"] for d, n in sleep.items()
               if ref - timedelta(days=7) <= date.fromisoformat(d) < ref and n["asleep_hours"]]
    return {
        "date": str(ref),
        "sleep_last_night": sleep.get(str(ref)),
        "sleep_7d_avg_asleep_hours": _r(statistics.fmean(asleep7), 2) if asleep7 else None,
        "hrv_sdnn_ms": block(hrv),
        "resting_hr_bpm": block(rhr),
        "note": "HRV is Apple SDNN (not RMSSD). Higher HRV / lower RHR than baseline = better recovery.",
    }


@mcp.tool()
def get_hrv_rhr_trends(days: int = 30) -> dict[str, Any]:
    """Daily HRV SDNN (ms, mean of day's samples) and resting HR (bpm) for the last N days (max 180),
    plus 7-day rolling mean."""
    days = max(1, min(days, 180))
    hrv, rhr = _daily_avg("hrv_sdnn", days), _daily_avg("resting_heart_rate", days)
    all_days = sorted(set(hrv) | set(rhr))
    rows = []
    for i, d in enumerate(all_days):
        def roll(s: dict[str, float]) -> float | None:
            vals = [s[x] for x in all_days[max(0, i - 6): i + 1] if x in s]
            return _r(statistics.fmean(vals)) if vals else None
        rows.append({"date": d, "hrv_sdnn_ms": _r(hrv.get(d)), "hrv_7d_mean": roll(hrv),
                     "resting_hr_bpm": _r(rhr.get(d)), "rhr_7d_mean": roll(rhr)})
    return {"days": days, "rows": rows}


@mcp.tool()
def get_sleep_history(days: int = 14) -> dict[str, Any]:
    """Per-night sleep (grouped by wake-up date): asleep/in-bed hours and core/deep/REM/awake hours. Max 90 days."""
    days = max(1, min(days, 90))
    return {"days": days, "nights": _sleep_by_night(days)[-days:]}


@mcp.tool()
def get_recent_workouts(days: int = 14, limit: int = 20, activity_type: str | None = None) -> dict[str, Any]:
    """Recent workouts newest first: type, start, duration, distance, energy, avg/max HR, and for
    each workout avg/max cycling power (W), avg cadence (rpm) and avg HR computed from samples in its window."""
    limit = max(1, min(limit, 100))
    rows = q(
        """SELECT id, activity_type, start_at, end_at, duration_seconds, distance_meters,
                  active_energy_kcal, total_energy_kcal, source_name, metadata
           FROM health_workouts
           WHERE start_at >= now() - make_interval(days => %(days)s)
             AND (%(a)s::text IS NULL OR activity_type = %(a)s)
           ORDER BY start_at DESC LIMIT %(lim)s""",
        {"days": max(1, min(days, 365)), "a": activity_type, "lim": limit},
    )
    out = []
    for w in rows:
        stats = q(
            """SELECT type, avg(value) AS avg, max(value) AS max, count(*) AS n FROM health_metrics
               WHERE type IN ('cycling_power','cycling_cadence','heart_rate')
                 AND start_at >= %s AND end_at <= %s GROUP BY type""",
            (w["start_at"], w["end_at"]),
        )
        s = {r["type"]: r for r in stats}
        md = w["metadata"] or {}
        item = {
            "activity_type": w["activity_type"],
            "start": w["start_at"].isoformat(),
            "duration_min": _r(w["duration_seconds"] / 60),
            "distance_km": _r(w["distance_meters"] / 1000, 2) if w["distance_meters"] else None,
            "active_kcal": _r(w["active_energy_kcal"], 0),
            "avg_hr_bpm": _r(float(md["average_heart_rate_bpm"])) if md.get("average_heart_rate_bpm") else _r(s.get("heart_rate", {}).get("avg")),
            "max_hr_bpm": _r(float(md["max_heart_rate_bpm"])) if md.get("max_heart_rate_bpm") else _r(s.get("heart_rate", {}).get("max")),
            "avg_power_w": _r(s.get("cycling_power", {}).get("avg")),
            "max_power_w": _r(s.get("cycling_power", {}).get("max")),
            "avg_cadence_rpm": _r(s.get("cycling_cadence", {}).get("avg")),
            "workout_effort_score": md.get("workout_effort_score"),
            "source": w["source_name"],
        }
        out.append(item)
    return {"count": len(out), "workouts": out}


@mcp.tool()
def query_metric(type: str, start: str, end: str, aggregate: str = "raw", limit: int = 500) -> dict[str, Any]:
    """Query one metric type (see list_metric_types, e.g. hrv_sdnn, heart_rate, vo2_max, cycling_power)
    between ISO dates/datetimes [start, end]. aggregate='raw' returns samples newest first (max 2000);
    aggregate='daily' returns per-local-day avg/min/max/count/sum."""
    limit = max(1, min(limit, 2000))
    if aggregate == "daily":
        rows = q(
            """SELECT (start_at AT TIME ZONE %(tz)s)::date AS day, avg(value) AS avg, min(value) AS min,
                      max(value) AS max, sum(value) AS sum, count(*) AS n, max(unit) AS unit
               FROM health_metrics WHERE type = %(t)s AND start_at >= %(s)s::timestamptz AND start_at <= %(e)s::timestamptz
               GROUP BY 1 ORDER BY 1 DESC LIMIT %(l)s""",
            {"tz": TZ, "t": type, "s": start, "e": end, "l": limit},
        )
        return {"type": type, "aggregate": "daily", "rows": [
            {"date": str(r["day"]), "avg": _r(r["avg"], 3), "min": _r(r["min"], 3), "max": _r(r["max"], 3),
             "sum": _r(r["sum"], 3), "count": r["n"], "unit": r["unit"]} for r in rows]}
    rows = q(
        """SELECT start_at, end_at, value, unit, source_name FROM health_metrics
           WHERE type = %s AND start_at >= %s::timestamptz AND start_at <= %s::timestamptz
           ORDER BY start_at DESC LIMIT %s""",
        (type, start, end, limit),
    )
    return {"type": type, "aggregate": "raw", "count": len(rows), "rows": [
        {"start": r["start_at"].isoformat(), "end": r["end_at"].isoformat(), "value": r["value"],
         "unit": r["unit"], "source": r["source_name"]} for r in rows]}


@mcp.tool()
def list_metric_types() -> dict[str, Any]:
    """All metric types present in the database with sample count, earliest/latest timestamp and unit,
    plus workout activity types and the last sync time."""
    m = q("""SELECT type, count(*) AS n, min(start_at) AS first, max(end_at) AS latest, max(unit) AS unit
             FROM health_metrics GROUP BY type ORDER BY max(end_at) DESC""")
    w = q("""SELECT activity_type, count(*) AS n, max(start_at) AS latest FROM health_workouts
             GROUP BY 1 ORDER BY 3 DESC""")
    s = q("SELECT max(received_at) AS last FROM sync_batches")
    return {
        "last_sync_received_at": s[0]["last"].isoformat() if s and s[0]["last"] else None,
        "metric_types": [{"type": r["type"], "samples": r["n"], "first": r["first"].isoformat(),
                          "latest": r["latest"].isoformat(), "unit": r["unit"]} for r in m],
        "workout_types": [{"activity_type": r["activity_type"], "count": r["n"],
                           "latest": r["latest"].isoformat()} for r in w],
        "now_utc": datetime.now(timezone.utc).isoformat(),
    }


class AuthMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["path"] == "/healthz":
            return await self._reply(send, 200, b"ok")
        auth = dict(scope["headers"]).get(b"authorization", b"").decode()
        supplied = auth[7:] if auth.startswith("Bearer ") else ""
        if not hmac.compare_digest(supplied.encode(), TOKEN.encode()):
            return await self._reply(send, 401, b'{"error":"unauthorized"}', [(b"www-authenticate", b"Bearer")])
        return await self.app(scope, receive, send)

    @staticmethod
    async def _reply(send, status, body, extra=()):
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"), *extra]})
        await send({"type": "http.response.body", "body": body})


if __name__ == "__main__":
    uvicorn.run(AuthMiddleware(mcp.streamable_http_app()), host="0.0.0.0", port=PORT, proxy_headers=True)
