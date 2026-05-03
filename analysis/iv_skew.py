"""
analysis/iv_skew.py

IV Skew, IV Rank, and IV Percentile analysis.

Three related but distinct measures:

1. IV Skew
   Translated directly from CalculateIvSkewSignal() in SignalGenerationService.cs
   - OTM put IV vs OTM call IV ratio (put/call)
   - Ratio > 1 = fear skew (market pricing more downside risk)
   - Tracks ratio vs its 20-period moving average for divergence detection
   - Key new-regime signal: in pinned markets, sustained put skew rising
     while price flat = sellers adding protective puts = unpin risk

2. IV Rank (IVR)
   Translated from CalculateIvRankAndPercentile() in SignalGenerationService.cs
   - Where is current IV relative to its 90-day high/low range?
   - IVR = (current - low) / (high - low) * 100
   - High IVR = expensive premium, favour selling (sellers' advantage)
   - Low IVR = cheap premium, favour buying (rare window for buyers)

3. Intraday IV behaviour
   - IV crush rate: how fast is IV collapsing post-open
   - IV floor: estimated IV level by close based on current crush rate
   - Seller conviction indicator: stable IV = sellers confident in pin
     Rising IV vs flat price = sellers nervous = watch for unpin

Subscribes to: ChainUpdateEvent, SessionEvent
Publishes:     IvSkewEvent
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from data.events import ChainUpdateEvent, EventBus, SessionEvent
from data.models import OptionChainSnapshot
from data.store import Store

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

# IV snapshot recorded once after 10:30 IST (translated from C# logic)
IV_SNAPSHOT_TIME = time(10, 30)
MIN_HISTORY_FOR_RANK = 10   # Translated from C# minHistoryRequired = 10


# ---------------------------------------------------------------------------
# Output dataclass
# ---------------------------------------------------------------------------

@dataclass
class IvSkewResult:
    underlying_symbol:  str
    underlying_ltp:     float
    expiry:             str
    timestamp:          datetime

    # ATM IV
    atm_call_iv:        float = 0.0
    atm_put_iv:         float = 0.0
    atm_iv_avg:         float = 0.0     # (call + put) / 2

    # OTM IVs (first OTM strike each side)
    otm_call_iv:        float = 0.0
    otm_put_iv:         float = 0.0

    # Skew ratio: otm_put_iv / otm_call_iv
    # >1 = put skew (fear), <1 = call skew (greed)
    skew_ratio:         float = 0.0
    skew_ratio_ma:      float = 0.0     # 20-period MA of ratio
    skew_signal:        str   = "N/A"

    # IV Rank and Percentile (from 90-day history)
    iv_rank:            float = 0.0     # 0–100
    iv_percentile:      float = 0.0     # 0–100
    iv_rank_signal:     str   = "N/A"

    # Intraday IV behaviour
    iv_at_open:         float = 0.0     # IV when session opened
    iv_crush_pct:       float = 0.0     # % IV has dropped since open
    seller_conviction:  str   = "N/A"   # "High", "Moderate", "Low", "Nervous"

    # IV surface slope (put skew across strikes for charting)
    iv_by_strike_call:  Dict[float, float] = field(default_factory=dict)
    iv_by_strike_put:   Dict[float, float] = field(default_factory=dict)

    # Gamma imbalance signal (translated from CalculateGammaSignal())
    gamma_signal:       str   = "N/A"

    narrative:          str   = ""


# ---------------------------------------------------------------------------
# IV Skew Module
# ---------------------------------------------------------------------------

class IvSkewModule:
    """
    Calculates IV skew, IV rank, and intraday IV behaviour.

    Faithfully translates all IV-related logic from
    SignalGenerationService.cs — CalculateIvSkewSignal(),
    CalculateIvRankAndPercentile(), CalculateGammaSignal().
    """

    _SKEW_HISTORY_LEN = 20      # From C#: history.Count > 20 → RemoveAt(0)
    _OTM_GAMMA_COUNT  = 4       # From C#: const int otmCount = 4

    def __init__(self, bus: EventBus, store: Store) -> None:
        self._bus   = bus
        self._store = store

        # Per-symbol state
        self._skew_history:    Dict[str, List[float]] = {}
        self._iv_at_open:      Dict[str, float]       = {}
        self._snapshot_taken:  Dict[str, bool]        = {}

        bus.subscribe(ChainUpdateEvent, self.on_chain_update)
        bus.subscribe(SessionEvent,     self.on_session)

    async def on_session(self, event: SessionEvent) -> None:
        if event.event_type == "OPEN":
            # Reset intraday state at session open
            self._iv_at_open.clear()
            self._snapshot_taken.clear()

    async def on_chain_update(self, event: ChainUpdateEvent) -> None:
        result = await self.calculate(event.snapshot)
        if result:
            logger.debug(
                f"[IvSkew] {result.underlying_symbol} "
                f"SkewRatio={result.skew_ratio:.3f} "
                f"IVR={result.iv_rank:.1f} "
                f"Signal={result.skew_signal}"
            )
            await self._bus.publish(IvSkewEvent(result=result))

    async def calculate(
        self,
        snapshot: OptionChainSnapshot,
    ) -> Optional[IvSkewResult]:
        rows = snapshot.rows
        if not rows:
            return None

        spot = snapshot.underlying_ltp
        sym  = snapshot.underlying_symbol

        # ---- Find ATM row ----
        atm_row = min(rows, key=lambda r: abs(r.strike_price - spot))

        # ---- Find first valid OTM on each side ----
        otm_call = next(
            (r for r in sorted(rows, key=lambda r: r.strike_price)
             if r.strike_price > atm_row.strike_price and r.call.iv > 0),
            None
        )
        otm_put = next(
            (r for r in sorted(rows, key=lambda r: r.strike_price, reverse=True)
             if r.strike_price < atm_row.strike_price and r.put.iv > 0),
            None
        )

        # ---- ATM IVs ----
        atm_call_iv = atm_row.call.iv
        atm_put_iv  = atm_row.put.iv
        atm_iv_avg  = (atm_call_iv + atm_put_iv) / 2 if (atm_call_iv + atm_put_iv) > 0 else 0.0

        # ---- IV surface for charting ----
        iv_by_strike_call = {r.strike_price: r.call.iv for r in rows if r.call.iv > 0}
        iv_by_strike_put  = {r.strike_price: r.put.iv  for r in rows if r.put.iv  > 0}

        # ---- Skew ratio ----
        # Translated from CalculateIvSkewSignal():
        # result.SkewRatio = otmPut.IV / otmCall.IV
        skew_ratio    = 0.0
        skew_ratio_ma = 0.0
        skew_signal   = "N/A"

        if otm_call and otm_put and otm_call.call.iv > 0 and otm_put.put.iv > 0:
            skew_ratio = otm_put.put.iv / otm_call.call.iv

            # Update 20-period history
            history = self._skew_history.setdefault(sym, [])
            history.append(skew_ratio)
            if len(history) > self._SKEW_HISTORY_LEN:
                history.pop(0)

            # Signal from ratio vs MA (translated from C# divergence logic)
            if len(history) > 10:
                skew_ratio_ma = sum(history) / len(history)
                is_price_up = spot > snapshot.underlying_ltp * 0.999  # Approximate
                skew_signal = self._classify_skew(
                    skew_ratio, skew_ratio_ma, is_price_up
                )

        # ---- IV Rank and Percentile ----
        # Translated from CalculateIvRankAndPercentile()
        iv_rank      = 0.0
        iv_percentile = 0.0
        iv_rank_signal = "N/A"

        if atm_iv_avg > 0:
            iv_key = f"{sym}_ATM"
            # Record snapshot once per day after 10:30 IST
            ist_now = datetime.now(IST).time()
            if ist_now >= IV_SNAPSHOT_TIME and not self._snapshot_taken.get(sym):
                await self._store.record_iv_snapshot(iv_key, atm_iv_avg)
                self._snapshot_taken[sym] = True

            iv_history = await self._store.get_iv_history(iv_key, days=90)

            if len(iv_history) >= MIN_HISTORY_FOR_RANK:
                iv_rank, iv_percentile = self._calculate_rank_percentile(
                    atm_iv_avg, iv_history
                )
                iv_rank_signal = self._iv_rank_signal(iv_rank)

        # ---- Intraday IV behaviour ----
        if sym not in self._iv_at_open and atm_iv_avg > 0:
            self._iv_at_open[sym] = atm_iv_avg

        iv_at_open   = self._iv_at_open.get(sym, atm_iv_avg)
        iv_crush_pct = 0.0
        if iv_at_open > 0 and atm_iv_avg > 0:
            iv_crush_pct = (iv_at_open - atm_iv_avg) / iv_at_open * 100

        seller_conviction = self._seller_conviction(
            atm_iv_avg, iv_crush_pct, skew_ratio
        )

        # ---- Gamma imbalance signal ----
        # Translated from CalculateGammaSignal()
        gamma_signal = self._calculate_gamma_signal(rows, atm_row)

        result = IvSkewResult(
            underlying_symbol=sym,
            underlying_ltp=spot,
            expiry=snapshot.expiry,
            timestamp=snapshot.timestamp,
            atm_call_iv=atm_call_iv,
            atm_put_iv=atm_put_iv,
            atm_iv_avg=atm_iv_avg,
            otm_call_iv=otm_call.call.iv if otm_call else 0.0,
            otm_put_iv=otm_put.put.iv    if otm_put  else 0.0,
            skew_ratio=skew_ratio,
            skew_ratio_ma=skew_ratio_ma,
            skew_signal=skew_signal,
            iv_rank=iv_rank,
            iv_percentile=iv_percentile,
            iv_rank_signal=iv_rank_signal,
            iv_at_open=iv_at_open,
            iv_crush_pct=iv_crush_pct,
            seller_conviction=seller_conviction,
            iv_by_strike_call=iv_by_strike_call,
            iv_by_strike_put=iv_by_strike_put,
            gamma_signal=gamma_signal,
            narrative=self._build_narrative(
                skew_ratio, skew_signal, iv_rank,
                iv_rank_signal, seller_conviction
            ),
        )
        return result

    # ------------------------------------------------------------------
    # Skew classification — translated from C# divergence logic
    # ------------------------------------------------------------------

    @staticmethod
    def _classify_skew(
        ratio: float,
        ratio_ma: float,
        is_price_up: bool,
    ) -> str:
        """
        Translated directly from CalculateIvSkewSignal() divergence block.
        """
        # Divergence signals (from C#)
        if is_price_up and ratio > ratio_ma * 1.05:
            return "Bearish Divergence (Price Up, Fear Up)"
        if not is_price_up and ratio < ratio_ma * 0.95:
            return "Bullish Divergence (Price Down, Fear Down)"

        # Absolute skew levels
        if ratio > 1.3:
            return "Strong Put Skew — High Fear"
        elif ratio > 1.1:
            return "Mild Put Skew — Cautious"
        elif ratio < 0.9:
            return "Call Skew — Greed / Complacency"
        else:
            return "Balanced Skew — Neutral"

    # ------------------------------------------------------------------
    # IV Rank / Percentile — translated from CalculateIvRankAndPercentile()
    # ------------------------------------------------------------------

    @staticmethod
    def _calculate_rank_percentile(
        current_iv: float,
        iv_history: List[float],
    ) -> tuple[float, float]:
        """
        Translated from CalculateIvRankAndPercentile() in SignalGenerationService.cs
        """
        history_with_current = iv_history + [current_iv]

        hist_high = max(history_with_current)
        hist_low  = min(history_with_current)
        hist_range = hist_high - hist_low

        # IV Rank: where is current IV in the 90-day high/low range
        iv_rank = ((current_iv - hist_low) / hist_range * 100) if hist_range > 0 else 0.0

        # IV Percentile: what % of historical days had lower IV than today
        lower_count = sum(1 for iv in iv_history if iv < current_iv)
        iv_percentile = (lower_count / len(iv_history) * 100) if iv_history else 0.0

        return round(iv_rank, 1), round(iv_percentile, 1)

    @staticmethod
    def _iv_rank_signal(iv_rank: float) -> str:
        if iv_rank >= 80:
            return "Very High IVR — Premium very expensive (seller's market)"
        elif iv_rank >= 60:
            return "High IVR — Premium expensive"
        elif iv_rank >= 40:
            return "Moderate IVR — Premium fair"
        elif iv_rank >= 20:
            return "Low IVR — Premium cheap"
        else:
            return "Very Low IVR — Premium very cheap (rare buyer window)"

    # ------------------------------------------------------------------
    # Seller conviction — new regime signal
    # ------------------------------------------------------------------

    @staticmethod
    def _seller_conviction(
        current_iv: float,
        iv_crush_pct: float,
        skew_ratio: float,
    ) -> str:
        """
        In the pinned market regime:
        - IV crushing steadily = sellers confident, pin holding
        - IV flat = sellers present but not aggressive
        - IV rising vs flat price = sellers nervous, unpin risk
        """
        if current_iv <= 0:
            return "N/A"

        if iv_crush_pct >= 15:
            return "High — IV crushing, pin likely holding"
        elif iv_crush_pct >= 5:
            if skew_ratio > 1.2:
                return "Moderate — IV crushing but put fear elevated"
            return "Moderate — IV crushing normally"
        elif iv_crush_pct >= 0:
            return "Low — IV barely moving, sellers cautious"
        else:
            # IV expanding = negative crush
            if abs(iv_crush_pct) >= 10:
                return "Nervous — IV expanding, sellers at risk"
            return "Uncertain — IV slightly elevated"

    # ------------------------------------------------------------------
    # Gamma imbalance — translated from CalculateGammaSignal()
    # ------------------------------------------------------------------

    def _calculate_gamma_signal(self, rows, atm_row) -> str:
        """
        Translated from CalculateGammaSignal() in SignalGenerationService.cs.
        Compares total OTM call gamma vs OTM put gamma across 4 strikes each side.
        """
        sorted_rows = sorted(rows, key=lambda r: r.strike_price)
        atm_idx = next(
            (i for i, r in enumerate(sorted_rows)
             if r.strike_price == atm_row.strike_price),
            -1
        )
        if atm_idx < 0:
            return "N/A"

        otm_calls = sorted_rows[atm_idx + 1: atm_idx + 1 + self._OTM_GAMMA_COUNT]
        otm_puts  = list(reversed(sorted_rows[max(0, atm_idx - self._OTM_GAMMA_COUNT): atm_idx]))

        if len(otm_calls) < self._OTM_GAMMA_COUNT or len(otm_puts) < self._OTM_GAMMA_COUNT:
            return "Insufficient OTM Strikes"

        total_call_gamma = sum(r.call.gamma for r in otm_calls)
        total_put_gamma  = sum(r.put.gamma  for r in otm_puts)
        total_gamma      = total_call_gamma + total_put_gamma

        if total_gamma == 0:
            return "N/A"

        # Imbalance ratio (translated from C# internalRatio calculation)
        # userRatio default = 3, internalRatio = (3-1)/(3+1) = 0.5
        internal_ratio = 0.5
        difference = total_call_gamma - total_put_gamma
        calculated_ratio = abs(difference) / total_gamma

        if calculated_ratio > internal_ratio:
            return (
                "High OTM Call Gamma" if total_call_gamma > total_put_gamma
                else "High OTM Put Gamma"
            )

        if total_call_gamma > 0 and total_put_gamma > 0:
            return "Balanced OTM Gamma"

        return "Low OTM Gamma"

    # ------------------------------------------------------------------
    # Narrative
    # ------------------------------------------------------------------

    @staticmethod
    def _build_narrative(
        skew_ratio: float,
        skew_signal: str,
        iv_rank: float,
        iv_rank_signal: str,
        seller_conviction: str,
    ) -> str:
        parts = []
        if skew_signal not in ("N/A", ""):
            parts.append(f"Skew: {skew_signal} (ratio {skew_ratio:.2f}).")
        if iv_rank_signal not in ("N/A", ""):
            parts.append(f"IVR {iv_rank:.0f}: {iv_rank_signal}.")
        if seller_conviction not in ("N/A", ""):
            parts.append(f"Seller conviction: {seller_conviction}.")
        return " ".join(parts) if parts else "Insufficient data."


# ---------------------------------------------------------------------------
# IV Skew event
# ---------------------------------------------------------------------------

@dataclass
class IvSkewEvent:
    result: IvSkewResult
    timestamp: datetime = field(default_factory=datetime.utcnow)
