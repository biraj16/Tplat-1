"""
adapters/dhan.py

Dhan broker adapter — written for dhanhq 2.2.0.

Key API changes from earlier versions:
  - Constructor: DhanContext(client_id, access_token) → passed to dhanhq(context)
  - WebSocket:   marketfeed.DhanFeed  → marketfeed.MarketFeed
                 Ticker/Quote are feed_request_code integers, not module attrs
                 subscribe() / unsubscribe() → subscribe_symbols() / unsubscribe_symbols()
                 Callbacks: on_message → on_ticks  (receives list of dicts)
                 Instruments format: list of (exchange_segment_int, security_id_str)
  - OptionChain: option_chain(scrip, seg, expiry) — positional args, no kwargs
                 expiry_list(scrip, seg)
  - All float fields in tick dicts come as strings e.g. "\"24050.50\""
    → float() cast required everywhere

Exchange segment codes (v2):
  NSE_EQ  = 1    IDX_I   = 0    NSE_FNO = 2
  BSE_EQ  = 3    MCX_FO  = 5    BSE_FO  = 7

Feed request codes:
  Ticker = 15    Quote  = 17    Full = 19    OI = 21
"""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime
from typing import Dict, List, Optional

try:
    from dhanhq import DhanContext, dhanhq
    from dhanhq.marketfeed import MarketFeed
except ImportError:
    raise ImportError(
        "dhanhq 2.2.0 not installed. Run: pip install dhanhq==2.2.0"
    )

