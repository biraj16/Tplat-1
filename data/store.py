"""
data/store.py

SQLite persistence layer for intraday data.

Three responsibilities:
1. OI snapshots — written every 60 seconds, used for OI change over time
2. Indicator states — written at session close, loaded at next session open
   for warm-starting EMAs/RSI/ATR (avoids cold-start noise)
3. Market Profile + Historical IV — written at session close

Translated from the file-based JSON persistence in:
  - MarketProfileService.cs
  - HistoricalIvService.cs
  - AnalysisService.SaveIndicatorStates()

SQLite replaces JSON files — single file, atomic writes, easy to query.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, date
from pathlib import Path
from typing import Dict, List, Optional

import aiosqlite

from data.models import (
    IndicatorState,
    MarketProfileData,
    TpoInfo,
    VolumeProfileInfo,
)

logger = logging.getLogger(__name__)

# DB file lives in ~/.trading_platform/
DB_PATH = Path.home() / ".trading_platform" / "platform.db"


def _to_utc_naive(dt: datetime) -> datetime:
    """
    Convert any datetime to a UTC-naive datetime for consistent SQLite storage.
    All timestamps in the store are UTC-naive ISO strings — this helper enforces
    that contract so IST-aware or UTC-aware datetimes don't produce silent
    mis-comparisons in SQL WHERE clauses.
    """
    from datetime import timezone
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS oi_snapshots (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    security_id  TEXT    NOT NULL,
    strike       REAL    NOT NULL,
    expiry       TEXT    NOT NULL,
    call_oi      INTEGER NOT NULL DEFAULT 0,
    put_oi       INTEGER NOT NULL DEFAULT 0,
    snapshot_ts  TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_oi_sid_ts
    ON oi_snapshots(security_id, snapshot_ts);

CREATE TABLE IF NOT EXISTS indicator_states (
    key               TEXT PRIMARY KEY,
    short_ema         REAL DEFAULT 0,
    long_ema          REAL DEFAULT 0,
    vwap_short_ema    REAL DEFAULT 0,
    vwap_long_ema     REAL DEFAULT 0,
    rsi_avg_gain      REAL DEFAULT 0,
    rsi_avg_loss      REAL DEFAULT 0,
    atr               REAL DEFAULT 0,
    obv               REAL DEFAULT 0,
    obv_ma            REAL DEFAULT 0,
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS market_profiles (
    security_id   TEXT NOT NULL,
    profile_date  TEXT NOT NULL,
    poc           REAL DEFAULT 0,
    vah           REAL DEFAULT 0,
    val           REAL DEFAULT 0,
    volume_poc    REAL DEFAULT 0,
    tpo_counts    TEXT,
    volume_levels TEXT,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (security_id, profile_date)
);

CREATE TABLE IF NOT EXISTS historical_iv (
    key          TEXT NOT NULL,
    iv_date      TEXT NOT NULL,
    snapshot_iv  REAL NOT NULL,
    created_at   TEXT NOT NULL,
    PRIMARY KEY (key, iv_date)
);

CREATE TABLE IF NOT EXISTS daily_ohlc (
    security_id  TEXT NOT NULL,
    ohlc_date    TEXT NOT NULL,
    open         REAL DEFAULT 0,
    high         REAL DEFAULT 0,
    low          REAL DEFAULT 0,
    close        REAL DEFAULT 0,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (security_id, ohlc_date)
);
"""


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

