"""
dashboard/components/charts.py

All Plotly figure builders for the dashboard.

Each function takes analysis result objects and returns a go.Figure.
Dash callbacks call these to refresh charts on interval.

Charts:
  1. build_candle_chart()    — OHLCV candlestick + OI walls + max pain overlay
  2. build_oi_chart()        — OI by strike bar chart (call/put side-by-side)
  3. build_gex_chart()       — Net GEX by strike bar chart
  4. build_iv_surface()      — IV skew surface (call IV and put IV by strike)
  5. build_pain_chart()      — Strike pain values (max pain visualisation)
  6. build_pin_gauge()       — Pin distance gauge
"""

from __future__ import annotations

from typing import Dict, List, Optional

import plotly.graph_objects as go
from plotly.subplots import make_subplots

from analysis.iv_skew import IvSkewResult
from analysis.max_pain import MaxPainResult
from analysis.oi_walls import OiWallsResult
from analysis.opening_range import PinDistanceResult
from data.models import Candle

# ---------------------------------------------------------------------------
# Colour palette — dark theme consistent with TradingView
# ---------------------------------------------------------------------------

DARK_BG      = "#131722"
PANEL_BG     = "#1e222d"
GRID_COLOR   = "#2a2e39"
TEXT_COLOR   = "#d1d4dc"
GREEN        = "#26a69a"
RED          = "#ef5350"
BLUE         = "#2962ff"
ORANGE       = "#ff9800"
PURPLE       = "#ab47bc"
YELLOW       = "#ffeb3b"
CALL_COLOR   = "#26a69a"    # green for calls
PUT_COLOR    = "#ef5350"    # red for puts
GEX_POS      = "#2962ff"    # blue for positive GEX
GEX_NEG      = "#ef5350"    # red for negative GEX

_LAYOUT_BASE = dict(
    paper_bgcolor=DARK_BG,
    plot_bgcolor=PANEL_BG,
    font=dict(color=TEXT_COLOR, size=11),
    margin=dict(l=50, r=20, t=30, b=40),
    xaxis=dict(gridcolor=GRID_COLOR, showgrid=True),
    yaxis=dict(gridcolor=GRID_COLOR, showgrid=True),
)


# ---------------------------------------------------------------------------
# 1. Candlestick chart with overlays
# ---------------------------------------------------------------------------

