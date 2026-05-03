"""
analysis/oi_walls.py

OI Walls — call wall, put wall, GEX profile, and intraday OI change.

In the seller-dominated regime:
  - Call wall = where call sellers are positioned (resistance)
  - Put wall = where put sellers are positioned (support)
  - The range between put wall and call wall = the day's effective range
  - A break through either wall with volume = potential unpin

GEX (Gamma Exposure) is ported directly from GexViewModel.cs:
  callGex = gamma * OI * 100 * spot² * 0.0001
  netGex  = callGex - putGex

GEX flip point = strike where gamma balance shifts from call-dominated
to put-dominated. Below flip = negative GEX territory (volatile).

Intraday OI change uses the SQLite snapshots written every 60s.

Subscribes to: ChainUpdateEvent
Publishes:     OiWallsEvent
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from data.events import ChainUpdateEvent, EventBus
from data.models import OptionChainSnapshot, OptionChainRow
from data.store import Store

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Output dataclasses
# ---------------------------------------------------------------------------

@dataclass
class OiWallLevel:
    """A single OI wall level with context."""
    strike:     float
    call_oi:    int
    put_oi:     int
    combined_oi: int
    is_call_wall: bool
    is_put_wall:  bool


@dataclass
class GexProfile:
    """
    GEX at each strike + summary metrics.
    Translated directly from GexViewModel.UpdateGexData()
    """
    net_gex_by_strike:  Dict[float, float] = field(default_factory=dict)
    call_gex_by_strike: Dict[float, float] = field(default_factory=dict)
    put_gex_by_strike:  Dict[float, float] = field(default_factory=dict)
    total_net_gex:      float = 0.0
    max_gex_level:      float = 0.0    # Strike with highest absolute GEX
    gex_flip_point:     float = 0.0    # Strike where GEX transitions positive→negative
    is_negative_gex:    bool  = False  # True = dealers short gamma = volatile regime


@dataclass
class OiChangeSnapshot:
    """OI change since session start for a strike."""
    strike:      float
    call_oi_now: int
    put_oi_now:  int
    call_oi_chg: int    # Change since first snapshot today
    put_oi_chg:  int


@dataclass
class OiWallsResult:
    """Full OI walls analysis result."""
    underlying_symbol:  str
    underlying_ltp:     float
    expiry:             str
    timestamp:          datetime

    # Primary walls
    call_wall:          Optional[OiWallLevel] = None   # Strongest call OI above spot
    put_wall:           Optional[OiWallLevel] = None   # Strongest put OI below spot
    secondary_call_wall: Optional[OiWallLevel] = None
    secondary_put_wall:  Optional[OiWallLevel] = None

    # Wall range
    wall_range_high:    float = 0.0
    wall_range_low:     float = 0.0
    wall_range_width:   float = 0.0

    # PCR
    pcr_overall:        float = 0.0    # Total put OI / total call OI
    pcr_atm:            float = 0.0    # PCR at ATM ± 3 strikes
    pcr_signal:         str   = "Neutral"

    # GEX
    gex:                GexProfile = field(default_factory=GexProfile)

    # OI change (intraday)
    oi_changes:         List[OiChangeSnapshot] = field(default_factory=list)
    call_oi_building:   bool = False    # Net call OI adding across chain
    put_oi_building:    bool = False    # Net put OI adding across chain

    # Full OI data for charting
    call_oi_by_strike:  Dict[float, int] = field(default_factory=dict)
    put_oi_by_strike:   Dict[float, int] = field(default_factory=dict)

    # Narrative
    narrative:          str = ""


# ---------------------------------------------------------------------------
# OI Walls module
# ---------------------------------------------------------------------------

class OiWallsModule:
    """
    Calculates OI walls, GEX profile, PCR, and intraday OI change.

    Uses live chain data from ChainUpdateEvent plus historical OI
    snapshots from SQLite store for intraday change tracking.
    """

    def __init__(self, bus: EventBus, store: Store) -> None:
        self._bus   = bus
        self._store = store
        # Cache first OI snapshot of the day per symbol for change tracking
        self._day_open_oi: Dict[str, Dict[float, Tuple[int, int]]] = {}

        bus.subscribe(ChainUpdateEvent, self.on_chain_update)

    async def on_chain_update(self, event: ChainUpdateEvent) -> None:
        result = await self.calculate(event.snapshot)
        if result:
            logger.debug(
                f"[OiWalls] {result.underlying_symbol} "
                f"CallWall={result.call_wall.strike if result.call_wall else 'N/A'} "
                f"PutWall={result.put_wall.strike if result.put_wall else 'N/A'} "
                f"PCR={result.pcr_overall:.2f} NetGEX={result.gex.total_net_gex:.0f}"
            )
            await self._bus.publish(OiWallsEvent(result=result))

    async def calculate(
        self,
        snapshot: OptionChainSnapshot,
    ) -> Optional[OiWallsResult]:
        rows = snapshot.rows
        if not rows:
            return None

        spot = snapshot.underlying_ltp
        sym  = snapshot.underlying_symbol

        # Store first snapshot of the day for OI change baseline
        if sym not in self._day_open_oi:
            self._day_open_oi[sym] = {
                row.strike_price: (row.call.oi, row.put.oi)
                for row in rows
            }

        # ---- Call / Put wall ----
        calls_above = [r for r in rows if r.strike_price > spot and r.call.oi > 0]
        puts_below  = [r for r in rows if r.strike_price < spot and r.put.oi > 0]

        call_wall = None
        secondary_call_wall = None
        if calls_above:
            sorted_calls = sorted(calls_above, key=lambda r: r.call.oi, reverse=True)
            call_wall = self._make_wall_level(sorted_calls[0], is_call=True)
            if len(sorted_calls) > 1:
                secondary_call_wall = self._make_wall_level(sorted_calls[1], is_call=True)

        put_wall = None
        secondary_put_wall = None
        if puts_below:
            sorted_puts = sorted(puts_below, key=lambda r: r.put.oi, reverse=True)
            put_wall = self._make_wall_level(sorted_puts[0], is_put=True)
            if len(sorted_puts) > 1:
                secondary_put_wall = self._make_wall_level(sorted_puts[1], is_put=True)

        # ---- Wall range ----
        wall_high = call_wall.strike if call_wall else spot + 100
        wall_low  = put_wall.strike  if put_wall  else spot - 100
        wall_width = wall_high - wall_low

        # ---- PCR ----
        total_call_oi = sum(r.call.oi for r in rows)
        total_put_oi  = sum(r.put.oi  for r in rows)
        pcr_overall   = (total_put_oi / total_call_oi) if total_call_oi > 0 else 0.0

        # ATM PCR — ±3 strikes around spot
        atm_rows = [r for r in rows if abs(r.strike_price - spot) <= 3 * self._get_strike_gap(rows)]
        atm_call_oi = sum(r.call.oi for r in atm_rows)
        atm_put_oi  = sum(r.put.oi  for r in atm_rows)
        pcr_atm = (atm_put_oi / atm_call_oi) if atm_call_oi > 0 else 0.0

        pcr_signal = self._pcr_signal(pcr_overall, pcr_atm)

        # ---- GEX ----
        gex = self._calculate_gex(rows, spot)

        # ---- OI change ----
        oi_changes    = self._calculate_oi_changes(rows, sym)
        call_building = sum(c.call_oi_chg for c in oi_changes) > 0
        put_building  = sum(c.put_oi_chg  for c in oi_changes) > 0

        # ---- Charts data ----
        call_oi_by_strike = {r.strike_price: r.call.oi for r in rows}
        put_oi_by_strike  = {r.strike_price: r.put.oi  for r in rows}

        result = OiWallsResult(
            underlying_symbol=sym,
            underlying_ltp=spot,
            expiry=snapshot.expiry,
            timestamp=snapshot.timestamp,
            call_wall=call_wall,
            put_wall=put_wall,
            secondary_call_wall=secondary_call_wall,
            secondary_put_wall=secondary_put_wall,
            wall_range_high=wall_high,
            wall_range_low=wall_low,
            wall_range_width=wall_width,
            pcr_overall=pcr_overall,
            pcr_atm=pcr_atm,
            pcr_signal=pcr_signal,
            gex=gex,
            oi_changes=oi_changes,
            call_oi_building=call_building,
            put_oi_building=put_building,
            call_oi_by_strike=call_oi_by_strike,
            put_oi_by_strike=put_oi_by_strike,
            narrative=self._build_narrative(
                call_wall, put_wall, pcr_signal, gex, spot, wall_width
            ),
        )
        return result

    # ------------------------------------------------------------------
    # GEX calculation — ported from GexViewModel.cs
    # ------------------------------------------------------------------

    @staticmethod
    def _calculate_gex(rows: List[OptionChainRow], spot: float) -> GexProfile:
        """
        GEX formula from GexViewModel.UpdateGexData():
          callGex = gamma * OI * 100 * spot² * 0.0001
          putGex  = gamma * OI * 100 * spot² * 0.0001  (subtracted)
          netGex  = callGex - putGex
        """
        net_by_strike:  Dict[float, float] = {}
        call_by_strike: Dict[float, float] = {}
        put_by_strike:  Dict[float, float] = {}

        total_call_gex = 0.0
        total_put_gex  = 0.0
        max_gex_value  = 0.0
        max_gex_level  = 0.0
        spot_sq = spot * spot

        for row in rows:
            call_gex = (row.call.gamma * row.call.oi * 100 * spot_sq * 0.0001)
            put_gex  = (row.put.gamma  * row.put.oi  * 100 * spot_sq * 0.0001)
            net_gex  = call_gex - put_gex

            call_by_strike[row.strike_price] = call_gex
            put_by_strike[row.strike_price]  = put_gex
            net_by_strike[row.strike_price]  = net_gex

            total_call_gex += call_gex
            total_put_gex  += put_gex

            if abs(net_gex) > abs(max_gex_value):
                max_gex_value = net_gex
                max_gex_level = row.strike_price

        total_net_gex = total_call_gex - total_put_gex

        # GEX flip point — last strike where call gamma > put gamma
        # Translated directly from GexViewModel.GexFlipPoint LINQ query
        flip_point = 0.0
        for row in sorted(rows, key=lambda r: r.strike_price):
            if (row.call.gamma * row.call.oi) > (row.put.gamma * row.put.oi):
                flip_point = row.strike_price

        return GexProfile(
            net_gex_by_strike=net_by_strike,
            call_gex_by_strike=call_by_strike,
            put_gex_by_strike=put_by_strike,
            total_net_gex=total_net_gex,
            max_gex_level=max_gex_level,
            gex_flip_point=flip_point,
            is_negative_gex=(total_net_gex < 0),
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _make_wall_level(
        row: OptionChainRow,
        is_call: bool = False,
        is_put: bool = False,
    ) -> OiWallLevel:
        return OiWallLevel(
            strike=row.strike_price,
            call_oi=row.call.oi,
            put_oi=row.put.oi,
            combined_oi=row.call.oi + row.put.oi,
            is_call_wall=is_call,
            is_put_wall=is_put,
        )

    @staticmethod
    def _get_strike_gap(rows: List[OptionChainRow]) -> float:
        if len(rows) < 2:
            return 50.0
        gaps = [rows[i+1].strike_price - rows[i].strike_price for i in range(len(rows)-1)]
        return min(g for g in gaps if g > 0) if gaps else 50.0

    def _calculate_oi_changes(
        self,
        rows: List[OptionChainRow],
        sym: str,
    ) -> List[OiChangeSnapshot]:
        """Compare current OI vs day-open baseline."""
        baseline = self._day_open_oi.get(sym, {})
        changes  = []
        for row in rows:
            base_call, base_put = baseline.get(row.strike_price, (0, 0))
            changes.append(OiChangeSnapshot(
                strike=row.strike_price,
                call_oi_now=row.call.oi,
                put_oi_now=row.put.oi,
                call_oi_chg=row.call.oi - base_call,
                put_oi_chg=row.put.oi - base_put,
            ))
        return changes

    @staticmethod
    def _pcr_signal(pcr: float, pcr_atm: float) -> str:
        # ATM PCR is more relevant for intraday
        if pcr_atm > 1.5:
            return "Heavily Bullish (Puts dominant)"
        elif pcr_atm > 1.2:
            return "Bullish"
        elif pcr_atm > 0.8:
            return "Neutral"
        elif pcr_atm > 0.5:
            return "Bearish"
        else:
            return "Heavily Bearish (Calls dominant)"

    @staticmethod
    def _build_narrative(
        call_wall: Optional[OiWallLevel],
        put_wall:  Optional[OiWallLevel],
        pcr_signal: str,
        gex: GexProfile,
        spot: float,
        wall_width: float,
    ) -> str:
        parts = []

        if call_wall and put_wall:
            parts.append(
                f"Range: {put_wall.strike:.0f}–{call_wall.strike:.0f} "
                f"({wall_width:.0f} pts)."
            )
        elif call_wall:
            parts.append(f"Call wall at {call_wall.strike:.0f}.")
        elif put_wall:
            parts.append(f"Put wall at {put_wall.strike:.0f}.")

        parts.append(f"PCR: {pcr_signal}.")

        if gex.is_negative_gex:
            parts.append(
                f"Negative GEX ({gex.total_net_gex:.0f}) — "
                f"dealers short gamma, amplified moves possible."
            )
        else:
            parts.append(
                f"Positive GEX ({gex.total_net_gex:.0f}) — "
                f"dealers long gamma, mean-reversion bias."
            )

        if gex.gex_flip_point:
            rel = "above" if spot > gex.gex_flip_point else "below"
            parts.append(f"GEX flip at {gex.gex_flip_point:.0f} — spot is {rel}.")

        return " ".join(parts)


# ---------------------------------------------------------------------------
# OI walls event
# ---------------------------------------------------------------------------

@dataclass
class OiWallsEvent:
    result: OiWallsResult
    timestamp: datetime = field(default_factory=datetime.utcnow)