class Store:
    """
    Async SQLite store for intraday and cross-session persistence.

    Usage:
        store = Store()
        await store.initialise()
        await store.save_oi_snapshot(...)
        await store.load_indicator_state("2885_5")
    """

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self._path = db_path
        self._db: Optional[aiosqlite.Connection] = None

    async def initialise(self) -> None:
        """Create DB file and tables if they don't exist."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(str(self._path))
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(_SCHEMA)
        await self._db.commit()
        logger.info(f"[Store] Initialised at {self._path}")

    async def close(self) -> None:
        if self._db:
            await self._db.close()

    # ------------------------------------------------------------------
    # OI snapshots
    # ------------------------------------------------------------------

    async def save_oi_snapshot(
        self,
        security_id: str,
        expiry: str,
        strike_oi: Dict[float, tuple],   # strike → (call_oi, put_oi)
        ts: Optional[datetime] = None,
    ) -> None:
        """
        Write a batch OI snapshot for all strikes of an instrument.
        Called every 60 seconds by the DataEngine.
        strike_oi format: {50000.0: (12500, 9800), 50050.0: (4200, 6100), ...}
        """
        if not self._db:
            return

        now = _to_utc_naive(ts or datetime.utcnow()).isoformat()
        rows = [
            (security_id, strike, expiry, call_oi, put_oi, now)
            for strike, (call_oi, put_oi) in strike_oi.items()
        ]

        try:
            await self._db.executemany(
                """INSERT INTO oi_snapshots
                   (security_id, strike, expiry, call_oi, put_oi, snapshot_ts)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                rows,
            )
            await self._db.commit()
        except Exception as e:
            logger.error(f"[Store] save_oi_snapshot failed: {e}")

    async def get_oi_history(
        self,
        security_id: str,
        strike: float,
        expiry: str,
        since: datetime,
    ) -> List[dict]:
        """
        Load OI history for a specific strike since a given time.
        Used by OI change analysis — how has OI evolved today?
        """
        if not self._db:
            return []

        try:
            cursor = await self._db.execute(
                """SELECT call_oi, put_oi, snapshot_ts
                   FROM oi_snapshots
                   WHERE security_id = ?
                     AND strike = ?
                     AND expiry = ?
                     AND snapshot_ts >= ?
                   ORDER BY snapshot_ts ASC""",
                (security_id, strike, expiry, _to_utc_naive(since).isoformat()),
            )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            logger.error(f"[Store] get_oi_history failed: {e}")
            return []

    async def purge_old_oi_snapshots(self, keep_days: int = 2) -> None:
        """Remove OI snapshots older than keep_days. Called at session start."""
        if not self._db:
            return
        from datetime import timedelta
        cutoff = (datetime.utcnow() - timedelta(days=keep_days)).isoformat()
        try:
            await self._db.execute(
                "DELETE FROM oi_snapshots WHERE snapshot_ts < ?",
                (cutoff,)
            )
            await self._db.commit()
        except Exception as e:
            logger.error(f"[Store] purge_old_oi_snapshots failed: {e}")

    # ------------------------------------------------------------------
    # Indicator states (warm-start EMAs/RSI/ATR across sessions)
    # ------------------------------------------------------------------

    async def save_indicator_state(
        self,
        key: str,         # "{security_id}_{tf_minutes}" e.g. "2885_5"
        state: IndicatorState,
    ) -> None:
        """
        Persist indicator state at session close.
        Translated from AnalysisService.SaveIndicatorStates()
        """
        if not self._db:
            return

        try:
            await self._db.execute(
                """INSERT OR REPLACE INTO indicator_states
                   (key, short_ema, long_ema, vwap_short_ema, vwap_long_ema,
                    rsi_avg_gain, rsi_avg_loss, atr, obv, obv_ma, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    key,
                    state.last_price_short_ema,
                    state.last_price_long_ema,
                    state.last_vwap_short_ema,
                    state.last_vwap_long_ema,
                    state.last_rsi_avg_gain,
                    state.last_rsi_avg_loss,
                    state.last_atr,
                    state.last_obv,
                    state.last_obv_ma,
                    datetime.utcnow().isoformat(),
                ),
            )
            await self._db.commit()
        except Exception as e:
            logger.error(f"[Store] save_indicator_state failed for {key}: {e}")

    async def load_indicator_state(self, key: str) -> Optional[IndicatorState]:
        """Load persisted indicator state for warm-starting."""
        if not self._db:
            return None

        try:
            cursor = await self._db.execute(
                "SELECT * FROM indicator_states WHERE key = ?", (key,)
            )
            row = await cursor.fetchone()
            if not row:
                return None

            return IndicatorState(
                last_price_short_ema=row["short_ema"],
                last_price_long_ema=row["long_ema"],
                last_vwap_short_ema=row["vwap_short_ema"],
                last_vwap_long_ema=row["vwap_long_ema"],
                last_rsi_avg_gain=row["rsi_avg_gain"],
                last_rsi_avg_loss=row["rsi_avg_loss"],
                last_atr=row["atr"],
                last_obv=row["obv"],
                last_obv_ma=row["obv_ma"],
            )
        except Exception as e:
            logger.error(f"[Store] load_indicator_state failed for {key}: {e}")
            return None

    # ------------------------------------------------------------------
    # Market profiles
    # ------------------------------------------------------------------

    async def save_market_profile(
        self,
        security_id: str,
        profile: MarketProfileData,
    ) -> None:
        """
        Upsert a daily market profile.
        Translated from MarketProfileService.UpdateProfile()
        """
        if not self._db or not profile.tpo:
            return

        tpo_json = json.dumps(profile.tpo_counts) if profile.tpo_counts else None
        vol_json = json.dumps(profile.volume_levels) if profile.volume_levels else None

        try:
            await self._db.execute(
                """INSERT OR REPLACE INTO market_profiles
                   (security_id, profile_date, poc, vah, val, volume_poc,
                    tpo_counts, volume_levels, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    security_id,
                    profile.date.date().isoformat(),
                    profile.tpo.point_of_control,
                    profile.tpo.value_area_high,
                    profile.tpo.value_area_low,
                    profile.volume_profile.volume_poc,
                    tpo_json,
                    vol_json,
                    datetime.utcnow().isoformat(),
                ),
            )
            await self._db.commit()
        except Exception as e:
            logger.error(f"[Store] save_market_profile failed: {e}")

    async def load_market_profiles(
        self,
        security_id: str,
        limit: int = 10,
    ) -> List[MarketProfileData]:
        """
        Load the last N daily profiles for a security.
        Translated from MarketProfileService.GetHistoricalProfiles()
        Profiles older than 3 days have tpo_counts/volume_levels pruned.
        """
        if not self._db:
            return []

        try:
            cursor = await self._db.execute(
                """SELECT * FROM market_profiles
                   WHERE security_id = ?
                   ORDER BY profile_date DESC
                   LIMIT ?""",
                (security_id, limit),
            )
            rows = await cursor.fetchall()
            profiles = []
            cutoff = datetime.utcnow().date()

            for row in rows:
                profile_date = datetime.fromisoformat(row["profile_date"])
                days_ago = (cutoff - profile_date.date()).days

                tpo_counts    = json.loads(row["tpo_counts"])    if row["tpo_counts"]    and days_ago <= 3 else None
                volume_levels = json.loads(row["volume_levels"]) if row["volume_levels"] and days_ago <= 3 else None

                profiles.append(MarketProfileData(
                    date=profile_date,
                    tpo=TpoInfo(
                        point_of_control=row["poc"],
                        value_area_high=row["vah"],
                        value_area_low=row["val"],
                    ),
                    volume_profile=VolumeProfileInfo(
                        volume_poc=row["volume_poc"],
                    ),
                    tpo_counts=tpo_counts,
                    volume_levels=volume_levels,
                ))

            return profiles
        except Exception as e:
            logger.error(f"[Store] load_market_profiles failed: {e}")
            return []

    # ------------------------------------------------------------------
    # Historical IV
    # ------------------------------------------------------------------

    async def record_iv_snapshot(
        self,
        key: str,           # e.g. "NIFTY_ATM_CE"
        current_iv: float,
    ) -> None:
        """
        Record one IV snapshot per day per key.
        Translated from HistoricalIvService.RecordIvSnapshot()
        Idempotent — subsequent calls on the same day are ignored.
        """
        if not self._db or current_iv <= 0:
            return

        today = date.today().isoformat()
        try:
            # Check if today's record already exists
            cursor = await self._db.execute(
                "SELECT 1 FROM historical_iv WHERE key = ? AND iv_date = ?",
                (key, today),
            )
            if await cursor.fetchone():
                return

            await self._db.execute(
                """INSERT INTO historical_iv (key, iv_date, snapshot_iv, created_at)
                   VALUES (?, ?, ?, ?)""",
                (key, today, current_iv, datetime.utcnow().isoformat()),
            )
            await self._db.commit()
        except Exception as e:
            logger.error(f"[Store] record_iv_snapshot failed for {key}: {e}")

    async def get_iv_history(
        self,
        key: str,
        days: int = 90,
    ) -> List[float]:
        """
        Get IV snapshot history for IV rank/percentile calculation.
        Translated from HistoricalIvService.Get90DayIvHistory()
        """
        if not self._db:
            return []

        cutoff = datetime.utcnow().date()
        since = date(cutoff.year, cutoff.month, cutoff.day)
        try:
            cursor = await self._db.execute(
                """SELECT snapshot_iv FROM historical_iv
                   WHERE key = ?
                     AND iv_date >= date(?, ?)
                   ORDER BY iv_date ASC""",
                (key, since.isoformat(), f"-{days} days"),
            )
            rows = await cursor.fetchall()
            return [r["snapshot_iv"] for r in rows]
        except Exception as e:
            logger.error(f"[Store] get_iv_history failed for {key}: {e}")
            return []

    async def prune_iv_history(self, keep_days: int = 90) -> None:
        """Remove IV records older than keep_days."""
        if not self._db:
            return
        try:
            await self._db.execute(
                "DELETE FROM historical_iv WHERE iv_date < date('now', ?)",
                (f"-{keep_days} days",),
            )
            await self._db.commit()
        except Exception as e:
            logger.error(f"[Store] prune_iv_history failed: {e}")

    # ------------------------------------------------------------------
    # Daily OHLC — previous day levels for StructureEngine
    # ------------------------------------------------------------------

    async def save_daily_ohlc(
        self,
        security_id: str,
        ohlc_date: str,          # "YYYY-MM-DD"
        open_: float,
        high: float,
        low: float,
        close: float,
    ) -> None:
        """
        Upsert today's final OHLC at session close.
        StructureEngine reads this at next session open as PDH/PDL/PDC.
        """
        if not self._db:
            return
        now = datetime.utcnow().isoformat()
        try:
            await self._db.execute(
                """INSERT INTO daily_ohlc
                       (security_id, ohlc_date, open, high, low, close, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(security_id, ohlc_date)
                   DO UPDATE SET
                       open=excluded.open, high=excluded.high,
                       low=excluded.low,  close=excluded.close,
                       updated_at=excluded.updated_at""",
                (security_id, ohlc_date, open_, high, low, close, now),
            )
            await self._db.commit()
        except Exception as e:
            logger.error(f"[Store] save_daily_ohlc failed for {security_id}: {e}")

    async def load_previous_day_ohlc(
        self,
        security_id: str,
    ) -> Optional["DailyOhlc"]:
        """
        Load the most recent OHLC row for this instrument — i.e. yesterday's
        session data. Called by StructureEngine at startup to seed PDH/PDL/PDC.
        Returns None on the very first run (no prior data).
        """
        if not self._db:
            return None
        try:
            cursor = await self._db.execute(
                """SELECT ohlc_date, open, high, low, close
                     FROM daily_ohlc
                    WHERE security_id = ?
                    ORDER BY ohlc_date DESC
                    LIMIT 1""",
                (security_id,),
            )
            row = await cursor.fetchone()
            if not row:
                return None
            from data.models import DailyOhlc
            return DailyOhlc(
                date=row["ohlc_date"],
                open=row["open"],
                high=row["high"],
                low=row["low"],
                close=row["close"],
            )
        except Exception as e:
            logger.error(f"[Store] load_previous_day_ohlc failed for {security_id}: {e}")
            return None