def build_candle_chart(
    candles:     List[Candle],
    oi_walls:    Optional[OiWallsResult] = None,
    max_pain:    Optional[MaxPainResult] = None,
    opening_range_high: float = 0.0,
    opening_range_low:  float = 0.0,
    symbol:      str = "",
    tf_minutes:  int = 5,
) -> go.Figure:
    """
    Primary price chart: candlesticks + VWAP + key level overlays.

    Overlays (drawn as horizontal lines):
      - Max pain strike (yellow dashed)
      - Call wall (green dashed)
      - Put wall (red dashed)
      - Opening range high/low (white dotted)
      - VWAP (blue line on candles)
    """
    if not candles:
        return _empty_chart(f"{symbol} {tf_minutes}m — No data")

    fig = make_subplots(
        rows=2, cols=1,
        shared_xaxes=True,
        row_heights=[0.78, 0.22],
        vertical_spacing=0.02,
    )

    timestamps = [c.timestamp for c in candles]
    opens      = [c.open     for c in candles]
    highs      = [c.high     for c in candles]
    lows       = [c.low      for c in candles]
    closes     = [c.close    for c in candles]
    volumes    = [c.volume   for c in candles]
    vwaps      = [c.vwap     for c in candles if c.vwap > 0]
    vwap_ts    = [c.timestamp for c in candles if c.vwap > 0]

    # Candlesticks
    fig.add_trace(go.Candlestick(
        x=timestamps, open=opens, high=highs, low=lows, close=closes,
        name=f"{symbol} {tf_minutes}m",
        increasing_line_color=GREEN,
        decreasing_line_color=RED,
        increasing_fillcolor=GREEN,
        decreasing_fillcolor=RED,
        line=dict(width=1),
    ), row=1, col=1)

    # VWAP line
    if vwaps:
        fig.add_trace(go.Scatter(
            x=vwap_ts, y=vwaps,
            name="VWAP", mode="lines",
            line=dict(color=BLUE, width=1.5, dash="dot"),
        ), row=1, col=1)

    # Volume bars
    vol_colors = [
        GREEN if c.close >= c.open else RED
        for c in candles
    ]
    fig.add_trace(go.Bar(
        x=timestamps, y=volumes,
        name="Volume",
        marker_color=vol_colors,
        opacity=0.6,
    ), row=2, col=1)

    # ---- Key level overlays ----
    y_min = min(lows)  * 0.999
    y_max = max(highs) * 1.001

    def _hline(y: float, color: str, dash: str, name: str) -> None:
        if y <= 0:
            return
        fig.add_shape(
            type="line",
            x0=timestamps[0], x1=timestamps[-1],
            y0=y, y1=y,
            line=dict(color=color, width=1, dash=dash),
            row=1, col=1,
        )
        fig.add_annotation(
            x=timestamps[-1], y=y,
            text=f" {name} {y:.0f}",
            showarrow=False,
            xanchor="left",
            font=dict(color=color, size=9),
            row=1, col=1,
        )

    # Max pain
    if max_pain:
        _hline(max_pain.max_pain_strike, YELLOW, "dash", "MP")

    # OI walls
    if oi_walls:
        if oi_walls.call_wall:
            _hline(oi_walls.call_wall.strike, GREEN, "dashdot", "CW")
        if oi_walls.put_wall:
            _hline(oi_walls.put_wall.strike, RED, "dashdot", "PW")

    # Opening range
    if opening_range_high > 0:
        _hline(opening_range_high, TEXT_COLOR, "dot", "OR-H")
    if opening_range_low > 0:
        _hline(opening_range_low, TEXT_COLOR, "dot", "OR-L")

    layout = dict(
        **_LAYOUT_BASE,
        title=dict(
            text=f"{symbol} {tf_minutes}m",
            font=dict(size=13),
        ),
        xaxis_rangeslider_visible=False,
        showlegend=False,
        height=500,
    )
    fig.update_layout(**layout)
    fig.update_yaxes(gridcolor=GRID_COLOR)
    fig.update_xaxes(gridcolor=GRID_COLOR)

    return fig


# ---------------------------------------------------------------------------
# 2. OI by strike chart
# ---------------------------------------------------------------------------

def build_oi_chart(
    oi_walls:   OiWallsResult,
    spot:       float,
    max_strikes: int = 30,
) -> go.Figure:
    """
    Horizontal bar chart: call OI (green) and put OI (red) by strike.
    Sorted by strike, spot price marked with vertical line.
    """
    if not oi_walls or not oi_walls.call_oi_by_strike:
        return _empty_chart("OI by Strike — No data")

    strikes = sorted(oi_walls.call_oi_by_strike.keys())

    # Filter to max_strikes around spot
    if len(strikes) > max_strikes:
        atm_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
        half = max_strikes // 2
        start = max(0, atm_idx - half)
        end   = min(len(strikes), atm_idx + half)
        strikes = strikes[start:end]

    call_ois = [oi_walls.call_oi_by_strike.get(s, 0) / 1000 for s in strikes]  # in '000
    put_ois  = [oi_walls.put_oi_by_strike.get(s, 0)  / 1000 for s in strikes]

    fig = go.Figure()

    fig.add_trace(go.Bar(
        x=call_ois, y=[f"{s:.0f}" for s in strikes],
        name="Call OI",
        orientation="h",
        marker_color=CALL_COLOR,
        opacity=0.8,
    ))

    fig.add_trace(go.Bar(
        x=[-v for v in put_ois],
        y=[f"{s:.0f}" for s in strikes],
        name="Put OI",
        orientation="h",
        marker_color=PUT_COLOR,
        opacity=0.8,
    ))

    # Spot line
    atm_label = f"{round(spot / 50) * 50:.0f}"
    fig.add_shape(
        type="line",
        x0=-(max(put_ois) * 1.1),
        x1=(max(call_ois) * 1.1),
        y0=atm_label, y1=atm_label,
        line=dict(color=YELLOW, width=1.5, dash="dash"),
    )

    fig.update_layout(
        **_LAYOUT_BASE,
        title="OI by Strike (000s)",
        barmode="overlay",
        bargap=0.1,
        height=450,
        xaxis_title="OI (000s)",
        yaxis_title="Strike",
        showlegend=True,
        legend=dict(
            x=0.01, y=0.99,
            bgcolor="rgba(0,0,0,0)",
            font=dict(size=10),
        ),
    )
    return fig


