"""
main.py

Platform entry point.

Assembles all layers in the correct dependency order:
  Config → Adapter → Store → DataEngine → Analysis modules → Dashboard

All components are wired together here and nowhere else.
Each layer only knows about its direct dependencies.

Usage:
    python main.py

    # Or with a specific broker config:
    BROKER=dhan CLIENT_ID=xxx ACCESS_TOKEN=yyy python main.py
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from typing import List

from config.settings import (
    BrokerConfig,
    DataSettings,
    IndicatorSettings,
    InstrumentConfig,
    NIFTY_CONFIG,
    BANKNIFTY_CONFIG,
    Settings,
)
from adapters.dhan import DhanAdapter
from data.engine import DataEngine
from data.store import Store
from data.events import (
    EventBus,
    ChainUpdateEvent,
    TickEvent,
    SessionEvent,
    ErrorEvent,
)
from analysis.max_pain import MaxPainModule, MaxPainEvent
from analysis.oi_walls import OiWallsModule, OiWallsEvent
from analysis.opening_range import (
    OpeningRangeModule,
    PinDistanceModule,
    UnpinDetector,
    UnpinEvent,
)
from analysis.iv_skew import IvSkewModule, IvSkewEvent
from analysis.structure_engine import StructureEngine
from analysis.gamma_trap_detector import GammaTrapDetector
from analysis.chop_breakout_detector import ChopBreakoutDetector
from data.events import BuyerSignalEvent, StructureUpdateEvent

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

# Ensure log directory exists before FileHandler tries to open the file
import pathlib
pathlib.Path(os.path.expanduser("~/.trading_platform")).mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(
            os.path.expanduser("~/.trading_platform/platform.log"),
            mode="a",
        ),
    ],
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Platform
# ---------------------------------------------------------------------------

class TradingPlatform:
    """
    Top-level assembler. Owns all components and manages lifecycle.

    Dependency graph:
        Settings
            └── BrokerAdapter (Dhan)
            └── Store (SQLite)
            └── DataEngine
                    └── EventBus
                    └── StateManager
                    └── Store
                    └── BrokerAdapter
            └── Analysis modules (all subscribe to EventBus)
            └── Dashboard (subscribes to analysis events)
    """

    def __init__(self, settings: Settings) -> None:
        self._settings  = settings
        self._running   = False

        # ---- Broker adapter ----
        if settings.active_broker == "Dhan":
            self._adapter = DhanAdapter(
                client_id=settings.broker.client_id,
                access_token=settings.broker.access_token,
            )
        else:
            raise ValueError(f"Unknown broker: {settings.active_broker}")

        # ---- Data layer ----
        self._store  = Store()
        self._engine = DataEngine(
            adapter=self._adapter,
            indicator_settings=settings.indicators,
            data_settings=settings.data,
        )

        # The engine owns the bus — analysis modules subscribe to it
        self._bus: EventBus = self._engine.bus

        # ---- Analysis modules ----
        self._max_pain       = MaxPainModule(self._bus)
        self._oi_walls       = OiWallsModule(self._bus, self._engine.store)
        self._opening_range  = OpeningRangeModule(self._bus)
        self._pin_distance   = PinDistanceModule(self._bus)
        self._unpin_detector = UnpinDetector(self._bus)
        self._iv_skew        = IvSkewModule(self._bus, self._engine.store)

        # ---- Buyer strategy modules ----
        # StructureEngine must be initialised AFTER engine.start() so that
        # SQLite is open. initialise() is called from start() below.
        self._structure_engine   = StructureEngine(
            self._bus, self._engine.state, self._engine.store,
            cfg=settings.structure,
        )
        self._gamma_trap         = GammaTrapDetector(
            self._bus, self._engine.state,
            cfg=settings.gamma_trap,
            bias_cfg=settings.session_bias,
        )
        self._chop_breakout      = ChopBreakoutDetector(
            self._bus, self._engine.state,
            cfg=settings.chop_breakout,
            bias_cfg=settings.session_bias,
        )

        # ---- Register platform-level event handlers ----
        self._bus.subscribe(UnpinEvent,   self._on_unpin)
        self._bus.subscribe(ErrorEvent,   self._on_error)
        self._bus.subscribe(SessionEvent, self._on_session)

    async def start(self) -> None:
        """Start the platform."""
        logger.info("=" * 60)
        logger.info("Trading Platform starting...")
        logger.info(f"Broker: {self._settings.active_broker}")
        logger.info(f"Instruments: {[i.symbol for i in self._settings.instruments]}")
        logger.info("=" * 60)

        self._running = True

        # Start data engine — connects broker, starts polling loops
        await self._engine.start(self._settings.instruments)

        # Load prior-day OHLC and profile levels for StructureEngine.
        # Must run AFTER engine.start() so the SQLite store is open.
        await self._structure_engine.initialise(self._settings.instruments)

        # Wire dashboard cache to event bus so the UI receives live data
        await _wire_dashboard_cache(self)

        logger.info("Platform running. Press Ctrl+C to stop.")

        # Keep alive until stopped
        while self._running:
            await asyncio.sleep(1)

    async def stop(self) -> None:
        """Graceful shutdown."""
        if not self._running:
            return
        logger.info("Platform shutting down...")
        self._running = False
        await self._engine.stop()
        logger.info("Platform stopped.")

    # ------------------------------------------------------------------
    # Platform-level event handlers
    # ------------------------------------------------------------------

    async def _on_unpin(self, event: UnpinEvent) -> None:
        """
        Log unpin alerts prominently.
        Future: send Telegram notification.
        """
        sig = event.signal
        logger.warning(
            f"\n{'='*50}\n"
            f"⚡ UNPIN SIGNAL: {sig.direction}\n"
            f"   {sig.underlying_symbol} Spot={sig.spot:.0f} "
            f"Wall={sig.pin_level:.0f} "
            f"Distance={sig.distance:.0f}pts\n"
            f"   Strength: {sig.strength} "
            f"Confluence: {sig.confluence_score}/5\n"
            f"   {sig.narrative}\n"
            f"{'='*50}"
        )

        # TODO: Send Telegram notification if configured
        if self._settings.telegram_bot_token:
            await self._send_telegram(sig.narrative)

    async def _on_error(self, event: ErrorEvent) -> None:
        logger.error(f"[{event.source}] Error: {event.message}")

    async def _on_session(self, event: SessionEvent) -> None:
        logger.info(f"[Session] → {event.event_type}")
        if event.event_type == "IB_COMPLETE":
            # Mark OR complete for all instruments
            for cfg in self._settings.instruments:
                self._opening_range.mark_or_complete(cfg.security_id)

    async def _send_telegram(self, message: str) -> None:
        """Send Telegram alert. Stub — implement when needed."""
        pass


# ---------------------------------------------------------------------------
# Settings loader
# ---------------------------------------------------------------------------

def load_settings() -> Settings:
    """
    Load settings from environment variables.
    All credentials via env vars — never hardcoded.

    Required env vars:
        BROKER_CLIENT_ID
        BROKER_ACCESS_TOKEN

    Optional:
        BROKER_NAME         (default: Dhan)
        INSTRUMENTS         (default: NIFTY,BANKNIFTY)
        TELEGRAM_BOT_TOKEN
        TELEGRAM_CHAT_ID
    """
    client_id    = os.environ.get("BROKER_CLIENT_ID", "")
    access_token = os.environ.get("BROKER_ACCESS_TOKEN", "")
    broker_name  = os.environ.get("BROKER_NAME", "Dhan")

    if not client_id or not access_token:
        logger.warning(
            "BROKER_CLIENT_ID and BROKER_ACCESS_TOKEN not set. "
            "Running in demo mode — live data unavailable."
        )

    broker = BrokerConfig(
        name=broker_name,
        client_id=client_id,
        access_token=access_token,
    )

    # Instrument selection
    instrument_names = os.environ.get("INSTRUMENTS", "NIFTY,BANKNIFTY").split(",")
    instrument_map   = {
        "NIFTY":     NIFTY_CONFIG,
        "BANKNIFTY": BANKNIFTY_CONFIG,
    }
    instruments: List[InstrumentConfig] = [
        instrument_map[name.strip().upper()]
        for name in instrument_names
        if name.strip().upper() in instrument_map
    ]

    return Settings(
        broker=broker,
        instruments=instruments,
        indicators=IndicatorSettings(),
        data=DataSettings(),
        active_broker=broker_name,
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID"),
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


async def _wire_dashboard_cache(platform: "TradingPlatform") -> None:
    """
    Register event handlers that feed the dashboard cache.
    Call this after creating the TradingPlatform instance.

    Separated here to keep TradingPlatform focused on orchestration.
    """
    from dashboard.cache import cache as dash_cache
    from analysis.max_pain import MaxPainEvent
    from analysis.oi_walls import OiWallsEvent
    from analysis.opening_range import (
        OpeningRangeEvent, PinDistanceEvent, UnpinEvent
    )
    from analysis.iv_skew import IvSkewEvent
    from data.events import (
        BuyerSignalEvent, CandleClosedEvent, SessionEvent,
        StructureUpdateEvent, TickEvent,
    )

    bus = platform._engine.bus

    async def on_max_pain(e: MaxPainEvent):
        dash_cache.update_max_pain(e.result)

    async def on_oi_walls(e: OiWallsEvent):
        dash_cache.update_oi_walls(e.result)

    async def on_opening_range(e: OpeningRangeEvent):
        dash_cache.update_opening_range(e.result)

    async def on_pin_distance(e: PinDistanceEvent):
        dash_cache.update_pin_distance(e.result)

    async def on_unpin(e: UnpinEvent):
        dash_cache.add_unpin_alert(e.signal)

    async def on_iv_skew(e: IvSkewEvent):
        dash_cache.update_iv_skew(e.result)

    async def on_tick(e: TickEvent):
        state = platform._engine.state.get(e.tick.security_id)
        if state:
            dash_cache.update_ltp(state.symbol, e.tick.ltp)

    async def on_candle(e: CandleClosedEvent):
        state = platform._engine.state.get(e.security_id)
        if state:
            candles = state.get_candles(e.tf_minutes)
            dash_cache.update_candles(state.symbol, e.tf_minutes, candles)

    async def on_session(e: SessionEvent):
        dash_cache.session_phase = e.event_type

    async def on_buyer_signal(e: BuyerSignalEvent):
        """Route confirmed buyer signals into the rolling cache list."""
        dash_cache.add_buyer_signal(e.signal)

    async def on_structure_update(e: StructureUpdateEvent):
        """Keep the live level map in cache for the Buyer View tab."""
        dash_cache.update_structure(e.snapshot)

    bus.subscribe(MaxPainEvent,       on_max_pain)
    bus.subscribe(OiWallsEvent,       on_oi_walls)
    bus.subscribe(OpeningRangeEvent,  on_opening_range)
    bus.subscribe(PinDistanceEvent,   on_pin_distance)
    bus.subscribe(UnpinEvent,         on_unpin)
    bus.subscribe(IvSkewEvent,        on_iv_skew)
    bus.subscribe(TickEvent,          on_tick)
    bus.subscribe(CandleClosedEvent,  on_candle)
    bus.subscribe(SessionEvent,       on_session)
    bus.subscribe(BuyerSignalEvent,   on_buyer_signal)
    bus.subscribe(StructureUpdateEvent, on_structure_update)

    # Store live settings reference so the Settings tab can mutate them
    dash_cache.settings_ref = platform._settings

    logger.info("[Dashboard] Cache wired to event bus (incl. buyer strategy events).")

    # Start Dash web server in a daemon thread.
    # Must run AFTER the cache is wired so callbacks don't hit an uninitialised cache.
    # use_reloader=False is required when running inside a thread — the reloader
    # forks subprocesses which conflicts with the asyncio event loop.
    import threading
    from dashboard.app import create_app

    symbols = [cfg.symbol for cfg in platform._settings.instruments]
    dash_app = create_app(symbols)

    dash_thread = threading.Thread(
        target=lambda: dash_app.run(
            host="0.0.0.0",
            port=8050,
            debug=False,
            use_reloader=False,
        ),
        daemon=True,
        name="dash-server",
    )
    dash_thread.start()
    logger.info("[Dashboard] Dash server started on http://0.0.0.0:8050")


async def main() -> None:
    import pathlib
    pathlib.Path(os.path.expanduser("~/.trading_platform")).mkdir(
        parents=True, exist_ok=True
    )

    settings = load_settings()
    platform = TradingPlatform(settings)

    # Handle Ctrl+C gracefully
    loop = asyncio.get_running_loop()

    def _handle_shutdown(sig, frame):
        logger.info(f"Signal {sig} received.")
        loop.create_task(platform.stop())

    signal.signal(signal.SIGINT,  _handle_shutdown)
    signal.signal(signal.SIGTERM, _handle_shutdown)

    try:
        await platform.start()
    except KeyboardInterrupt:
        pass
    finally:
        await platform.stop()

        # Cancel any tasks left behind by third-party libraries
        # (e.g. websockets keepalive from dhanhq MarketFeed).
        # asyncio.run() would destroy them silently, but that prints
        # "Task was destroyed but it is pending!" to stderr.
        remaining = [
            t for t in asyncio.all_tasks()
            if t is not asyncio.current_task()
        ]
        for t in remaining:
            t.cancel()
        await asyncio.gather(*remaining, return_exceptions=True)

        # Give the aiosqlite background thread a moment to finish
        # delivering its final callbacks before asyncio.run() closes
        # the loop, which would otherwise cause "Event loop is closed".
        await asyncio.sleep(0.2)


if __name__ == "__main__":
    asyncio.run(main())