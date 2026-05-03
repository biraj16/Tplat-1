"""
analysis/price_action/market_profile.py

Market Profile: TPO construction, Volume Profile, Initial Balance,
daily bias analysis, and yesterday's profile reference signals.

Translated from:
  TradingConsole.Wpf/Services/MarketProfileService.cs
  TradingConsole.Wpf/Services/Analysis/SignalGenerationService.cs
    → UpdateMarketProfile()
    → GetInitialBalanceSignal()
    → AnalyzePriceRelativeToYesterdayProfile()
    → RunDailyBiasAnalysis()
    → GetTickSize()

Market Profile TPO periods map IST time to a letter:
  09:15–09:45 → A,  09:45–10:15 → B,  etc.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from data.models import (
    Candle,
    MarketProfileData,
    TpoInfo,
    VolumeProfileInfo,
)

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

# TPO period boundaries (IST) — 30-minute periods A through M
_TPO_PERIODS: List[Tuple[time, time, str]] = [
    (time(9, 15),  time(9, 45),  "A"),
    (time(9, 45),  time(10, 15), "B"),
    (time(10, 15), time(10, 45), "C"),
    (time(10, 45), time(11, 15), "D"),
    (time(11, 15), time(11, 45), "E"),
    (time(11, 45), time(12, 15), "F"),
    (time(12, 15), time(12, 45), "G"),
    (time(12, 45), time(13, 15), "H"),
    (time(13, 15), time(13, 45), "I"),
    (time(13, 45), time(14, 15), "J"),
    (time(14, 15), time(14, 45), "K"),
    (time(14, 45), time(15, 15), "L"),
    (time(15, 15), time(15, 30), "M"),
]


# ---------------------------------------------------------------------------
# Live market profile builder
# ---------------------------------------------------------------------------

class LiveMarketProfile:
    """
    Builds the current session's TPO + Volume Profile from candles.

    Translated from SignalGenerationService.UpdateMarketProfile() and
    the MarketProfile WPF class.

    One instance per instrument per session.
    Reset at session open.
    """

    def __init__(self, tick_size: float = 1.0) -> None:
        self.tick_size: float = tick_size

        # TPO map: quantized_price → list of period letters
        self.tpo_levels:    Dict[float, List[str]] = {}
        # Volume map: quantized_price → accumulated volume
        self.volume_levels: Dict[float, int]       = {}

        # Derived metrics (recalculated after every update)
        self.poc:     float = 0.0    # Point of Control (TPO)
        self.vah:     float = 0.0    # Value Area High
        self.val:     float = 0.0    # Value Area Low
        self.vol_poc: float = 0.0    # Volume POC

        # Initial Balance
        self.ib_high: float = 0.0
        self.ib_low:  float = float("inf")
        self.ib_set:  bool  = False

        # IB breakout state
        self._ib_breakout:  bool = False
        self._ib_breakdown: bool = False

    def update(self, candle: Candle) -> None:
        """
        Update profile with a newly closed candle.
        Translated from UpdateMarketProfile() in SignalGenerationService.cs
        """
        ist_time = candle.timestamp.astimezone(IST).time()

        # Update Initial Balance (period A: 9:15–9:45)
        if time(9, 15) <= ist_time < time(9, 45):
            self.ib_high = max(self.ib_high, candle.high)
            self.ib_low  = min(self.ib_low,  candle.low)
            self.ib_set  = True

        period = self._get_tpo_period(ist_time)

        # Build price range for this candle
        price_range: List[float] = []
        p = self.quantize(candle.low)
        while p <= candle.high:
            price_range.append(p)
            p = round(p + self.tick_size, 6)

        if not price_range:
            return

        vol_per_tick = candle.volume // len(price_range) if price_range else 0

        for price in price_range:
            # TPO
            if price not in self.tpo_levels:
                self.tpo_levels[price] = []
            if period and period not in self.tpo_levels[price]:
                self.tpo_levels[price].append(period)
            # Volume
            self.volume_levels[price] = self.volume_levels.get(price, 0) + vol_per_tick

        self._calculate_metrics()

    def quantize(self, price: float) -> float:
        """Snap price to nearest tick."""
        return round(round(price / self.tick_size) * self.tick_size, 6)

    def get_ib_signal(self, ltp: float) -> str:
        """
        Translate from GetInitialBalanceSignal() in SignalGenerationService.cs
        """
        if not self.ib_set:
            return "IB Forming"

        if ltp > self.ib_high and not self._ib_breakout:
            self._ib_breakout  = True
            self._ib_breakdown = False
            return "IB Breakout"

        if ltp < self.ib_low and not self._ib_breakdown:
            self._ib_breakdown = True
            self._ib_breakout  = False
            return "IB Breakdown"

        if ltp > self.ib_high and self._ib_breakout:
            return "IB Extension Up"

        if ltp < self.ib_low and self._ib_breakdown:
            return "IB Extension Down"

        return "Inside IB"

    def to_profile_data(self, date: datetime) -> MarketProfileData:
        """Snapshot the live profile into a persistable MarketProfileData."""
        return MarketProfileData(
            date=date,
            tpo=TpoInfo(
                point_of_control=self.poc,
                value_area_high=self.vah,
                value_area_low=self.val,
            ),
            volume_profile=VolumeProfileInfo(volume_poc=self.vol_poc),
            tpo_counts={str(k): len(v) for k, v in self.tpo_levels.items()},
            volume_levels={str(k): v for k, v in self.volume_levels.items()},
        )

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _calculate_metrics(self) -> None:
        """
        Calculate POC, VAH, VAL, Volume POC.
        Value Area = 70% of total TPO count, centred on POC.
        Translated from MarketProfile.CalculateProfileMetrics()
        """
        if not self.tpo_levels:
            return

        # TPO POC = price with most TPO letters
        self.poc = max(
            self.tpo_levels,
            key=lambda p: len(self.tpo_levels[p]),
        )

        # Volume POC
        if self.volume_levels:
            self.vol_poc = max(self.volume_levels, key=lambda p: self.volume_levels[p])

        # Value Area — 70% of total TPOs
        total_tpos = sum(len(v) for v in self.tpo_levels.values())
        target     = total_tpos * 0.70

        sorted_prices = sorted(self.tpo_levels.keys())
        poc_idx = sorted_prices.index(self.poc) if self.poc in sorted_prices else 0

        vah_idx = poc_idx
        val_idx = poc_idx
        covered = len(self.tpo_levels[self.poc])

        lo, hi = poc_idx - 1, poc_idx + 1

        while covered < target:
            add_above = self.tpo_levels[sorted_prices[hi]] if hi < len(sorted_prices) else []
            add_below = self.tpo_levels[sorted_prices[lo]] if lo >= 0 else []

            if len(add_above) >= len(add_below) and hi < len(sorted_prices):
                covered += len(add_above)
                vah_idx  = hi
                hi      += 1
            elif lo >= 0:
                covered += len(add_below)
                val_idx  = lo
                lo      -= 1
            else:
                break

        self.vah = sorted_prices[vah_idx]
        self.val = sorted_prices[val_idx]

    @staticmethod
    def _get_tpo_period(t: time) -> Optional[str]:
        for start, end, letter in _TPO_PERIODS:
            if start <= t < end:
                return letter
        return None


# ---------------------------------------------------------------------------
# Static signal functions
# ---------------------------------------------------------------------------

def price_vs_yesterday(ltp: float, prev_day: Optional[MarketProfileData]) -> str:
    """
    Translated from AnalyzePriceRelativeToYesterdayProfile()
    """
    if prev_day is None or ltp == 0:
        return "N/A"

    if ltp > prev_day.tpo.value_area_high:
        return "Trading Above Y-VAH"
    if ltp < prev_day.tpo.value_area_low:
        return "Trading Below Y-VAL"
    return "Trading Inside Y-Value"


def daily_bias_from_profiles(
    profiles: List[MarketProfileData],
) -> Tuple[str, str]:
    """
    3-day profile structure analysis for daily bias and market structure.
    Translated from RunDailyBiasAnalysis() in SignalGenerationService.cs

    Returns: (market_structure, daily_bias)
    """
    if len(profiles) < 3:
        return "Unknown", "Insufficient History"

    sorted_p = sorted(profiles, key=lambda p: p.date, reverse=True)
    p1, p2, p3 = sorted_p[0], sorted_p[1], sorted_p[2]

    is_p1_higher = p1.tpo.value_area_low  > p2.tpo.value_area_high
    is_p2_higher = p2.tpo.value_area_low  > p3.tpo.value_area_high
    is_p1_ov_hi  = p1.tpo.point_of_control > p2.tpo.value_area_high
    is_p2_ov_hi  = p2.tpo.point_of_control > p3.tpo.value_area_high

    if (is_p1_higher and is_p2_higher) or (is_p1_ov_hi and is_p2_ov_hi):
        return "Trending Up", "Bullish"

    is_p1_lower  = p1.tpo.value_area_high < p2.tpo.value_area_low
    is_p2_lower  = p2.tpo.value_area_high < p3.tpo.value_area_low
    is_p1_ov_lo  = p1.tpo.point_of_control < p2.tpo.value_area_low
    is_p2_ov_lo  = p2.tpo.point_of_control < p3.tpo.value_area_low

    if (is_p1_lower and is_p2_lower) or (is_p1_ov_lo and is_p2_ov_lo):
        return "Trending Down", "Bearish"

    return "Balancing", "Neutral / Rotational"


def get_tick_size(instrument_type: str) -> float:
    """
    Translated from GetTickSize() in SignalGenerationService.cs
    INDEX = 1.0, everything else = 0.05
    """
    return 1.0 if instrument_type == "INDEX" else 0.05