# ---------------------------------------------------------------------------
# 3. GEX by strike chart
# ---------------------------------------------------------------------------

def build_gex_chart(oi_walls: OiWallsResult, spot: float) -> go.Figure:
    """
    Net GEX by strike — positive (blue) and negative (red) bars.
    Translated from GexView.xaml CartesianChart.
    """
    if not oi_walls or not oi_walls.gex.net_gex_by_strike:
        return _empty_chart("GEX by Strike — No data")

    gex   = oi_walls.gex
    items = sorted(gex.net_gex_by_strike.items())
    strikes = [i[0] for i in items]
    values  = [i[1] for i in items]

    colors = [GEX_POS if v >= 0 else GEX_NEG for v in values]

    fig = go.Figure()
    fig.add_trace(go.Bar(
        x=strikes,
        y=values,
        marker_color=colors,
        name="Net GEX",
        opacity=0.85,
    ))

    # GEX flip point
    if gex.gex_flip_point:
        fig.add_vline(
            x=gex.gex_flip_point,
            line=dict(color=PURPLE, width=1.5, dash="dash"),
            annotation_text=f"Flip {gex.gex_flip_point:.0f}",
            annotation_font_color=PURPLE,
        )

    # Spot
    fig.add_vline(
        x=spot,
        line=dict(color=YELLOW, width=1, dash="dot"),
        annotation_text=f"Spot {spot:.0f}",
        annotation_font_color=YELLOW,
    )

    fig.update_layout(
        **_LAYOUT_BASE,
        title=dict(
            text=(
                f"Net GEX by Strike  |  Total: {gex.total_net_gex:.0f}  |  "
                f"MaxGEX: {gex.max_gex_level:.0f}  |  "
                f"Flip: {gex.gex_flip_point:.0f}"
            ),
            font=dict(size=11),
        ),
        height=350,
        xaxis_title="Strike",
        yaxis_title="Net GEX",
        showlegend=False,
    )
    return fig


# ---------------------------------------------------------------------------
# 4. IV skew surface
# ---------------------------------------------------------------------------

def build_iv_surface(iv_skew: IvSkewResult, spot: float) -> go.Figure:
    """
    IV smile/skew chart: call IV (green) and put IV (red) by strike.
    Shows the volatility surface — important for regime analysis.
    """
    if not iv_skew or not iv_skew.iv_by_strike_call:
        return _empty_chart("IV Surface — No data")

    call_strikes = sorted(iv_skew.iv_by_strike_call.keys())
    put_strikes  = sorted(iv_skew.iv_by_strike_put.keys())

    call_ivs = [iv_skew.iv_by_strike_call[s] * 100 for s in call_strikes]
    put_ivs  = [iv_skew.iv_by_strike_put[s]  * 100 for s in put_strikes]

    fig = go.Figure()

    fig.add_trace(go.Scatter(
        x=call_strikes, y=call_ivs,
        name="Call IV",
        mode="lines+markers",
        line=dict(color=CALL_COLOR, width=2),
        marker=dict(size=4),
    ))

    fig.add_trace(go.Scatter(
        x=put_strikes, y=put_ivs,
        name="Put IV",
        mode="lines+markers",
        line=dict(color=PUT_COLOR, width=2),
        marker=dict(size=4),
    ))

    # Spot line
    fig.add_vline(
        x=spot,
        line=dict(color=YELLOW, width=1, dash="dot"),
        annotation_text=f"Spot {spot:.0f}",
        annotation_font_color=YELLOW,
    )

    skew_text = (
        f"Skew Ratio: {iv_skew.skew_ratio:.3f}  |  "
        f"ATM IV: {iv_skew.atm_iv_avg*100:.1f}%  |  "
        f"IVR: {iv_skew.iv_rank:.0f}"
    )
    fig.update_layout(
        **_LAYOUT_BASE,
        title=dict(text=f"IV Surface  |  {skew_text}", font=dict(size=11)),
        height=350,
        xaxis_title="Strike",
        yaxis_title="IV (%)",
        showlegend=True,
        legend=dict(bgcolor="rgba(0,0,0,0)", font=dict(size=10)),
    )
    return fig


