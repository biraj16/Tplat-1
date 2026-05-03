"""
data/engine.py

Data Engine — the central orchestrator.

Responsibilities:
  1. Owns the broker adapter and subscription manager
  2. Receives raw ticks and OI updates from the adapter
  3. Builds candles (all timeframes) from ticks
  4. Runs REST polling loop for option chains
  5. Runs OI snapshot loop for SQLite persistence
  6. Manages session lifecycle (open/close detection, phase transitions)
  7. Publishes normalised events to the event bus for analysis modules

This is the translated equivalent of AnalysisService.cs —
but stripped of all WPF/UI concerns and split cleanly from analysis logic.

The DataEngine knows nothing about max pain, OI walls, or signals.
It only knows about data plumbing.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time, timedelta
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from adapters.base import BrokerAdapter
from config.settings import DataSettings, IndicatorSettings, InstrumentConfig
from data.events import (
    AnalysisResultEvent,
    CandleClosedEvent,
    ChainUpdateEvent,
    ErrorEvent,
    EventBus,
    OiUpdateEvent,
    SessionEvent,
    TickEvent,
)
from data.models import (
    Candle,
    MarketPhase,
    OiUpdate,
    Tick,
    TickData,
)
from data.state import TIMEFRAMES, InstrumentState, StateManager
from data.store import Store

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")

# NSE session times (IST)
SESSION_OPEN    = time(9, 15)
SESSION_CLOSE   = time(15, 30)
OPENING_END     = time(9, 45)    # Initial balance period ends; opening phase ends


# ---------------------------------------------------------------------------
# Subscription manager
# ---------------------------------------------------------------------------

class SubscriptionManager:
    """
    Manages the sliding ATM window for WebSocket subscriptions.

    Translated from the dynamic subscription logic in AnalysisService.cs.
    Ensures we stay within broker limits while always having live prices
    for the 10 strikes each side of ATM.
    """

    def __init__(
        self,
        adapter: BrokerAdapter,
        instrument: InstrumentConfig,
    ) -> None:
        self._adapter    = adapter
        self._instrument = instrument
        self._subscribed: set[str] = set()   # currently subscribed security_ids
        self._chain_map:  Dict[float, tuple] = {}  # strike → (ce_sid, pe_sid)

    def update_chain_map(
        self,
        strike_to_sids: Dict[float, tuple],   # strike → (ce_sid, pe_sid)
    ) -> None:
        """Update strike→securityId mapping from latest chain poll."""
        self._chain_map = strike_to_sids

    async def slide_window(self, spot: float) -> None:
        """
        Recalculate ATM window and subscribe/unsubscribe as needed.
        Called after each chain poll and on significant spot moves.
        """
        if not self._chain_map:
            return

        gap    = self._instrument.strike_gap
        window = self._instrument.atm_window
        atm    = round(spot / gap) * gap

        # Compute desired set of strikes
        desired_strikes = {
            atm + (i * gap)
            for i in range(-window, window + 1)
        }

        # Collect desired security IDs
        desired_sids: set[str] = set()
        for strike in desired_strikes:
            sids = self._chain_map.get(strike)
            if sids:
                ce_sid, pe_sid = sids
                if ce_sid:
                    desired_sids.add(ce_sid)
                if pe_sid:
                    desired_sids.add(pe_sid)

        # Unsubscribe stale
        to_unsub = self._subscribed - desired_sids
        if to_unsub:
            await self._adapter.unsubscribe_ticks(list(to_unsub))
            self._subscribed -= to_unsub

        # Subscribe new
        to_sub = desired_sids - self._subscribed
        if to_sub:
            await self._adapter.subscribe_ticks(list(to_sub))
            self._subscribed |= to_sub


# ---------------------------------------------------------------------------
# Candle builder
# ---------------------------------------------------------------------------

class CandleBuilder:
    """
    Builds OHLCV candles from tick stream for all timeframes.
    One CandleBuilder instance per instrument.
    """

    def __init__(self, security_id: str) -> None:
        self._security_id = security_id
        # Tracks the current candle open time per timeframe
        self._candle_open_times: Dict[int, Optional[datetime]] = {
            tf: None for tf in TIMEFRAMES
        }

    def process_tick(
        self,
        tick: Tick,
        state: InstrumentState,
        ist_now: datetime,
    ) -> List[int]:
        """
        Process one tick. Updates forming candle for each timeframe.
        Returns list of timeframes where a new candle just closed.

        Translated from the candle building logic in AnalysisService.cs.
        """
        closed_timeframes: List[int] = []

        for tf in TIMEFRAMES:
            candle_open = self._candle_boundary(ist_now, tf)

            if self._candle_open_times[tf] is None:
                # First tick of session
                self._candle_open_times[tf] = candle_open
                state.forming_ticks[tf] = [TickData(
                    price=tick.ltp,
                    volume=tick.volume,
                    timestamp=ist_now,
                )]
                continue

            if candle_open > self._candle_open_times[tf]:
                # Candle boundary crossed — close current, open new
                closed = self._close_candle(state, tf, self._candle_open_times[tf])
                if closed:
                    state.candles[tf].append(closed)
                    closed_timeframes.append(tf)

                self._candle_open_times[tf] = candle_open
                state.forming_ticks[tf] = []

            # Add tick to forming candle
            state.forming_ticks[tf].append(TickData(
                price=tick.ltp,
                volume=tick.last_traded_qty or 1,
                timestamp=ist_now,
            ))

        # Update VWAP accumulator
        price   = tick.ltp
        vol     = tick.last_traded_qty or 1
        state.vwap_cumulative_pv  += price * vol
        state.vwap_cumulative_vol += vol
        if state.vwap_cumulative_vol > 0:
            current_vwap = state.vwap_cumulative_pv / state.vwap_cumulative_vol
            state.result.vwap = current_vwap

        # Keep recent ticks for micro-flow
        state.recent_ticks.append(TickData(
            price=tick.ltp,
            volume=vol,
            timestamp=ist_now,
        ))

        return closed_timeframes

    @staticmethod
    def _candle_boundary(ts: datetime, tf_minutes: int) -> datetime:
        """Truncate timestamp to candle boundary for given timeframe."""
        minute = (ts.minute // tf_minutes) * tf_minutes
        return ts.replace(minute=minute, second=0, microsecond=0)

    @staticmethod
    def _close_candle(
        state: InstrumentState,
        tf: int,
        open_time: datetime,
    ) -> Optional[Candle]:
        """Build a closed Candle from accumulated ticks."""
        ticks = state.forming_ticks.get(tf, [])
        if not ticks:
            return None

        prices  = [t.price  for t in ticks]
        volumes = [t.volume for t in ticks]

        candle = Candle(
            timestamp=open_time,
            open=ticks[0].price,
            high=max(prices),
            low=min(prices),
            close=ticks[-1].price,
            volume=sum(volumes),
            security_id=state.security_id,
            timeframe_minutes=tf,
        )

        # Attach current session VWAP
        candle.vwap = state.result.vwap

        return candle


# ---------------------------------------------------------------------------
# Data Engine
# ---------------------------------------------------------------------------

class DataEngine:
    """
    Central data orchestrator.

    Usage:
        engine = DataEngine(adapter, settings, data_settings)
        engine.bus.subscribe(ChainUpdateEvent, my_handler)
        await engine.start(instruments)
        # ... runs until stopped
        await engine.stop()
    """

    def __init__(
        self,
        adapter: BrokerAdapter,
        indicator_settings: IndicatorSettings,
        data_settings: DataSettings,
    ) -> None:
        self._adapter    = adapter
        self._ind_cfg    = indicator_settings
        self._data_cfg   = data_settings

        self.bus         = EventBus()
        self.state       = StateManager()
        self.store       = Store()

        # Buyer strategy modules — wired to event bus in __init__
        # StructureEngine must be created first; detectors subscribe after it
        from analysis.structure_engine      import StructureEngine
        from analysis.gamma_trap_detector   import GammaTrapDetector
        from analysis.chop_breakout_detector import ChopBreakoutDetector

        self.structure_engine    = StructureEngine(self.bus, self.state, self.store)
        self.gamma_trap          = GammaTrapDetector(self.bus, self.state)
        self.chop_breakout       = ChopBreakoutDetector(self.bus, self.state)

        self._instruments:     Dict[str, InstrumentConfig] = {}
        self._sub_managers:    Dict[str, SubscriptionManager] = {}
        self._candle_builders: Dict[str, CandleBuilder] = {}

        # Perf: cache expiry list per symbol — refreshed only at session close.
        # Expiry dates don't change intraday; fetching them every 15s wastes REST quota.
        self._expiry_cache: Dict[str, List[str]] = {}
        self._last_snapshot: Dict[str, Any] = {}  # keyed by symbol, reused by OI snapshot loop

        # Perf: track last ATM strike per instrument — slide_window() is only
        # called when the ATM strike actually changes, not on every tick.
        self._last_atm: Dict[str, float] = {}

        self._running    = False
        self._tasks:     List[asyncio.Task] = []

        # Captured in start() — used by sync WebSocket callbacks to safely
        # schedule coroutines onto the running event loop (get_event_loop()
        # is deprecated in Python 3.10+ and broken in 3.12+ from sync context)
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        # Register adapter callbacks
        self._adapter.on_tick(self._on_tick_raw)
        self._adapter.on_oi_update(self._on_oi_raw)
        self._adapter.on_connect(self._on_broker_connect)
        self._adapter.on_error(self._on_broker_error)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self, instruments: List[InstrumentConfig]) -> None:
        """
        Start the data engine.
          1. Capture the running event loop (used by sync WS callbacks)
          2. Initialise store
          3. Initialise state for each instrument and load warm-start data
          4. Connect broker adapter
          5. Subscribe to index feeds
          6. Start polling and snapshot loops
        """
        # Capture once — safe here because we're inside an async context
        self._loop = asyncio.get_running_loop()

        await self.store.initialise()
        await self.store.purge_old_oi_snapshots()

        for cfg in instruments:
            self._instruments[cfg.symbol] = cfg
            state = self.state.initialise(
                security_id=cfg.security_id,
                symbol=cfg.symbol,
                instrument_type="INDEX",
                underlying=cfg.symbol,
            )
            self._candle_builders[cfg.security_id] = CandleBuilder(cfg.security_id)
            self._sub_managers[cfg.symbol] = SubscriptionManager(self._adapter, cfg)

            # Load historical profiles
            state.historical_profiles = await self.store.load_market_profiles(
                cfg.security_id
            )
            logger.info(
                f"[DataEngine] Loaded {len(state.historical_profiles)} "
                f"historical profiles for {cfg.symbol}"
            )

            # Warm-start indicator states (EMA / RSI / ATR) from previous session
            loaded = 0
            for tf in TIMEFRAMES:
                key = f"{cfg.security_id}_{tf}"
                ind = await self.store.load_indicator_state(key)
                if ind:
                    state.price_ema[tf].short_ema    = ind.last_price_short_ema
                    state.price_ema[tf].long_ema     = ind.last_price_long_ema
                    state.vwap_ema[tf].short_ema     = ind.last_vwap_short_ema
                    state.vwap_ema[tf].long_ema      = ind.last_vwap_long_ema
                    state.rsi_state[tf].avg_gain     = ind.last_rsi_avg_gain
                    state.rsi_state[tf].avg_loss     = ind.last_rsi_avg_loss
                    state.atr_state[tf].current_atr  = ind.last_atr
                    state.obv_state[tf].current_obv  = ind.last_obv
                    state.obv_state[tf].moving_avg   = ind.last_obv_ma
                    loaded += 1
            if loaded:
                logger.info(
                    f"[DataEngine] Warm-started {loaded}/{len(TIMEFRAMES)} "
                    f"indicator states for {cfg.symbol}"
                )

        # Initialise StructureEngine — loads PDH/PDL/PDC and previous session
        # VAH/VAL/POC from SQLite for all instruments
        await self.structure_engine.initialise(list(self._instruments.values()))

        await self._adapter.connect()
        self._running = True

        # Start background loops
        self._tasks = [
            asyncio.create_task(self._chain_poll_loop()),
            asyncio.create_task(self._oi_snapshot_loop()),
            asyncio.create_task(self._session_monitor_loop()),
        ]

        logger.info("[DataEngine] Started.")

    async def stop(self) -> None:
        """Graceful shutdown — save state, cancel tasks, disconnect."""
        self._running = False

        # Save indicator states for warm-start next session
        await self._save_all_indicator_states()

        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

        await self._adapter.disconnect()
        await self.store.close()
        logger.info("[DataEngine] Stopped.")

    # ------------------------------------------------------------------
    # Broker adapter callbacks
    # ------------------------------------------------------------------

    def _on_tick_raw(self, tick: Tick) -> None:
        """
        Sync callback from broker adapter WebSocket thread.
        Schedule async processing onto the captured event loop.
        NOTE: never call asyncio.get_event_loop() here — it is deprecated
        in Python 3.10+ and raises in 3.12+ from a non-async context.
        """
        if self._loop:
            self._loop.call_soon_threadsafe(
                self._loop.create_task, self._process_tick(tick)
            )

    def _on_oi_raw(self, update: OiUpdate) -> None:
        if self._loop:
            self._loop.call_soon_threadsafe(
                self._loop.create_task, self._process_oi_update(update)
            )

    def _on_broker_connect(self) -> None:
        logger.info("[DataEngine] Broker connected.")

    def _on_broker_error(self, error: Exception) -> None:
        if self._loop:
            self._loop.call_soon_threadsafe(
                self._loop.create_task,
                self.bus.publish(ErrorEvent(
                    source=self._adapter.name,
                    message=str(error),
                    error=error,
                ))
            )

    # ------------------------------------------------------------------
    # Tick processing
    # ------------------------------------------------------------------

    async def _process_tick(self, tick: Tick) -> None:
        """
        Core tick processing pipeline.
        1. Update instrument state
        2. Build candles
        3. Publish events
        """
        state = self.state.get(tick.security_id)
        if not state:
            return

        ist_now = datetime.now(IST)

        # Publish raw tick event
        await self.bus.publish(TickEvent(tick=tick))

        # Update state LTP
        state.result.ltp = tick.ltp
        state.result.current_volume = tick.volume

        # Build candles — get list of newly closed timeframes
        builder = self._candle_builders.get(tick.security_id)
        if builder:
            closed_tfs = builder.process_tick(tick, state, ist_now)
            for tf in closed_tfs:
                await self.bus.publish(CandleClosedEvent(
                    security_id=tick.security_id,
                    tf_minutes=tf,
                ))

        # Slide ATM subscription window if this is an index —
        # but only when the ATM strike actually changes (every 50/100 pts),
        # not on every tick. Avoids O(n) set arithmetic at 10-20 ticks/sec.
        if state.instrument_type == "INDEX":
            cfg = self._instruments.get(state.symbol)
            sub_mgr = self._sub_managers.get(state.symbol)
            if cfg and sub_mgr:
                new_atm = round(tick.ltp / cfg.strike_gap) * cfg.strike_gap
                if new_atm != self._last_atm.get(state.symbol):
                    self._last_atm[state.symbol] = new_atm
                    await sub_mgr.slide_window(tick.ltp)

    async def _process_oi_update(self, update: OiUpdate) -> None:
        """Process OI update from WebSocket."""
        await self.bus.publish(OiUpdateEvent(update=update))

    # ------------------------------------------------------------------
    # Chain poll loop
    # ------------------------------------------------------------------

    async def _chain_poll_loop(self) -> None:
        """
        REST option chain polling loop.
        Fires every data_settings.option_chain_poll_seconds.

        Expiry list: fetched once per symbol and cached for the session —
        expiry dates don't change intraday, so polling them every 15s wastes
        REST quota. Cache is cleared at session close.

        Last snapshot: stored in self._last_snapshot so the OI snapshot loop
        can reuse it without making a redundant REST call.
        """
        while self._running:
            try:
                for symbol, cfg in self._instruments.items():
                    state = self.state.get(cfg.security_id)
                    if not state:
                        continue

                    # Use cached expiry list — fetch only on first call or after reset
                    if symbol not in self._expiry_cache:
                        expiries = await self._adapter.get_expiry_list(symbol)
                        if not expiries:
                            continue
                        self._expiry_cache[symbol] = expiries
                    nearest_expiry = self._expiry_cache[symbol][0]

                    # Fetch chain
                    snapshot = await self._adapter.get_option_chain(
                        symbol, nearest_expiry
                    )
                    if not snapshot:
                        continue

                    # Cache for OI snapshot loop — avoids a redundant REST call
                    self._last_snapshot[symbol] = snapshot

                    # Update subscription manager's strike→sid map
                    sub_mgr = self._sub_managers.get(symbol)
                    if sub_mgr:
                        chain_map = {
                            row.strike_price: (
                                row.call.security_id,
                                row.put.security_id,
                            )
                            for row in snapshot.rows
                        }
                        sub_mgr.update_chain_map(chain_map)
                        await sub_mgr.slide_window(snapshot.underlying_ltp)

                    # Publish chain event — triggers analysis modules
                    await self.bus.publish(ChainUpdateEvent(snapshot=snapshot))

            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.error(f"[DataEngine] chain_poll_loop error: {e}")

            await asyncio.sleep(self._data_cfg.option_chain_poll_seconds)

    # ------------------------------------------------------------------
    # OI snapshot loop
    # ------------------------------------------------------------------

    async def _oi_snapshot_loop(self) -> None:
        """
        Periodic OI snapshot to SQLite.
        Fires every data_settings.oi_snapshot_seconds (default 60s).

        Reuses the last chain snapshot from _chain_poll_loop — no extra
        REST call needed. If no snapshot has arrived yet (first 15s of
        session) the loop skips silently and retries next cycle.
        """
        while self._running:
            await asyncio.sleep(self._data_cfg.oi_snapshot_seconds)

            try:
                for symbol, cfg in self._instruments.items():
                    snapshot = self._last_snapshot.get(symbol)
                    if not snapshot:
                        continue

                    strike_oi = {
                        row.strike_price: (row.call.oi, row.put.oi)
                        for row in snapshot.rows
                    }

                    await self.store.save_oi_snapshot(
                        security_id=cfg.security_id,
                        expiry=snapshot.expiry,
                        strike_oi=strike_oi,
                    )

            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.error(f"[DataEngine] oi_snapshot_loop error: {e}")

    # ------------------------------------------------------------------
    # Session monitor loop
    # ------------------------------------------------------------------

    async def _session_monitor_loop(self) -> None:
        """
        Monitors market session transitions and publishes SessionEvents.
        Handles: PRE_OPEN → OPENING → NORMAL → CLOSING → CLOSE
        """
        last_phase = MarketPhase.PRE_OPEN
        ib_published = False

        while self._running:
            try:
                now_ist = datetime.now(IST).time()
                phase   = self._get_phase(now_ist)

                if phase != last_phase:
                    self.state.current_phase = phase
                    event_type = {
                        MarketPhase.OPENING: "OPEN",
                        MarketPhase.CLOSING: "CLOSING",
                    }.get(phase, phase.value.upper())

                    await self.bus.publish(SessionEvent(event_type=event_type))
                    last_phase = phase
                    logger.info(f"[DataEngine] Phase transition → {phase.value}")

                # IB complete signal (9:45 IST)
                if not ib_published and now_ist >= OPENING_END and now_ist < SESSION_CLOSE:
                    await self.bus.publish(SessionEvent(event_type="IB_COMPLETE"))
                    ib_published = True

                # Session close — save profiles and indicator states
                if now_ist >= SESSION_CLOSE and last_phase != MarketPhase.PRE_OPEN:
                    await self._on_session_close()
                    last_phase = MarketPhase.PRE_OPEN
                    ib_published = False
                    await self.bus.publish(SessionEvent(event_type="CLOSE"))

            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.error(f"[DataEngine] session_monitor_loop error: {e}")

            await asyncio.sleep(10)   # Check every 10 seconds

    @staticmethod
    def _get_phase(t: time) -> MarketPhase:
        if t < SESSION_OPEN or t >= SESSION_CLOSE:
            return MarketPhase.PRE_OPEN
        if t < OPENING_END:
            return MarketPhase.OPENING
        if t < time(14, 0):
            return MarketPhase.NORMAL
        if t < time(15, 0):
            return MarketPhase.LATE_EXPANSION   # seller gamma peaks after 14:00
        return MarketPhase.CLOSING

    # ------------------------------------------------------------------
    # Session close
    # ------------------------------------------------------------------

    async def _on_session_close(self) -> None:
        """
        End-of-session persistence.
        Saves market profiles and indicator states to SQLite,
        then resets all intraday accumulators ready for the next session.
        """
        logger.info("[DataEngine] Session close — saving state...")
        await self._save_all_indicator_states()

        # Reset candles, VWAP, IB tracking, and live profile for every instrument
        # so the next session starts clean. Indicator EMA/RSI/ATR states are kept
        # (they were just persisted above and will be warm-started tomorrow).
        for state in self.state.all_states():
            self.state.reset_intraday(state.security_id)

        # Clear expiry cache — nearest expiry may roll to next week overnight
        self._expiry_cache.clear()

        logger.info("[DataEngine] State saved and reset for next session.")

    async def _save_all_indicator_states(self) -> None:
        """
        Persist EMA/RSI/ATR states for all instruments and timeframes.
        Translated from AnalysisService.SaveIndicatorStates()
        """
        from data.models import IndicatorState

        for state in self.state.all_states():
            for tf in TIMEFRAMES:
                key = f"{state.security_id}_{tf}"

                price_ema = state.price_ema.get(tf)
                vwap_ema  = state.vwap_ema.get(tf)
                rsi       = state.rsi_state.get(tf)
                atr       = state.atr_state.get(tf)
                obv       = state.obv_state.get(tf)

                if not all([price_ema, vwap_ema, rsi, atr, obv]):
                    continue

                ind_state = IndicatorState(
                    last_price_short_ema=price_ema.short_ema,
                    last_price_long_ema=price_ema.long_ema,
                    last_vwap_short_ema=vwap_ema.short_ema,
                    last_vwap_long_ema=vwap_ema.long_ema,
                    last_rsi_avg_gain=rsi.avg_gain,
                    last_rsi_avg_loss=rsi.avg_loss,
                    last_atr=atr.current_atr,
                    last_obv=obv.current_obv,
                    last_obv_ma=obv.moving_avg,
                )
                await self.store.save_indicator_state(key, ind_state)