from adapters.base import BrokerAdapter
from data.models import (
    Greeks,
    OptionChainRow,
    OptionChainSnapshot,
    OptionDetails,
    OptionState,
    OiUpdate,
    Tick,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Exchange segment codes (v2 integer format)
# ---------------------------------------------------------------------------

_SEG_IDX_I   = 0   # Index instruments (Nifty spot, BankNifty spot)
_SEG_NSE_EQ  = 1   # NSE Equity
_SEG_NSE_FNO = 2   # NSE Futures & Options
_SEG_BSE_EQ  = 3
_SEG_MCX_FO  = 5
_SEG_BSE_FO  = 7

# Feed request codes
_FEED_TICKER = 15
_FEED_QUOTE  = 17   # OHLCV + ATP + buy/sell qty — used for options
_FEED_FULL   = 19
_FEED_OI     = 21


class DhanAdapter(BrokerAdapter):
    """
    Dhan broker adapter — dhanhq 2.2.0.

    Usage:
        adapter = DhanAdapter(client_id="...", access_token="...")
        adapter.on_tick(my_tick_handler)
        adapter.on_oi_update(my_oi_handler)
        await adapter.connect()
        await adapter.subscribe_ticks(["1333", "2885"])
        chain = await adapter.get_option_chain("NIFTY", "2025-01-16")
        await adapter.disconnect()
    """

    def __init__(self, client_id: str, access_token: str) -> None:
        super().__init__()
        self._client_id     = client_id
        self._access_token  = access_token

        # Build DhanContext — the single credential object 2.2.0 uses
        self._context       = DhanContext(client_id, access_token)
        self._api           = dhanhq(self._context)

        self._feed: Optional[MarketFeed] = None
        self._feed_thread:  Optional[threading.Thread] = None

        # Track subscribed instruments: security_id → exchange_segment_int
        self._subscribed: Dict[str, int] = {}
        self._running = False

    # ------------------------------------------------------------------
    # BrokerAdapter metadata
    # ------------------------------------------------------------------

    @property
    def name(self) -> str:
        return "Dhan"

    @property
    def max_ws_subscriptions(self) -> int:
        return 100

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        """
        Initialise MarketFeed with an empty instrument list.
        The feed is started in a daemon thread because MarketFeed.run_forever()
        blocks its own event loop.
        Actual instrument subscriptions happen via subscribe_ticks() after connect.
        """
        logger.info("[DhanAdapter] Connecting to Dhan MarketFeed...")

        try:
            # MarketFeed requires at least one instrument at init time in 2.2.0.
            # We pass a dummy index instrument as placeholder; real instruments
            # are added via subscribe_symbols() immediately after.
            placeholder = [(_SEG_IDX_I, "13")]   # Nifty index

            self._feed = MarketFeed(
                dhan_context=self._context,
                instruments=placeholder,
                version="v2",
                on_connect=self._on_ws_connect,
                on_ticks=self._on_ticks_raw,
                on_close=self._on_ws_close,
                on_error=self._on_ws_error,
            )

            # Run MarketFeed in a background daemon thread
            self._running = True
            self._feed_thread = threading.Thread(
                target=self._feed.run_forever,
                daemon=True,
                name="DhanMarketFeed",
            )
            self._feed_thread.start()
            logger.info("[DhanAdapter] MarketFeed thread started.")

        except Exception as e:
            logger.error(f"[DhanAdapter] Connection failed: {e}")
            if self._on_error:
                self._on_error(e)
            raise

    async def disconnect(self) -> None:
        self._running = False
        if self._feed:
            try:
                await self._feed.disconnect()
            except Exception:
                pass
        logger.info("[DhanAdapter] Disconnected.")

    # ------------------------------------------------------------------
    # WebSocket subscriptions
    # ------------------------------------------------------------------

    async def subscribe_ticks(self, security_ids: List[str]) -> None:
        """
        Subscribe to live Quote feed for NSE FNO instruments.
        2.2.0 uses subscribe_symbols(list_of_tuples).
        """
        if not self._feed:
            raise RuntimeError("Not connected. Call connect() first.")

        new = [
            (_SEG_NSE_FNO, sid)
            for sid in security_ids
            if sid not in self._subscribed
        ]
        if not new:
            return

        try:
            self._feed.subscribe_symbols(new)
            for _, sid in new:
                self._subscribed[sid] = _SEG_NSE_FNO
            logger.debug(f"[DhanAdapter] Subscribed {len(new)} FNO instruments")
        except Exception as e:
            logger.error(f"[DhanAdapter] subscribe_ticks failed: {e}")
            if self._on_error:
                self._on_error(e)

    async def subscribe_index(self, security_ids: List[str]) -> None:
        """Subscribe to index instruments (Nifty spot, BankNifty spot)."""
        if not self._feed:
            raise RuntimeError("Not connected. Call connect() first.")

        new = [
            (_SEG_IDX_I, sid)
            for sid in security_ids
            if sid not in self._subscribed
        ]
        if not new:
            return

        try:
            self._feed.subscribe_symbols(new)
            for _, sid in new:
                self._subscribed[sid] = _SEG_IDX_I
            logger.debug(f"[DhanAdapter] Subscribed {len(new)} index instruments")
        except Exception as e:
            logger.error(f"[DhanAdapter] subscribe_index failed: {e}")
            if self._on_error:
                self._on_error(e)

    async def unsubscribe_ticks(self, security_ids: List[str]) -> None:
        """Unsubscribe instruments — called by sliding ATM window."""
        if not self._feed:
            return

        to_unsub = [
            (self._subscribed[sid], sid)
            for sid in security_ids
            if sid in self._subscribed
        ]
        if not to_unsub:
            return

        try:
            self._feed.unsubscribe_symbols(to_unsub)
            for _, sid in to_unsub:
                self._subscribed.pop(sid, None)
            logger.debug(f"[DhanAdapter] Unsubscribed {len(to_unsub)} instruments")
        except Exception as e:
            logger.error(f"[DhanAdapter] unsubscribe_ticks failed: {e}")

    # ------------------------------------------------------------------
    # REST data — option chain
    # ------------------------------------------------------------------

    async def get_option_chain(
        self,
        underlying_symbol: str,
        expiry: str,
    ) -> Optional[OptionChainSnapshot]:
        """
        Fetch option chain via REST.

        2.2.0 signature: option_chain(under_security_id, under_exchange_segment, expiry)
        under_security_id is an int. Exchange segment for NSE index = "IDX"
        """
        try:
            security_id_int = self._symbol_to_security_id(underlying_symbol)

            response = await asyncio.to_thread(
                self._api.option_chain,
                security_id_int,
                "IDX",
                expiry,
            )

            if not response or response.get("status") != "success":
                logger.warning(f"[DhanAdapter] option_chain bad response: {response}")
                return None

            data = response.get("data", {})
            underlying_ltp = float(data.get("last_price", 0) or 0)

            # Response format: data["oc"] = { "strike_price": {"ce": {...}, "pe": {...}} }
            oc: dict = data.get("oc", {})
            rows: List[OptionChainRow] = []

            for strike_key, strike_data in oc.items():
                try:
                    strike = float(strike_key)
                except ValueError:
                    continue

                ce_raw = strike_data.get("ce") or {}
                pe_raw = strike_data.get("pe") or {}

                row = OptionChainRow(
                    strike_price=strike,
                    call=self._parse_option_side(ce_raw),
                    put=self._parse_option_side(pe_raw),
                )
                rows.append(row)

            if not rows:
                return None

            rows.sort(key=lambda r: r.strike_price)

            # Mark ATM and option states
            atm_strike = min(rows, key=lambda r: abs(r.strike_price - underlying_ltp)).strike_price
            for row in rows:
                row.is_atm     = row.strike_price == atm_strike
                row.call_state = self._option_state(row.strike_price, underlying_ltp, "CE")
                row.put_state  = self._option_state(row.strike_price, underlying_ltp, "PE")

            return OptionChainSnapshot(
                underlying_symbol=underlying_symbol,
                underlying_ltp=underlying_ltp,
                expiry=expiry,
                timestamp=datetime.utcnow(),
                rows=rows,
            )

        except Exception as e:
            logger.error(f"[DhanAdapter] get_option_chain failed: {e}")
            if self._on_error:
                self._on_error(e)
            return None

    async def get_expiry_list(self, underlying_symbol: str) -> List[str]:
        """
        2.2.0 signature: expiry_list(under_security_id, under_exchange_segment)
        Returns list of date strings e.g. ["2025-01-16", ...]
        """
        try:
            security_id_int = self._symbol_to_security_id(underlying_symbol)
            response = await asyncio.to_thread(
                self._api.expiry_list,
                security_id_int,
                "IDX",
            )
            if response and response.get("status") == "success":
                return response.get("data", [])
            return []
        except Exception as e:
            logger.error(f"[DhanAdapter] get_expiry_list failed: {e}")
            return []

    async def get_quote(self, security_id: str) -> Optional[Tick]:
        """REST quote snapshot for warm-start."""
        try:
            response = await asyncio.to_thread(
                self._api.get_quote_data,
                securities={"NSE_FNO": [int(security_id)]},
            )
            if not response or response.get("status") != "success":
                return None

            data_list = response.get("data", {}).get("NSE_FNO", [])
            if not data_list:
                return None

            d = data_list[0]
            return Tick(
                security_id=security_id,
                ltp=float(d.get("last_price", 0) or 0),
                open=float(d.get("open", 0) or 0),
                high=float(d.get("high", 0) or 0),
                low=float(d.get("low", 0) or 0),
                close=float(d.get("previous_close", 0) or 0),
                volume=int(d.get("volume", 0) or 0),
            )
        except Exception as e:
            logger.error(f"[DhanAdapter] get_quote failed: {e}")
            return None

    # ------------------------------------------------------------------
    # Internal — WebSocket callbacks
    # ------------------------------------------------------------------

    def _on_ws_connect(self, feed=None) -> None:  # feed arg passed by MarketFeed 2.2.0
        logger.info("[DhanAdapter] WebSocket connected.")
        if self._on_connect:
            self._on_connect()

    def _on_ticks_raw(self, ticks: list) -> None:
        """
        2.2.0 on_ticks callback receives a LIST of tick dicts.
        Float fields come as strings — always cast with float().
        """
        loop = asyncio.get_event_loop()
        for tick_dict in ticks:
            try:
                tick_type = tick_dict.get("type", "")

                if tick_type in ("Quote Data", "Ticker Data", "Full Data"):
                    tick = self._parse_tick(tick_dict)
                    if tick and self._on_tick:
                        loop.call_soon_threadsafe(
                            lambda t=tick: asyncio.ensure_future(
                                self._dispatch_tick(t)
                            )
                        )

                elif tick_type == "OI Data":
                    oi = self._parse_oi(tick_dict)
                    if oi and self._on_oi_update:
                        loop.call_soon_threadsafe(
                            lambda o=oi: asyncio.ensure_future(
                                self._dispatch_oi(o)
                            )
                        )

            except Exception as e:
                logger.error(f"[DhanAdapter] _on_ticks_raw error: {e}")

    async def _dispatch_tick(self, tick: Tick) -> None:
        if self._on_tick:
            self._on_tick(tick)

    async def _dispatch_oi(self, oi: OiUpdate) -> None:
        if self._on_oi_update:
            self._on_oi_update(oi)

    def _on_ws_error(self, feed_or_error, error=None) -> None:  # MarketFeed passes (feed, exc)
        actual_error = error if error is not None else feed_or_error
        logger.error(f"[DhanAdapter] WebSocket error: {actual_error}")
        if self._on_error:
            self._on_error(Exception(str(actual_error)))

    def _on_ws_close(self, feed=None, *args) -> None:  # MarketFeed may pass args
        logger.warning("[DhanAdapter] WebSocket closed.")
        self._running = False

    # ------------------------------------------------------------------
    # Internal — parsing helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_tick(d: dict) -> Optional[Tick]:
        """
        Parse Quote Data / Ticker Data dict from 2.2.0.
        security_id comes as int in 2.2.0 — cast to str for our model.
        Float fields come as formatted strings e.g. "24050.25".
        """
        sid = d.get("security_id")
        if sid is None:
            return None

        return Tick(
            security_id=str(sid),
            ltp=float(d.get("LTP", 0) or 0),
            open=float(d.get("open", 0) or 0),
            high=float(d.get("high", 0) or 0),
            low=float(d.get("low", 0) or 0),
            close=float(d.get("close", 0) or 0),
            volume=int(d.get("volume", 0) or 0),
            last_traded_qty=int(d.get("LTQ", 0) or 0),
            avg_trade_price=float(d.get("avg_price", 0) or 0),
            total_buy_qty=int(d.get("total_buy_quantity", 0) or 0),
            total_sell_qty=int(d.get("total_sell_quantity", 0) or 0),
            timestamp=datetime.utcnow(),
        )

    @staticmethod
    def _parse_oi(d: dict) -> Optional[OiUpdate]:
        sid = d.get("security_id")
        if sid is None:
            return None
        return OiUpdate(
            security_id=str(sid),
            open_interest=int(d.get("OI", 0) or 0),
            timestamp=datetime.utcnow(),
        )

    @staticmethod
    def _parse_option_side(d: dict) -> OptionDetails:
        """Parse one CE or PE side from option chain response."""
        greeks_raw = d.get("greeks") or {}
        return OptionDetails(
            security_id=str(d.get("security_id", d.get("securityId", "")) or ""),
            ltp=float(d.get("last_price", 0) or 0),
            previous_close=float(d.get("previous_close_price", d.get("previous_close", 0)) or 0),
            iv=float(d.get("implied_volatility", 0) or 0),
            oi=int(d.get("oi", d.get("open_interest", 0)) or 0),
            previous_oi=int(d.get("previous_oi", 0) or 0),
            volume=int(d.get("volume", 0) or 0),
            greeks=Greeks(
                delta=float(greeks_raw.get("delta", 0) or 0),
                gamma=float(greeks_raw.get("gamma", 0) or 0),
                theta=float(greeks_raw.get("theta", 0) or 0),
                vega=float(greeks_raw.get("vega", 0) or 0),
            ),
        )

    @staticmethod
    def _option_state(strike: float, spot: float, option_type: str) -> OptionState:
        tolerance = spot * 0.002
        diff = strike - spot
        if abs(diff) <= tolerance:
            return OptionState.ATM
        if option_type == "CE":
            return OptionState.OTM if diff > 0 else OptionState.ITM
        return OptionState.OTM if diff < 0 else OptionState.ITM

    @staticmethod
    def _symbol_to_security_id(symbol: str) -> int:
        """
        Map index symbol to Dhan security ID integer.
        These are the standard Dhan IDs for NSE indices.
        """
        _MAP = {
            "NIFTY":     13,
            "BANKNIFTY": 25,
            "FINNIFTY":  27,
            "MIDCPNIFTY": 442,
            "SENSEX":    1,
        }
        sid = _MAP.get(symbol.upper())
        if sid is None:
            raise ValueError(
                f"Unknown symbol '{symbol}'. "
                f"Add it to DhanAdapter._symbol_to_security_id()."
            )
        return sid