# ---------------------------------------------------------------------------
# 5. Max pain — strike pain visualisation
# ---------------------------------------------------------------------------

def build_pain_chart(
    max_pain: MaxPainResult,
    spot: float,
    max_strikes: int = 20,
) -> go.Figure:
    """
    Bar chart showing total option holder pain at each strike.
    Min bar = max pain strike. Gives visual sense of pin gravity.
    """
    if not max_pain or not max_pain.strike_pain:
        return _empty_chart("Max Pain — No data")

    items = sorted(max_pain.strike_pain.items())
    strikes = [i[0] for i in items]
    pains   = [i[1] for i in items]

    # Filter to max_strikes around spot
    if len(strikes) > max_strikes:
        atm_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
        half = max_strikes // 2
        start = max(0, atm_idx - half)
        end   = min(len(strikes), atm_idx + half)
        strikes = strikes[start:end]
        pains   = pains[start:end]

    mp = max_pain.max_pain_strike
    colors = [YELLOW if s == mp else BLUE for s in strikes]

    fig = go.Figure()
    fig.add_trace(go.Bar(
        x=strikes,
        y=pains,
        marker_color=colors,
        name="Total Pain",
        opacity=0.85,
    ))

    # Spot line
    fig.add_vline(
        x=spot,
        line=dict(color=RED, width=1.5, dash="dash"),
        annotation_text=f"Spot {spot:.0f}",
        annotation_font_color=RED,
    )

    dist_text = (
        f"{max_pain.distance_to_pin:+.0f} pts "
        f"({max_pain.distance_pct:+.2f}%) "
        f"{max_pain.direction}"
    )
    fig.update_layout(
        **_LAYOUT_BASE,
        title=dict(
            text=f"Max Pain: {mp:.0f}  |  Spot: {dist_text}  |  {max_pain.pin_strength} pin",
            font=dict(size=11),
        ),
        height=300,
        xaxis_title="Strike",
        yaxis_title="Total Pain (₹)",
        showlegend=False,
    )
    return fig


# ---------------------------------------------------------------------------
# 6. OI change intraday
# ---------------------------------------------------------------------------

def build_oi_change_chart(oi_walls: OiWallsResult, spot: float) -> go.Figure:
    """
    Shows net OI change since session open per strike.
    Green = OI building (new positions), Red = OI declining (covers).
    """
    if not oi_walls or not oi_walls.oi_changes:
        return _empty_chart("OI Change — No data")

    changes  = oi_walls.oi_changes
    strikes  = [c.strike for c in changes]
    call_chg = [c.call_oi_chg / 1000 for c in changes]
    put_chg  = [c.put_oi_chg  / 1000 for c in changes]

    fig = make_subplots(rows=2, cols=1, shared_xaxes=True,
                        row_heights=[0.5, 0.5], vertical_spacing=0.05)

    fig.add_trace(go.Bar(
        x=strikes, y=call_chg,
        marker_color=[GREEN if v >= 0 else RED for v in call_chg],
        name="Call OI Δ",
    ), row=1, col=1)

    fig.add_trace(go.Bar(
        x=strikes, y=put_chg,
        marker_color=[GREEN if v >= 0 else RED for v in put_chg],
        name="Put OI Δ",
    ), row=2, col=1)

    for row in [1, 2]:
        fig.add_vline(x=spot,
                      line=dict(color=YELLOW, width=1, dash="dot"),
                      row=row, col=1)

    fig.update_layout(
        **_LAYOUT_BASE,
        title="Intraday OI Change (000s)",
        height=300,
        showlegend=True,
        legend=dict(bgcolor="rgba(0,0,0,0)", font=dict(size=10)),
    )
    fig.update_yaxes(gridcolor=GRID_COLOR)
    return fig


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

def _empty_chart(title: str) -> go.Figure:
    fig = go.Figure()
    fig.update_layout(
        **_LAYOUT_BASE,
        title=title,
        annotations=[dict(
            text="Waiting for data...",
            x=0.5, y=0.5,
            xref="paper", yref="paper",
            showarrow=False,
            font=dict(color=TEXT_COLOR, size=13),
        )],
        height=300,
    )
    return fig


