"""
data/events.py

Async event bus — the backbone of decoupling between layers.

Design:
  - DataEngine publishes events
  - Analysis modules subscribe to events
  - Dashboard subscribes to analysis result events
  - No layer knows about any other layer directly

Event flow:
  Broker WebSocket tick
      → DataEngine processes → publishes TickEvent
          → AnalysisEngine.on_tick() → updates signals → publishes ResultEvent
              → Dashboard refreshes

  REST chain poll
      → DataEngine processes → publishes ChainEvent
          → MaxPainModule.on_chain() → recalculates → publishes MaxPainEvent
          → OiWallsModule.on_chain() → recalculates → publishes OiWallEvent
              → Dashboard refreshes panels

All events are dataclasses. All handlers are async coroutines.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Coroutine, Dict, List, Type, TypeVar

from data.models import AnalysisResult, OptionChainSnapshot, OiUpdate, Tick

logger = logging.getLogger(__name__)

# Type alias for async event handler
Handler = Callable[[Any], Coroutine[Any, Any, None]]
E = TypeVar("E")


# ---------------------------------------------------------------------------
# Event types
# ---------------------------------------------------------------------------

@dataclass
class TickEvent:
    """Fired on every WebSocket tick from the broker adapter."""
    tick: Tick
    timestamp: datetime = field(default_factory=datetime.utcnow)


@dataclass
class OiUpdateEvent:
    """Fired on OI update from WebSocket."""
    update: OiUpdate
    timestamp: datetime = field(default_factory=datetime.utcnow)


@dataclass
class ChainUpdateEvent:
    """
    Fired after each successful REST option chain poll.
    This is the primary trigger for:
      - Max pain recalculation
      - OI wall recalculation
      - IV skew update
      - GEX update
    """
    snapshot: OptionChainSnapshot
    timestamp: datetime = field(default_factory=datetime.utcnow)


@dataclass
class CandleClosedEvent:
    """
    Fired when a candle closes on any tracked timeframe.
    Triggers heavier analysis (EMA, RSI, thesis synthesis).
    """
    security_id:    str
    tf_minutes:     int
    timestamp:      datetime = field(default_factory=datetime.utcnow)


@dataclass
class AnalysisResultEvent:
    """
    Fired after analysis completes for an instrument.
    The dashboard subscribes to this to refresh displays.
    """
    result: AnalysisResult
    timestamp: datetime = field(default_factory=datetime.utcnow)


@dataclass
class SessionEvent:
    """Market session lifecycle events."""
    event_type: str   # "OPEN", "CLOSE", "IB_COMPLETE", "PRE_OPEN"
    timestamp: datetime = field(default_factory=datetime.utcnow)


@dataclass
class ErrorEvent:
    """Broker or data error notification."""
    source:  str
    message: str
    error:   Exception
    timestamp: datetime = field(default_factory=datetime.utcnow)


@dataclass
class StructureUpdateEvent:
    """
    Fired by StructureEngine whenever the level map changes.
    Triggers GammaTrapDetector and ChopBreakoutDetector.
    """
    snapshot: "StructureSnapshot"
    timestamp: datetime = field(default_factory=datetime.utcnow)


@dataclass
class BuyerSignalEvent:
    """
    Fired when GammaTrapDetector or ChopBreakoutDetector produces a confirmed signal.
    The dashboard Buyer View tab and alert strip subscribe to this.
    """
    signal: "BuyerSignal"
    timestamp: datetime = field(default_factory=datetime.utcnow)


# ---------------------------------------------------------------------------
# Event bus
# ---------------------------------------------------------------------------

class EventBus:
    """
    Simple async pub/sub event bus.

    Publishers call: await bus.publish(TickEvent(tick=...))
    Subscribers call: bus.subscribe(TickEvent, my_async_handler)

    All handlers run in the same asyncio event loop — no threading.
    Handler exceptions are caught and logged, not propagated,
    so one bad handler doesn't break the pipeline.
    """

    def __init__(self) -> None:
        self._subscribers: Dict[Type, List[Handler]] = {}

    def subscribe(self, event_type: Type[E], handler: Handler) -> None:
        """Register an async handler for an event type."""
        if event_type not in self._subscribers:
            self._subscribers[event_type] = []
        self._subscribers[event_type].append(handler)

    def unsubscribe(self, event_type: Type[E], handler: Handler) -> None:
        """Remove a handler."""
        handlers = self._subscribers.get(event_type, [])
        if handler in handlers:
            handlers.remove(handler)

    async def publish(self, event: Any) -> None:
        """
        Publish an event to all registered handlers.
        Handlers run concurrently via asyncio.gather.
        Individual handler exceptions are caught and logged.
        """
        handlers = self._subscribers.get(type(event), [])
        if not handlers:
            return

        async def _safe_call(handler: Handler) -> None:
            try:
                await handler(event)
            except Exception as e:
                logger.error(
                    f"[EventBus] Handler {handler.__qualname__} "
                    f"raised on {type(event).__name__}: {e}",
                    exc_info=True,
                )

        await asyncio.gather(*[_safe_call(h) for h in handlers])
