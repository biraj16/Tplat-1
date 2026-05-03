"""
analysis/structure_engine.py

StructureEngine — the foundation of the buyer strategy.

Maintains a live map of structural price levels for each instrument:
  - PRIOR SESSION  : PDH, PDL, PDC loaded from SQLite at open
                     Previous session VAH / VAL / POC from market_profiles
  - INTRADAY       : OR high/low (from OpeningRangeModule),
                     live 3m + 15m swing highs/lows,
                     consolidation / chop zone detection
  - OI-DERIVED     : Call wall / put wall (context only — not entry triggers,
                     as per sellers' own admission that OI is lagging)

Publishes StructureUpdateEvent on every meaningful level change.
GammaTrapDetector and ChopBreakoutDetector subscribe to that event.

Design rationale
----------------
The seller panel explicitly confirmed that OI data is delayed by several
minutes intraday. The StructureEngine therefore treats price-action levels
(swing highs/lows, chop zones, prior-day OHLC) as the primary entry triggers,
and OI walls purely as context overlays on the chart.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from zoneinfo import ZoneInfo

from data.events import CandleClosedEvent, ChainUpdateEvent, EventBus, SessionEvent, StructureUpdateEvent
from data.models import (
    BuyerSignalType,
    Candle,
    DailyOhlc,
    MarketPhase,
    OptionChainSnapshot,
    StructureLevel,
    StructureLevelType,
    StructureSnapshot,
)
from data.state import StateManager
from data.store import Store
from config.settings import InstrumentConfig, StructureSettings

IST = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger(__name__)

# ------------------------------------------------------------------
# Tuning constants
# ------------------------------------------------------------------
# Constants are loaded from StructureSettings at __init__ time.
# Do not add new module-level tuning constants here — add them to settings.py.


class StructureEngine:
    """
    Subscriber to CandleClosedEvent, ChainUpdateEvent, SessionEvent.
    Maintains and publishes StructureSnapshot for each instrument.
    """

    def __init__(
        self,
        bus: EventBus,
        state: StateManager,
        store: Store,
        cfg: StructureSettings = None,
    ) -> None:
        self._bus   = bus
        self._state = state
        self._store = store
        self._cfg   = cfg or StructureSettings()

        # Per-instrument level maps  {security_id → StructureSnapshot}
        self._snapshots: Dict[str, StructureSnapshot] = {}

        # Candle history for swing detection  {security_id → {tf → [Candle]}}
        self._candles: Dict[str, Dict[int, List[Candle]]] = {}

        # Previous day OHLC loaded at session open  {security_id → DailyOhlc}
        self._prev_ohlc: Dict[str, DailyOhlc] = {}

        # Session open state (for saving today's OHLC at close)
        self._session_open_price: Dict[str, float] = {}

        # Register on event bus
        bus.subscribe(CandleClosedEvent,  self._on_candle_closed)
        bus.subscribe(ChainUpdateEvent,   self._on_chain_update)
        bus.subscribe(SessionEvent,       self._on_session_event)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def initialise(
        self,
        instruments: List[InstrumentConfig],
    ) -> None:
        """
        Load prior-session levels for all instruments.
        Called once from DataEngine.start() after state initialisation.
        """
        for cfg in instruments:
            snap = StructureSnapshot(
                security_id=cfg.security_id,
                symbol=cfg.symbol,
                timestamp=datetime.now(IST),
            )
            self._snapshots[cfg.security_id] = snap
            self._candles[cfg.security_id]   = {3: [], 15: []}

            # Load PDH / PDL / PDC
            prev = await self._store.load_previous_day_ohlc(cfg.security_id)
            if prev:
                self._prev_ohlc[cfg.security_id] = prev
                self._seed_prior_session_levels(snap, prev)
                logger.info(
                    f"[StructureEngine] {cfg.symbol} prior day: "
                    f"H={prev.high} L={prev.low} C={prev.close}"
                )
            else:
                logger.info(
                    f"[StructureEngine] {cfg.symbol} — no prior-day data yet "
                    f"(first run). Levels will build intraday."
                )

            # Load previous session VAH / VAL / POC from market_profiles
            profiles = await self._store.load_market_profiles(cfg.security_id)
            if profiles:
                yesterday = profiles[-1]   # most recent completed session
                self._add_or_update(snap, StructureLevel(
                    level_type=StructureLevelType.PREV_SESSION_VAH,
                    price=yesterday.vah,
                    formed_at=datetime.now(IST),
                    strength=2,
                ))
                self._add_or_update(snap, StructureLevel(
                    level_type=StructureLevelType.PREV_SESSION_VAL,
                    price=yesterday.val,
                    formed_at=datetime.now(IST),
                    strength=2,
                ))
                self._add_or_update(snap, StructureLevel(
                    level_type=StructureLevelType.PREV_SESSION_POC,
                    price=yesterday.poc,
                    formed_at=datetime.now(IST),
                    strength=2,
                ))
                logger.info(
                    f"[StructureEngine] {cfg.symbol} prev session — "
                    f"VAH={yesterday.vah} VAL={yesterday.val} POC={yesterday.poc}"
                )

    def get_snapshot(self, security_id: str) -> Optional[StructureSnapshot]:
        return self._snapshots.get(security_id)

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    async def _on_candle_closed(self, event: CandleClosedEvent) -> None:
        if event.tf_minutes not in (3, 15):
            return
        snap = self._snapshots.get(event.security_id)
        state = self._state.get(event.security_id)
        if not snap or not state:
            return

        tf = event.tf_minutes
        candle_buf = self._candles[event.security_id][tf]

        # Add latest closed candle to buffer
        completed = state.candles[tf]
        if not completed:
            return
        last_candle = completed[-1]
        candle_buf.append(last_candle)

        changed = False

        # --- Opening Range levels (from state, set by OpeningRangeModule) ---
        if state.ib_high and state.ib_low:
            changed |= self._add_or_update(snap, StructureLevel(
                level_type=StructureLevelType.OR_HIGH,
                price=state.ib_high,
                timeframe=0,
                strength=2,
            ))
            changed |= self._add_or_update(snap, StructureLevel(
                level_type=StructureLevelType.OR_LOW,
                price=state.ib_low,
                timeframe=0,
                strength=2,
            ))

        # --- Swing high / low detection ---
        if len(candle_buf) >= (self._cfg.swing_lookback_3m * 2 + 1):
            lookback = self._cfg.swing_lookback_3m if tf == 3 else self._cfg.swing_lookback_15m
            new_swings = self._detect_swings(candle_buf, tf, lookback)
            for lv in new_swings:
                changed |= self._add_or_update(snap, lv)

        # --- Chop zone detection (3m only) ---
        if tf == 3:
            chop = self._detect_chop(candle_buf)
            if chop != (snap.chop_high, snap.chop_low):
                snap.chop_high, snap.chop_low = chop
                changed = True
                if chop[0] and chop[1]:
                    snap.chop_candle_count = self._count_chop_candles(candle_buf)
                    self._add_or_update(snap, StructureLevel(
                        level_type=StructureLevelType.CONSOL_HIGH,
                        price=chop[0],
                        timeframe=3,
                        formed_at=datetime.now(IST),
                    ))
                    self._add_or_update(snap, StructureLevel(
                        level_type=StructureLevelType.CONSOL_LOW,
                        price=chop[1],
                        timeframe=3,
                        formed_at=datetime.now(IST),
                    ))
                else:
                    # Chop zone cleared — reset count so detector gate cannot
                    # pass on a stale count from a previous consolidation
                    snap.chop_candle_count = 0

        # --- 15m trend direction ---
        if tf == 15:
            new_trend = self._calc_trend_15m(candle_buf)
            if new_trend != snap.trend_15m:
                snap.trend_15m = new_trend
                changed = True

        # --- Mark breached levels ---
        ltp = state.result.ltp
        if ltp:
            self._mark_breaches(snap, ltp)

        if changed:
            snap.timestamp = datetime.now(IST)
            await self._bus.publish(StructureUpdateEvent(snapshot=snap))

    async def _on_chain_update(self, event: ChainUpdateEvent) -> None:
        """Update OI-derived context levels (call wall / put wall)."""
        snap = self._get_snap_by_symbol(event.snapshot.underlying_symbol)
        if not snap:
            return

        # Call wall = strike with highest call OI above current price
        # Put wall  = strike with highest put OI below current price
        ltp = event.snapshot.underlying_ltp
        rows = event.snapshot.rows

        call_wall = max(
            (r for r in rows if r.strike_price > ltp),
            key=lambda r: r.call.oi,
            default=None,
        )
        put_wall = max(
            (r for r in rows if r.strike_price < ltp),
            key=lambda r: r.put.oi,
            default=None,
        )

        changed = False
        if call_wall:
            changed |= self._add_or_update(snap, StructureLevel(
                level_type=StructureLevelType.CALL_WALL,
                price=call_wall.strike_price,
                strength=1,
            ))
        if put_wall:
            changed |= self._add_or_update(snap, StructureLevel(
                level_type=StructureLevelType.PUT_WALL,
                price=put_wall.strike_price,
                strength=1,
            ))

        if changed:
            snap.timestamp = datetime.now(IST)
            await self._bus.publish(StructureUpdateEvent(snapshot=snap))

    async def _on_session_event(self, event: SessionEvent) -> None:
        if event.event_type == "CLOSE":
            await self._persist_today_ohlc()
        elif event.event_type == "OPEN":
            # Clear broken levels from yesterday
            for snap in self._snapshots.values():
                snap.levels = [lv for lv in snap.levels if not lv.is_broken]

    # ------------------------------------------------------------------
    # Level management helpers
    # ------------------------------------------------------------------

    def _seed_prior_session_levels(
        self,
        snap: StructureSnapshot,
        prev: DailyOhlc,
    ) -> None:
        """Add PDH / PDL / PDC as unbreakable context levels."""
        for level_type, price in (
            (StructureLevelType.PREV_DAY_HIGH,  prev.high),
            (StructureLevelType.PREV_DAY_LOW,   prev.low),
            (StructureLevelType.PREV_DAY_CLOSE, prev.close),
        ):
            if price:
                self._add_or_update(snap, StructureLevel(
                    level_type=level_type,
                    price=price,
                    timeframe=0,
                    formed_at=datetime.now(IST),
                    strength=3,   # prior-session levels are highest strength
                ))

    # Level types that can accumulate multiple entries (up to self._cfg.max_swing_levels)
    _MULTI_TYPES = {
        StructureLevelType.SWING_HIGH,
        StructureLevelType.SWING_LOW,
    }

    def _add_or_update(
        self,
        snap: StructureSnapshot,
        new_lv: StructureLevel,
    ) -> bool:
        """
        Upsert a level into the snapshot.

        Singular types (OR, PDH, chop zone, etc.): one entry per type,
        overwritten when the price moves by > 1 pt.

        Swing types (SWING_HIGH / SWING_LOW): accumulate up to
        self._cfg.max_swing_levels entries per side, ordered newest-first.
        Duplicate prices within 1 pt are ignored.
        When the list exceeds self._cfg.max_swing_levels the oldest entry is dropped.

        Returns True if anything changed.
        """
        if new_lv.level_type in self._MULTI_TYPES:
            # Deduplicate by price proximity
            same_type = [
                lv for lv in snap.levels
                if lv.level_type == new_lv.level_type
            ]
            if any(abs(lv.price - new_lv.price) < 1.0 for lv in same_type):
                return False   # already have this level

            # Insert newest-first
            snap.levels.insert(0, new_lv)

            # Trim oldest entries beyond self._cfg.max_swing_levels per side
            all_of_type = [
                lv for lv in snap.levels
                if lv.level_type == new_lv.level_type
            ]
            if len(all_of_type) > self._cfg.max_swing_levels:
                oldest = all_of_type[-1]
                snap.levels.remove(oldest)

            return True

        # Singular type — find and overwrite or append
        for i, lv in enumerate(snap.levels):
            if lv.level_type == new_lv.level_type:
                if abs(lv.price - new_lv.price) < 1.0:
                    return False   # no meaningful change
                snap.levels[i] = new_lv
                return True
        snap.levels.append(new_lv)
        return True

    def _mark_breaches(
        self,
        snap: StructureSnapshot,
        ltp: float,
    ) -> None:
        """
        Mark intraday levels as broken when price closes beyond them.
        Prior-session levels (PDH/PDL/PDC/VAH/VAL/POC) are never marked
        broken — they remain as context even after being crossed.
        """
        persistent_types = {
            StructureLevelType.PREV_DAY_HIGH,
            StructureLevelType.PREV_DAY_LOW,
            StructureLevelType.PREV_DAY_CLOSE,
            StructureLevelType.PREV_SESSION_VAH,
            StructureLevelType.PREV_SESSION_VAL,
            StructureLevelType.PREV_SESSION_POC,
        }
        margin = ltp * self._cfg.breach_margin_pct
        for lv in snap.levels:
            if lv.level_type in persistent_types or lv.is_broken:
                continue
            if lv.level_type in (
                StructureLevelType.SWING_HIGH,
                StructureLevelType.OR_HIGH,
                StructureLevelType.CONSOL_HIGH,
                StructureLevelType.CALL_WALL,
            ):
                if ltp > lv.price + margin:
                    lv.is_broken = True
            elif lv.level_type in (
                StructureLevelType.SWING_LOW,
                StructureLevelType.OR_LOW,
                StructureLevelType.CONSOL_LOW,
                StructureLevelType.PUT_WALL,
            ):
                if ltp < lv.price - margin:
                    lv.is_broken = True

    # ------------------------------------------------------------------
    # Swing detection
    # ------------------------------------------------------------------

    def _detect_swings(
        self,
        candles: List[Candle],
        tf: int,
        lookback: int,
    ) -> List[StructureLevel]:
        """
        Identify the most recent swing high and swing low in the buffer.
        A swing high at index i: candles[i].high > all candles in [i-N..i+N].
        A swing low  at index i: candles[i].low  < all candles in [i-N..i+N].
        Only checks the pivot candle at (len - lookback - 1) so we always
        have enough candles on both sides to confirm.
        """
        levels: List[StructureLevel] = []
        if len(candles) < lookback * 2 + 1:
            return levels

        pivot_idx = len(candles) - lookback - 1
        pivot = candles[pivot_idx]
        window = candles[pivot_idx - lookback : pivot_idx + lookback + 1]

        # Swing high
        if all(pivot.high >= c.high for c in window):
            levels.append(StructureLevel(
                level_type=StructureLevelType.SWING_HIGH,
                price=pivot.high,
                timeframe=tf,
                formed_at=pivot.timestamp,
                strength=2 if tf == 15 else 1,
            ))

        # Swing low
        if all(pivot.low <= c.low for c in window):
            levels.append(StructureLevel(
                level_type=StructureLevelType.SWING_LOW,
                price=pivot.low,
                timeframe=tf,
                formed_at=pivot.timestamp,
                strength=2 if tf == 15 else 1,
            ))

        return levels

    # ------------------------------------------------------------------
    # Chop zone detection
    # ------------------------------------------------------------------

    def _detect_chop(
        self,
        candles: List[Candle],
    ) -> Tuple[Optional[float], Optional[float]]:
        """
        Returns (chop_high, chop_low) if the last N candles qualify as
        a consolidation / chop zone, else (None, None).

        Chop criteria:
          - At least self._cfg.chop_min_candles consecutive candles
          - Each candle body < self._cfg.chop_body_ratio of its full range
          - Total range of all highs/lows < 1.5× the average candle range
        """
        if len(candles) < self._cfg.chop_min_candles:
            return None, None

        recent = candles[-self._cfg.chop_min_candles:]
        narrow_count = 0
        for c in recent:
            total_range = c.high - c.low
            if total_range == 0:
                continue
            body = abs(c.close - c.open)
            if body / total_range < self._cfg.chop_body_ratio:
                narrow_count += 1

        if narrow_count < self._cfg.chop_min_candles - 1:
            return None, None

        zone_high = max(c.high for c in recent)
        zone_low  = min(c.low  for c in recent)
        avg_range = sum(c.high - c.low for c in recent) / len(recent)
        zone_range = zone_high - zone_low

        if zone_range > avg_range * 1.5:
            return None, None   # too wide to be chop

        return zone_high, zone_low

    def _count_chop_candles(self, candles: List[Candle]) -> int:
        """Count how many trailing candles are part of the current chop zone."""
        count = 0
        for c in reversed(candles):
            total_range = c.high - c.low
            if total_range == 0:
                break
            body = abs(c.close - c.open)
            if body / total_range < self._cfg.chop_body_ratio:
                count += 1
            else:
                break
        return count

    # ------------------------------------------------------------------
    # 15m trend direction
    # ------------------------------------------------------------------

    def _calc_trend_15m(self, candles: List[Candle]) -> int:
        """
        +1 = bullish (series of higher highs and higher lows over last 4 candles)
        -1 = bearish (lower highs and lower lows)
         0 = neutral / chop
        """
        if len(candles) < 4:
            return 0
        last4 = candles[-4:]
        hh = all(last4[i].high > last4[i - 1].high for i in range(1, 4))
        hl = all(last4[i].low  > last4[i - 1].low  for i in range(1, 4))
        lh = all(last4[i].high < last4[i - 1].high for i in range(1, 4))
        ll = all(last4[i].low  < last4[i - 1].low  for i in range(1, 4))
        if hh and hl:
            return 1
        if lh and ll:
            return -1
        return 0

    # ------------------------------------------------------------------
    # Session close persistence
    # ------------------------------------------------------------------

    async def _persist_today_ohlc(self) -> None:
        """Save today's OHLC for each instrument at session close."""
        for sid, snap in self._snapshots.items():
            state = self._state.get(sid)
            if not state:
                continue
            today_str = datetime.now(IST).date().isoformat()
            day_candles = self._candles[sid].get(15, [])
            if not day_candles:
                continue
            open_  = day_candles[0].open
            high   = max(c.high  for c in day_candles)
            low    = min(c.low   for c in day_candles)
            close  = day_candles[-1].close
            await self._store.save_daily_ohlc(
                security_id=sid,
                ohlc_date=today_str,
                open_=open_,
                high=high,
                low=low,
                close=close,
            )
            logger.info(
                f"[StructureEngine] Saved OHLC for {snap.symbol} "
                f"O={open_} H={high} L={low} C={close}"
            )

    # ------------------------------------------------------------------
    # Utility
    # ------------------------------------------------------------------

    def _get_snap_by_symbol(self, symbol: str) -> Optional[StructureSnapshot]:
        return next(
            (s for s in self._snapshots.values() if s.symbol == symbol),
            None,
        )