# ---------------------------------------------------------------------------
# 7. Buyer View — structure levels overlaid on 3m candles
# ---------------------------------------------------------------------------

# Colour per level type — chosen to be readable on dark bg at a glance
_LEVEL_COLORS = {
    "PDH":       ("#ef5350", "dash"),       # red dashed  — prior day high
    "PDL":       ("#26a69a", "dash"),       # green dashed — prior day low
    "PDC":       ("#d1d4dc", "dot"),        # white dotted — prior close
    "Prev VAH":  ("#ef5350", "dashdot"),
    "Prev VAL":  ("#26a69a", "dashdot"),
    "Prev POC":  ("#ffeb3b", "dashdot"),    # yellow — POC is always key
    "OR High":   ("#d1d4dc", "dot"),
    "OR Low":    ("#d1d4dc", "dot"),
    "Swing High":("#ff9800", "dot"),        # orange — intraday swings
    "Swing Low": ("#ff9800", "dot"),
    "Chop High": ("#ab47bc", "dashdot"),    # purple — chop zone
    "Chop Low":  ("#ab47bc", "dashdot"),
    "Call Wall": ("#26a69a", "longdash"),   # green — OI context
    "Put Wall":  ("#ef5350", "longdash"),   # red   — OI context
}

_SIGNAL_MARKER = {
    "Gamma Trap — Bullish":    ("triangle-up",   "#26a69a"),
    "Gamma Trap — Bearish":    ("triangle-down", "#ef5350"),
    "Chop Breakout — Bullish": ("triangle-up",   "#2962ff"),
    "Chop Breakout — Bearish": ("triangle-down", "#ff9800"),
}


def build_buyer_view_chart(
    candles:   "List[Candle]",
    structure: "Optional[Any]",        # StructureSnapshot
    signals:   "Optional[List[Any]]",  # List[BuyerSignal]
    symbol:    str = "",
) -> "go.Figure":
    """
    3m candlestick chart with:
      - All active StructureEngine levels as labelled horizontal lines
      - Chop zone shaded as a purple rectangle
      - Buyer signal markers (triangles) at their trigger candle
      - VWAP line
      - Volume sub-plot

    Level colours follow _LEVEL_COLORS above.
    OI-derived levels (Call Wall / Put Wall) are drawn lighter to indicate
    they are context, not primary entry triggers.
    """
    if not candles:
        return _empty_chart(f"{symbol} 3m — No data")

    fig = make_subplots(
        rows=2, cols=1,
        shared_xaxes=True,
        row_heights=[0.80, 0.20],
        vertical_spacing=0.02,
    )

    timestamps = [c.timestamp for c in candles]
    opens      = [c.open      for c in candles]
    highs      = [c.high      for c in candles]
    lows       = [c.low       for c in candles]
    closes     = [c.close     for c in candles]
    volumes    = [c.volume    for c in candles]
    vwaps      = [c.vwap      for c in candles if c.vwap > 0]
    vwap_ts    = [c.timestamp for c in candles if c.vwap > 0]

    y_min = min(lows)  * 0.9985
    y_max = max(highs) * 1.0015
    t0, t1 = timestamps[0], timestamps[-1]

    # --- Candlesticks ---
    fig.add_trace(go.Candlestick(
        x=timestamps, open=opens, high=highs, low=lows, close=closes,
        name=f"{symbol} 3m",
        increasing_line_color=GREEN,   decreasing_line_color=RED,
        increasing_fillcolor=GREEN,    decreasing_fillcolor=RED,
        line=dict(width=1),
        showlegend=False,
    ), row=1, col=1)

    # --- VWAP ---
    if vwaps:
        fig.add_trace(go.Scatter(
            x=vwap_ts, y=vwaps,
            name="VWAP", mode="lines",
            line=dict(color=BLUE, width=1.2, dash="dot"),
        ), row=1, col=1)

    # --- Volume ---
    vol_colors = [GREEN if c.close >= c.open else RED for c in candles]
    fig.add_trace(go.Bar(
        x=timestamps, y=volumes,
        name="Vol", marker_color=vol_colors, opacity=0.55,
        showlegend=False,
    ), row=2, col=1)

    # --- Structure levels ---
    if structure:
        oi_types = {"Call Wall", "Put Wall"}
        drawn_labels = set()   # avoid stacking annotations at identical prices

        for lv in structure.levels:
            if lv.is_broken:
                continue
            label_text = lv.level_type.value   # e.g. "PDH", "OR High"
            color, dash = _LEVEL_COLORS.get(
                label_text, (TEXT_COLOR, "dot")
            )
            # OI levels get 50% opacity to visually demote them
            opacity = 0.5 if label_text in oi_types else 1.0
            line_width = 1 if label_text in oi_types else 1.5

            fig.add_shape(
                type="line",
                x0=t0, x1=t1,
                y0=lv.price, y1=lv.price,
                line=dict(color=color, width=line_width, dash=dash),
                opacity=opacity,
                row=1, col=1,
            )
            # Deduplicate annotation positions (levels within 5 pts of each other)
            annot_key = round(lv.price / 5) * 5
            if annot_key not in drawn_labels:
                drawn_labels.add(annot_key)
                fig.add_annotation(
                    x=t1, y=lv.price,
                    text=f" {label_text} {lv.price:.0f}",
                    showarrow=False,
                    xanchor="left",
                    font=dict(color=color, size=9),
                    opacity=opacity,
                    row=1, col=1,
                )

        # --- Chop zone shading ---
        if structure.chop_high and structure.chop_low:
            fig.add_shape(
                type="rect",
                x0=t0, x1=t1,
                y0=structure.chop_low, y1=structure.chop_high,
                fillcolor=PURPLE,
                opacity=0.08,
                line=dict(width=0),
                row=1, col=1,
            )
            # Chop duration label
            fig.add_annotation(
                x=t0,
                y=(structure.chop_high + structure.chop_low) / 2,
                text=f"Chop {structure.chop_candle_count}c",
                showarrow=False,
                xanchor="left",
                font=dict(color=PURPLE, size=9),
                opacity=0.9,
                row=1, col=1,
            )

    # --- Buyer signal markers ---
    if signals:
        for sig in signals:
            if sig.timestamp < t0:
                continue   # outside chart window
            marker_sym, marker_color = _SIGNAL_MARKER.get(
                sig.signal_type.value,
                ("circle", TEXT_COLOR),
            )
            is_bull = "Bull" in sig.signal_type.value
            # Place marker just below low (bull) or above high (bear) of trigger candle
            trigger_candle = next(
                (c for c in candles if c.timestamp == sig.timestamp), None
            )
            y_pos = (
                (trigger_candle.low  * 0.9993 if trigger_candle else sig.triggered_price * 0.9993)
                if is_bull else
                (trigger_candle.high * 1.0007 if trigger_candle else sig.triggered_price * 1.0007)
            )
            hover = (
                f"<b>{sig.signal_type.value}</b><br>"
                f"Price: {sig.triggered_price:.0f}<br>"
                f"Level: {sig.trigger_level.label}<br>"
                f"Conf: {sig.final_confidence:.0%} ({sig.confidence_label})<br>"
                f"Phase: {sig.phase.value}<br>"
                f"MTF: {'✓' if sig.mtf_aligned else '✗'}<br>"
                f"{sig.notes}"
            )
            fig.add_trace(go.Scatter(
                x=[sig.timestamp],
                y=[y_pos],
                mode="markers",
                name=sig.signal_type.value,
                marker=dict(
                    symbol=marker_sym,
                    size=14,
                    color=marker_color,
                    line=dict(color="white", width=1),
                ),
                hovertemplate=hover + "<extra></extra>",
                showlegend=False,
            ), row=1, col=1)

    fig.update_layout(
        **_LAYOUT_BASE,
        title=f"{symbol} — Structure Levels & Buyer Signals (3m)",
        height=520,
        xaxis_rangeslider_visible=False,
        showlegend=True,
        legend=dict(
            bgcolor="rgba(0,0,0,0)",
            font=dict(size=9),
            x=0, y=1.02,
            orientation="h",
        ),
        yaxis=dict(
            gridcolor=GRID_COLOR,
            range=[y_min, y_max],
        ),
    )
    fig.update_yaxes(gridcolor=GRID_COLOR)
    return fig
