"""
dashboard/app.py

Main Dash application.

Layout:
  ┌─────────────────────────────────────────────────────────┐
  │  Header: Symbol selector | Live price | Session phase   │
  ├───────────┬─────────────────────────────────────────────┤
  │  Metrics  │  Tabs: Chart | OI | GEX | IV | Pain         │
  │  Panel    │                                             │
  │  (left)   │                                             │
  │           │                                             │
  ├───────────┴─────────────────────────────────────────────┤
  │  Unpin Alerts                                           │
  └─────────────────────────────────────────────────────────┘

Metrics panel shows live:
  - Max pain strike + distance + strength
  - Call wall / Put wall
  - PCR + PCR signal
  - Pin distance + stretch level
  - IV rank + seller conviction
  - Opening range + price vs OR
  - GEX flip point + regime
  - Skew ratio + signal

All panels refresh every 3 seconds via dcc.Interval.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any, List, Optional

import dash
from dash import dcc, html, Input, Output, callback
import dash_bootstrap_components as dbc

from dashboard.cache import cache
from dashboard.components.charts import (
    build_buyer_view_chart,
    build_candle_chart,
    build_gex_chart,
    build_iv_surface,
    build_oi_change_chart,
    build_oi_chart,
    build_pain_chart,
    _empty_chart,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Colour constants — match charts.py
# ---------------------------------------------------------------------------
DARK_BG   = "#131722"
PANEL_BG  = "#1e222d"
BORDER    = "#2a2e39"
TEXT      = "#d1d4dc"
GREEN     = "#26a69a"
RED       = "#ef5350"
YELLOW    = "#ffeb3b"
ORANGE    = "#ff9800"
PURPLE    = "#ab47bc"
BLUE      = "#2962ff"

_CARD_STYLE = {
    "backgroundColor": PANEL_BG,
    "border": f"1px solid {BORDER}",
    "borderRadius": "6px",
    "padding": "10px 14px",
    "marginBottom": "8px",
}

_LABEL_STYLE = {
    "color": "#7b8097",
    "fontSize": "10px",
    "textTransform": "uppercase",
    "letterSpacing": "0.5px",
    "marginBottom": "2px",
}

_VALUE_STYLE = {
    "color": TEXT,
    "fontSize": "15px",
    "fontWeight": "600",
    "fontFamily": "monospace",
}

_SUB_STYLE = {
    "color": "#7b8097",
    "fontSize": "11px",
    "marginTop": "2px",
}

DEFAULT_SYMBOLS = ["NIFTY", "BANKNIFTY"]
DEFAULT_TF      = 5    # 5-minute default


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

def create_app(symbols: Optional[List[str]] = None) -> dash.Dash:
    """
    Create and configure the Dash app.
    Call once from main.py after the platform starts.
    """
    _symbols = symbols or DEFAULT_SYMBOLS

    app = dash.Dash(
        __name__,
        external_stylesheets=[dbc.themes.CYBORG],
        title="Trading Platform",
        suppress_callback_exceptions=True,
    )

    app.layout = _build_layout(_symbols)
    _register_callbacks(app, _symbols)

    return app


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------

def _build_layout(symbols: List[str]) -> html.Div:
    return html.Div(
        style={"backgroundColor": DARK_BG, "minHeight": "100vh", "padding": "0"},
        children=[
            # Refresh interval — 3 seconds
            dcc.Interval(id="interval", interval=3000, n_intervals=0),

            # Header
            _build_header(symbols),

            # Main body
            html.Div(
                style={"display": "flex", "gap": "12px", "padding": "12px"},
                children=[
                    # Left: metrics panel
                    html.Div(
                        id="metrics-panel",
                        style={
                            "width": "260px",
                            "flexShrink": "0",
                            "overflowY": "auto",
                            "maxHeight": "calc(100vh - 120px)",
                        },
                    ),
                    # Right: chart tabs
                    html.Div(
                        style={"flex": "1", "minWidth": "0"},
                        children=[
                            _build_chart_tabs(),
                            _build_alerts_panel(),
                        ],
                    ),
                ],
            ),
        ],
    )


def _build_header(symbols: List[str]) -> html.Div:
    return html.Div(
        style={
            "backgroundColor": PANEL_BG,
            "borderBottom": f"1px solid {BORDER}",
            "padding": "10px 16px",
            "display": "flex",
            "alignItems": "center",
            "gap": "20px",
        },
        children=[
            html.Span(
                "Trading Platform",
                style={"color": TEXT, "fontWeight": "700",
                       "fontSize": "16px", "letterSpacing": "1px"},
            ),
            dcc.Dropdown(
                id="symbol-select",
                options=[{"label": s, "value": s} for s in symbols],
                value=symbols[0],
                clearable=False,
                style={
                    "width": "160px",
                    "backgroundColor": DARK_BG,
                    "color": TEXT,
                    "border": f"1px solid {BORDER}",
                },
            ),
            dcc.Dropdown(
                id="tf-select",
                options=[
                    {"label": "1m",  "value": 1},
                    {"label": "3m",  "value": 3},
                    {"label": "5m",  "value": 5},
                    {"label": "15m", "value": 15},
                ],
                value=DEFAULT_TF,
                clearable=False,
                style={"width": "80px", "backgroundColor": DARK_BG,
                       "color": TEXT, "border": f"1px solid {BORDER}"},
            ),
            html.Div(id="header-price",
                     style={"color": TEXT, "fontFamily": "monospace",
                            "fontSize": "20px", "fontWeight": "700"}),
            html.Div(id="header-phase",
                     style={"color": "#7b8097", "fontSize": "12px"}),
            html.Div(
                id="header-updated",
                style={"color": "#7b8097", "fontSize": "11px", "marginLeft": "auto"},
            ),
        ],
    )


def _build_chart_tabs() -> dcc.Tabs:
    tab_style = {
        "backgroundColor": PANEL_BG,
        "color": "#7b8097",
        "border": f"1px solid {BORDER}",
        "padding": "6px 14px",
        "fontSize": "12px",
    }
    selected_tab_style = {**tab_style, "color": TEXT,
                          "borderBottom": f"2px solid {BLUE}"}

    return dcc.Tabs(
        id="chart-tabs",
        value="tab-chart",
        style={"marginBottom": "8px"},
        children=[
            dcc.Tab(
                label="Chart",
                value="tab-chart",
                style=tab_style,
                selected_style=selected_tab_style,
                children=[
                    dcc.Graph(id="chart-candle",
                              config={"displayModeBar": False}),
                ],
            ),
            dcc.Tab(
                label="OI",
                value="tab-oi",
                style=tab_style,
                selected_style=selected_tab_style,
                children=[
                    dcc.Graph(id="chart-oi",
                              config={"displayModeBar": False}),
                    dcc.Graph(id="chart-oi-change",
                              config={"displayModeBar": False}),
                ],
            ),
            dcc.Tab(
                label="GEX",
                value="tab-gex",
                style=tab_style,
                selected_style=selected_tab_style,
                children=[
                    dcc.Graph(id="chart-gex",
                              config={"displayModeBar": False}),
                ],
            ),
            dcc.Tab(
                label="IV Skew",
                value="tab-iv",
                style=tab_style,
                selected_style=selected_tab_style,
                children=[
                    dcc.Graph(id="chart-iv-surface",
                              config={"displayModeBar": False}),
                ],
            ),
            dcc.Tab(
                label="Pain",
                value="tab-pain",
                style=tab_style,
                selected_style=selected_tab_style,
                children=[
                    dcc.Graph(id="chart-pain",
                              config={"displayModeBar": False}),
                ],
            ),
            dcc.Tab(
                label="⚡ Buyer",
                value="tab-buyer",
                style={**tab_style, "color": GREEN},
                selected_style={**selected_tab_style, "color": GREEN,
                                "borderBottom": f"2px solid {GREEN}"},
                children=[
                    # Session phase + multiplier badge row
                    html.Div(id="buyer-phase-bar", style={
                        "display": "flex", "gap": "10px", "alignItems": "center",
                        "padding": "6px 10px",
                        "backgroundColor": PANEL_BG,
                        "borderBottom": f"1px solid {BORDER}",
                        "fontSize": "11px",
                    }),
                    # 3m candle chart with all structure levels
                    dcc.Graph(id="chart-buyer",
                              config={"displayModeBar": False}),
                    # Rolling signal log
                    html.Div(id="buyer-signal-log", style={
                        "backgroundColor": PANEL_BG,
                        "border": f"1px solid {BORDER}",
                        "borderRadius": "6px",
                        "margin": "8px 0 0 0",
                        "maxHeight": "220px",
                        "overflowY": "auto",
                    }),
                ],
            ),
            dcc.Tab(
                label="⚙ Settings",
                value="tab-settings",
                style={**tab_style, "color": PURPLE},
                selected_style={**selected_tab_style, "color": PURPLE,
                                "borderBottom": f"2px solid {PURPLE}"},
                children=[_build_settings_tab()],
            ),
        ],
    )


def _build_settings_tab() -> html.Div:
    """
    Settings panel — renders input fields for all tunable parameters.
    Initial values are read from cache.settings_ref at layout-build time.
    Changes are applied live to the running analysis modules.
    """
    s = cache.settings_ref
    gt  = s.gamma_trap    if s else None
    cb  = s.chop_breakout if s else None
    se  = s.structure     if s else None
    sb  = s.session_bias  if s else None

    def _val(obj, attr, default):
        return getattr(obj, attr, default) if obj else default

    def _sec(title: str, color: str, children: list) -> html.Div:
        return html.Div(style={
            "backgroundColor": PANEL_BG,
            "border": f"1px solid {BORDER}",
            "borderTop": f"2px solid {color}",
            "borderRadius": "6px",
            "padding": "14px 16px",
            "marginBottom": "12px",
        }, children=[
            html.Div(title, style={
                "color": color, "fontSize": "11px", "fontWeight": "600",
                "textTransform": "uppercase", "letterSpacing": "0.6px",
                "marginBottom": "12px",
            }),
            *children,
        ])

    def _row(label: str, tooltip: str, input_id: str,
             val, step=0.0001, min_val=0, max_val=100,
             type_="number") -> html.Div:
        return html.Div(style={
            "display": "grid",
            "gridTemplateColumns": "1fr 130px",
            "alignItems": "center",
            "marginBottom": "8px",
            "gap": "8px",
        }, children=[
            html.Div([
                html.Span(label, style={
                    "color": TEXT, "fontSize": "12px",
                }),
                html.Span(f" — {tooltip}", style={
                    "color": "#7b8097", "fontSize": "11px",
                }),
            ]),
            dcc.Input(
                id=input_id,
                type=type_,
                value=val,
                step=step,
                min=min_val,
                max=max_val,
                debounce=True,
                style={
                    "backgroundColor": "#0e1117",
                    "color": TEXT,
                    "border": f"1px solid {BORDER}",
                    "borderRadius": "4px",
                    "padding": "4px 8px",
                    "fontSize": "12px",
                    "fontFamily": "monospace",
                    "width": "100%",
                    "textAlign": "right",
                },
            ),
        ])

    pm = sb.phase_multipliers if sb else {}

    return html.Div(style={"padding": "12px", "maxHeight": "calc(100vh - 180px)",
                            "overflowY": "auto"}, children=[
        # Status bar
        html.Div(id="set-status", style={
            "fontSize": "11px", "color": GREEN,
            "marginBottom": "12px", "minHeight": "16px",
        }),

        html.Div(style={"display": "grid",
                        "gridTemplateColumns": "1fr 1fr",
                        "gap": "12px"}, children=[
            # ---- Gamma Trap ----
            _sec("Gamma Trap", ORANGE, [
                _row("Breach margin %", "candle must close past level",
                     "set-gt-breach", _val(gt, "breach_margin_pct", 0.0015),
                     step=0.0001, min_val=0.0001, max_val=0.01),
                _row("Volume surge ×", "min vol vs recent avg",
                     "set-gt-vol-surge", _val(gt, "volume_surge_multiplier", 1.8),
                     step=0.1, min_val=1.0, max_val=5.0),
                _row("Volume lookback", "candles for vol baseline",
                     "set-gt-vol-lookback", _val(gt, "volume_lookback", 10),
                     step=1, min_val=3, max_val=30),
                _row("Cooldown candles", "suppress after signal (3m candles)",
                     "set-gt-cooldown", _val(gt, "cooldown_candles", 4),
                     step=1, min_val=1, max_val=20),
                _row("OI confidence cap", "max conf for OI wall signals",
                     "set-gt-oi-cap", _val(gt, "oi_confidence_cap", 0.60),
                     step=0.01, min_val=0.1, max_val=1.0),
                html.Div("Strength → confidence", style={
                    "color": "#7b8097", "fontSize": "11px",
                    "margin": "8px 0 4px",
                }),
                _row("Strength 1 conf", "3m swing (weakest)",
                     "set-gt-sc1",
                     _val(gt, "strength_confidence", {1: 0.55, 2: 0.72, 3: 0.88}).get(1, 0.55),
                     step=0.01, min_val=0.1, max_val=1.0),
                _row("Strength 2 conf", "OR / 15m swing / prev VAH/VAL/POC",
                     "set-gt-sc2",
                     _val(gt, "strength_confidence", {1: 0.55, 2: 0.72, 3: 0.88}).get(2, 0.72),
                     step=0.01, min_val=0.1, max_val=1.0),
                _row("Strength 3 conf", "PDH / PDL / PDC (strongest)",
                     "set-gt-sc3",
                     _val(gt, "strength_confidence", {1: 0.55, 2: 0.72, 3: 0.88}).get(3, 0.88),
                     step=0.01, min_val=0.1, max_val=1.0),
            ]),

            # ---- Chop Breakout ----
            _sec("Chop Breakout", BLUE, [
                _row("Body multiplier ×", "breakout body vs avg chop body",
                     "set-cb-body-mult", _val(cb, "breakout_body_multiplier", 2.0),
                     step=0.1, min_val=1.0, max_val=5.0),
                _row("Breach margin %", "must close outside chop zone",
                     "set-cb-breach", _val(cb, "breach_margin_pct", 0.0015),
                     step=0.0001, min_val=0.0001, max_val=0.01),
                _row("Cooldown candles", "suppress after signal (3m candles)",
                     "set-cb-cooldown", _val(cb, "cooldown_candles", 5),
                     step=1, min_val=1, max_val=20),
                _row("Base confidence", "raw conf before session bias",
                     "set-cb-base-conf", _val(cb, "base_confidence", 0.68),
                     step=0.01, min_val=0.1, max_val=1.0),
                _row("MTF penalty", "deducted when 15m disagrees",
                     "set-cb-mtf-pen", _val(cb, "mtf_penalty", 0.20),
                     step=0.01, min_val=0.0, max_val=0.5),
                _row("Min chop candles", "consecutive narrow candles",
                     "set-cb-min-chop", _val(cb, "min_chop_candles", 5),
                     step=1, min_val=3, max_val=20),
            ]),

            # ---- Structure Engine ----
            _sec("Structure Engine", GREEN, [
                _row("3m swing lookback", "candles each side to confirm pivot",
                     "set-se-sw3m", _val(se, "swing_lookback_3m", 5),
                     step=1, min_val=2, max_val=15),
                _row("15m swing lookback", "candles each side to confirm pivot",
                     "set-se-sw15m", _val(se, "swing_lookback_15m", 3),
                     step=1, min_val=1, max_val=8),
                _row("Chop min candles", "consecutive narrow candles for chop zone",
                     "set-se-chop-min", _val(se, "chop_min_candles", 5),
                     step=1, min_val=3, max_val=20),
                _row("Chop body ratio", "body/range < this = narrow candle",
                     "set-se-chop-ratio", _val(se, "chop_body_ratio", 0.35),
                     step=0.01, min_val=0.1, max_val=0.7),
                _row("Breach margin %", "clean break threshold",
                     "set-se-breach", _val(se, "breach_margin_pct", 0.0015),
                     step=0.0001, min_val=0.0001, max_val=0.01),
                _row("Max swing levels", "oldest dropped above this",
                     "set-se-max-swing", _val(se, "max_swing_levels", 6),
                     step=1, min_val=2, max_val=20),
            ]),

            # ---- Session Bias ----
            _sec("Session Bias", PURPLE, [
                _row("Opening mult", "9:15–9:45, false breaks common",
                     "set-sb-opening", pm.get("Opening", 0.7),
                     step=0.05, min_val=0.0, max_val=2.0),
                _row("Normal mult", "9:45–14:00 baseline",
                     "set-sb-normal", pm.get("Normal", 1.0),
                     step=0.05, min_val=0.0, max_val=2.0),
                _row("Late expansion mult", "14:00–15:00, peak seller gamma",
                     "set-sb-late", pm.get("LateExpansion", 1.4),
                     step=0.05, min_val=0.0, max_val=2.5),
                _row("Closing mult", "15:00–15:30, spreads widen",
                     "set-sb-closing", pm.get("Closing", 0.6),
                     step=0.05, min_val=0.0, max_val=2.0),
                _row("Min raw confidence", "signals below this are suppressed",
                     "set-sb-min-conf", _val(sb, "min_raw_confidence", 0.35),
                     step=0.01, min_val=0.1, max_val=0.9),
            ]),
        ]),
    ])


def _build_alerts_panel() -> html.Div:
    return html.Div(
        id="alerts-panel",
        style={
            **_CARD_STYLE,
            "marginTop": "8px",
            "maxHeight": "140px",
            "overflowY": "auto",
        },
    )


# ---------------------------------------------------------------------------
# Callbacks
# ---------------------------------------------------------------------------

def _register_callbacks(app: dash.Dash, symbols: List[str]) -> None:

    # ---- Header ----
    @app.callback(
        Output("header-price",   "children"),
        Output("header-phase",   "children"),
        Output("header-updated", "children"),
        Input("interval",       "n_intervals"),
        Input("symbol-select",  "value"),
    )
    def update_header(_, symbol):
        ltp   = cache.ltp.get(symbol, 0.0)
        phase = cache.session_phase
        ts    = cache.last_updated
        ts_str = ts.strftime("%H:%M:%S") if ts else "--:--:--"
        return (
            f"₹ {ltp:,.2f}" if ltp else "—",
            phase,
            f"Updated {ts_str}",
        )

    # ---- Metrics panel ----
    @app.callback(
        Output("metrics-panel", "children"),
        Input("interval",       "n_intervals"),
        Input("symbol-select",  "value"),
    )
    def update_metrics(_, symbol):
        data = cache.get_snapshot(symbol)
        return _build_metrics(data, symbol)

    # ---- Candle chart ----
    @app.callback(
        Output("chart-candle", "figure"),
        Input("interval",      "n_intervals"),
        Input("symbol-select", "value"),
        Input("tf-select",     "value"),
    )
    def update_candle(_, symbol, tf):
        data    = cache.get_snapshot(symbol)
        candles = data["candles"].get(tf, [])
        return build_candle_chart(
            candles=candles,
            oi_walls=data["oi_walls"],
            max_pain=data["max_pain"],
            opening_range_high=data["opening_range"].or_high if data["opening_range"] and data["opening_range"].is_set else 0.0,
            opening_range_low=data["opening_range"].or_low  if data["opening_range"] and data["opening_range"].is_set else 0.0,
            symbol=symbol,
            tf_minutes=tf,
        )

    # ---- OI charts ----
    @app.callback(
        Output("chart-oi",        "figure"),
        Output("chart-oi-change", "figure"),
        Input("interval",         "n_intervals"),
        Input("symbol-select",    "value"),
    )
    def update_oi(_, symbol):
        data  = cache.get_snapshot(symbol)
        walls = data["oi_walls"]
        ltp   = data["ltp"]
        return (
            build_oi_chart(walls, ltp)   if walls else _empty_chart("OI — No data"),
            build_oi_change_chart(walls, ltp) if walls else _empty_chart("OI Change — No data"),
        )

    # ---- GEX chart ----
    @app.callback(
        Output("chart-gex",    "figure"),
        Input("interval",      "n_intervals"),
        Input("symbol-select", "value"),
    )
    def update_gex(_, symbol):
        data  = cache.get_snapshot(symbol)
        walls = data["oi_walls"]
        ltp   = data["ltp"]
        return build_gex_chart(walls, ltp) if walls else _empty_chart("GEX — No data")

    # ---- IV Surface ----
    @app.callback(
        Output("chart-iv-surface", "figure"),
        Input("interval",          "n_intervals"),
        Input("symbol-select",     "value"),
    )
    def update_iv(_, symbol):
        data  = cache.get_snapshot(symbol)
        iv    = data["iv_skew"]
        ltp   = data["ltp"]
        return build_iv_surface(iv, ltp) if iv else _empty_chart("IV — No data")

    # ---- Pain chart ----
    @app.callback(
        Output("chart-pain",   "figure"),
        Input("interval",      "n_intervals"),
        Input("symbol-select", "value"),
    )
    def update_pain(_, symbol):
        data = cache.get_snapshot(symbol)
        mp   = data["max_pain"]
        ltp  = data["ltp"]
        return build_pain_chart(mp, ltp) if mp else _empty_chart("Pain — No data")

    # ---- Buyer View: phase bar ----
    @app.callback(
        Output("buyer-phase-bar", "children"),
        Input("interval",         "n_intervals"),
        Input("symbol-select",    "value"),
    )
    def update_buyer_phase(_, symbol):
        from analysis.session_bias_filter import SessionBiasFilter, _DEFAULT_MULTIPLIERS as _MULTIPLIERS
        from data.models import MarketPhase
        phase = SessionBiasFilter.current_phase()
        mult  = _MULTIPLIERS.get(phase, 1.0)
        phase_colors = {
            MarketPhase.PRE_OPEN:       ("#7b8097", "—"),
            MarketPhase.OPENING:        (ORANGE,    "De-weighted (false breakouts common)"),
            MarketPhase.NORMAL:         (TEXT,      "Standard edge"),
            MarketPhase.LATE_EXPANSION: (GREEN,     "Peak seller gamma risk — highest edge"),
            MarketPhase.CLOSING:        ("#7b8097", "Spreads widen — reduce size"),
        }
        color, note = phase_colors.get(phase, (TEXT, ""))
        mult_color = GREEN if mult >= 1.0 else ORANGE if mult >= 0.7 else "#7b8097"

        signals = cache.buyer_signals_snapshot
        today_count = len(signals)
        high_count  = sum(1 for s in signals if s.confidence_label == "HIGH")

        return [
            html.Span("SESSION PHASE", style={"color": "#7b8097", "letterSpacing": "0.5px"}),
            html.Span(phase.value.upper(), style={"color": color, "fontWeight": "700"}),
            html.Span("│", style={"color": BORDER}),
            html.Span("SIGNAL MULT", style={"color": "#7b8097", "letterSpacing": "0.5px"}),
            html.Span(f"{mult:.1f}×", style={"color": mult_color, "fontWeight": "700",
                                              "fontFamily": "monospace"}),
            html.Span("│", style={"color": BORDER}),
            html.Span(note, style={"color": color, "fontStyle": "italic"}),
            html.Span("│", style={"color": BORDER, "marginLeft": "auto"}),
            html.Span(f"Signals today: {today_count}",
                      style={"color": TEXT}),
            html.Span(f"HIGH conf: {high_count}",
                      style={"color": GREEN if high_count > 0 else "#7b8097",
                             "fontWeight": "700" if high_count > 0 else "400"}),
        ]

    # ---- Buyer View: structure chart ----
    @app.callback(
        Output("chart-buyer",  "figure"),
        Input("interval",      "n_intervals"),
        Input("symbol-select", "value"),
    )
    def update_buyer_chart(_, symbol):
        data      = cache.get_snapshot(symbol)
        candles   = data["candles"].get(3, [])
        structure = cache.get_structure(symbol)
        signals   = cache.buyer_signals_snapshot
        # Filter signals to current session candle window
        if candles and signals:
            t0 = candles[0].timestamp
            signals = [s for s in signals if s.timestamp >= t0]
        return build_buyer_view_chart(
            candles=candles,
            structure=structure,
            signals=signals,
            symbol=symbol,
        )

    # ---- Buyer View: signal log ----
    @app.callback(
        Output("buyer-signal-log", "children"),
        Input("interval",          "n_intervals"),
        Input("symbol-select",     "value"),
    )
    def update_buyer_signal_log(_, symbol):
        signals = [
            s for s in cache.buyer_signals_snapshot
            if s.symbol == symbol
        ]

        # Header row
        _col = lambda txt, w, color="#7b8097": html.Span(
            txt, style={"width": w, "color": color,
                        "fontSize": "10px", "textTransform": "uppercase",
                        "letterSpacing": "0.4px", "flexShrink": "0"}
        )
        header = html.Div(
            style={
                "display": "flex", "gap": "8px", "padding": "5px 10px",
                "borderBottom": f"1px solid {BORDER}",
                "position": "sticky", "top": "0",
                "backgroundColor": PANEL_BG, "zIndex": "1",
            },
            children=[
                _col("Time",    "52px"),
                _col("Type",    "170px"),
                _col("Dir",     "36px"),
                _col("Price",   "64px"),
                _col("Level",   "130px"),
                _col("Conf",    "60px"),
                _col("Phase",   "110px"),
                _col("MTF",     "30px"),
            ],
        )

        if not signals:
            return [
                header,
                html.Div(
                    "No buyer signals yet — waiting for structure breach...",
                    style={"color": "#7b8097", "fontSize": "12px",
                           "padding": "14px 10px", "fontStyle": "italic"},
                ),
            ]

        _CONF_COLORS = {"HIGH": GREEN, "MEDIUM": ORANGE, "LOW": RED}
        _TYPE_COLORS = {
            "Gamma Trap — Bullish":    GREEN,
            "Gamma Trap — Bearish":    RED,
            "Chop Breakout — Bullish": BLUE,
            "Chop Breakout — Bearish": ORANGE,
        }
        _PHASE_COLORS = {
            "LateExpansion": GREEN,
            "Normal":        TEXT,
            "Opening":       ORANGE,
            "Closing":       "#7b8097",
            "PreOpen":       "#7b8097",
        }

        rows = [header]
        for sig in signals[:25]:   # show max 25 rows
            type_color  = _TYPE_COLORS.get(sig.signal_type.value, TEXT)
            conf_color  = _CONF_COLORS.get(sig.confidence_label, TEXT)
            dir_color   = GREEN if sig.direction == "CE" else RED
            phase_color = _PHASE_COLORS.get(sig.phase.value, TEXT)

            # Chop breakout extra: show chop duration and range
            extra_note = ""
            if "Chop" in sig.signal_type.value and sig.chop_duration_candles:
                extra_note = f"  {sig.chop_duration_candles}c/{sig.chop_range_pts:.0f}pt"

            rows.append(html.Div(
                style={
                    "display": "flex", "gap": "8px",
                    "padding": "4px 10px",
                    "borderBottom": f"1px solid {BORDER}",
                    "alignItems": "center",
                },
                children=[
                    # Time
                    html.Span(
                        sig.timestamp.strftime("%H:%M"),
                        style={"width": "52px", "color": "#7b8097",
                               "fontSize": "11px", "fontFamily": "monospace",
                               "flexShrink": "0"},
                    ),
                    # Signal type
                    html.Span(
                        sig.signal_type.value + extra_note,
                        style={"width": "170px", "color": type_color,
                               "fontWeight": "600", "fontSize": "11px",
                               "flexShrink": "0"},
                    ),
                    # Direction badge
                    html.Span(
                        sig.direction,
                        style={
                            "width": "36px",
                            "backgroundColor": f"{dir_color}22",
                            "color": dir_color,
                            "fontWeight": "700", "fontSize": "10px",
                            "textAlign": "center",
                            "borderRadius": "3px", "padding": "1px 4px",
                            "flexShrink": "0",
                        },
                    ),
                    # Price
                    html.Span(
                        f"{sig.triggered_price:.0f}",
                        style={"width": "64px", "color": TEXT,
                               "fontFamily": "monospace", "fontSize": "11px",
                               "flexShrink": "0"},
                    ),
                    # Trigger level
                    html.Span(
                        sig.trigger_level.label,
                        style={"width": "130px", "color": "#9b9faf",
                               "fontSize": "10px", "flexShrink": "0",
                               "overflow": "hidden", "textOverflow": "ellipsis",
                               "whiteSpace": "nowrap"},
                    ),
                    # Confidence badge
                    html.Span(
                        f"{sig.final_confidence:.0%} {sig.confidence_label}",
                        style={
                            "width": "60px",
                            "color": conf_color, "fontWeight": "700",
                            "fontSize": "10px", "flexShrink": "0",
                        },
                    ),
                    # Phase
                    html.Span(
                        f"{sig.phase.value} {sig.session_multiplier:.1f}×",
                        style={"width": "110px", "color": phase_color,
                               "fontSize": "10px", "flexShrink": "0"},
                    ),
                    # MTF aligned
                    html.Span(
                        "✓" if sig.mtf_aligned else "✗",
                        style={"width": "30px",
                               "color": GREEN if sig.mtf_aligned else RED,
                               "fontSize": "12px", "textAlign": "center",
                               "flexShrink": "0"},
                    ),
                ],
            ))

        return rows

    # ---- Alerts panel ----
    @app.callback(
        Output("alerts-panel", "children"),
        Input("interval",      "n_intervals"),
    )
    def update_alerts(_):
        alerts = cache.unpin_alerts_snapshot
        if not alerts:
            return html.Span("No unpin alerts",
                             style={"color": "#7b8097", "fontSize": "12px"})
        items = []
        for sig in alerts[:5]:
            color = GREEN if "BULLISH" in sig.direction else RED
            items.append(html.Div(
                style={
                    "display": "flex", "gap": "10px",
                    "alignItems": "center", "marginBottom": "4px",
                },
                children=[
                    html.Span("⚡", style={"color": YELLOW, "fontSize": "14px"}),
                    html.Span(
                        f"{sig.direction}",
                        style={"color": color, "fontWeight": "700",
                               "fontSize": "12px", "minWidth": "160px"},
                    ),
                    html.Span(
                        f"{sig.underlying_symbol} Spot={sig.spot:.0f} "
                        f"Wall={sig.pin_level:.0f} "
                        f"Strength={sig.strength} ({sig.confluence_score}/5)",
                        style={"color": TEXT, "fontSize": "11px"},
                    ),
                    html.Span(
                        sig.timestamp.strftime("%H:%M:%S"),
                        style={"color": "#7b8097", "fontSize": "10px",
                               "marginLeft": "auto"},
                    ),
                ],
            ))
        return items

    # ---- Settings ----
    @app.callback(
        Output("set-status", "children"),
        Input("set-gt-breach",       "value"),
        Input("set-gt-vol-surge",    "value"),
        Input("set-gt-vol-lookback", "value"),
        Input("set-gt-cooldown",     "value"),
        Input("set-gt-oi-cap",       "value"),
        Input("set-gt-sc1",          "value"),
        Input("set-gt-sc2",          "value"),
        Input("set-gt-sc3",          "value"),
        Input("set-cb-body-mult",    "value"),
        Input("set-cb-breach",       "value"),
        Input("set-cb-cooldown",     "value"),
        Input("set-cb-base-conf",    "value"),
        Input("set-cb-mtf-pen",      "value"),
        Input("set-cb-min-chop",     "value"),
        Input("set-se-sw3m",         "value"),
        Input("set-se-sw15m",        "value"),
        Input("set-se-chop-min",     "value"),
        Input("set-se-chop-ratio",   "value"),
        Input("set-se-breach",       "value"),
        Input("set-se-max-swing",    "value"),
        Input("set-sb-opening",      "value"),
        Input("set-sb-normal",       "value"),
        Input("set-sb-late",         "value"),
        Input("set-sb-closing",      "value"),
        Input("set-sb-min-conf",     "value"),
        prevent_initial_call=True,
    )
    def update_settings(
        gt_breach, gt_vol_surge, gt_vol_lookback, gt_cooldown, gt_oi_cap,
        gt_sc1, gt_sc2, gt_sc3,
        cb_body_mult, cb_breach, cb_cooldown, cb_base_conf, cb_mtf_pen, cb_min_chop,
        se_sw3m, se_sw15m, se_chop_min, se_chop_ratio, se_breach, se_max_swing,
        sb_opening, sb_normal, sb_late, sb_closing, sb_min_conf,
    ):
        s = cache.settings_ref
        if not s:
            return "⚠ Settings not available"

        try:
            # Gamma Trap
            if gt_breach       is not None: s.gamma_trap.breach_margin_pct       = float(gt_breach)
            if gt_vol_surge    is not None: s.gamma_trap.volume_surge_multiplier  = float(gt_vol_surge)
            if gt_vol_lookback is not None: s.gamma_trap.volume_lookback           = int(gt_vol_lookback)
            if gt_cooldown     is not None: s.gamma_trap.cooldown_candles          = int(gt_cooldown)
            if gt_oi_cap       is not None: s.gamma_trap.oi_confidence_cap         = float(gt_oi_cap)
            if all(v is not None for v in [gt_sc1, gt_sc2, gt_sc3]):
                s.gamma_trap.strength_confidence = {
                    1: float(gt_sc1), 2: float(gt_sc2), 3: float(gt_sc3),
                }

            # Chop Breakout
            if cb_body_mult is not None: s.chop_breakout.breakout_body_multiplier = float(cb_body_mult)
            if cb_breach    is not None: s.chop_breakout.breach_margin_pct         = float(cb_breach)
            if cb_cooldown  is not None: s.chop_breakout.cooldown_candles           = int(cb_cooldown)
            if cb_base_conf is not None: s.chop_breakout.base_confidence            = float(cb_base_conf)
            if cb_mtf_pen   is not None: s.chop_breakout.mtf_penalty                = float(cb_mtf_pen)
            if cb_min_chop  is not None:
                v = int(cb_min_chop)
                s.chop_breakout.min_chop_candles = v
                # Keep StructureSettings in sync (should normally be equal)
                s.structure.chop_min_candles = v

            # Structure Engine
            if se_sw3m       is not None: s.structure.swing_lookback_3m  = int(se_sw3m)
            if se_sw15m      is not None: s.structure.swing_lookback_15m = int(se_sw15m)
            if se_chop_min   is not None:
                v = int(se_chop_min)
                s.structure.chop_min_candles     = v
                s.chop_breakout.min_chop_candles = v   # keep in sync
            if se_chop_ratio is not None: s.structure.chop_body_ratio    = float(se_chop_ratio)
            if se_breach     is not None: s.structure.breach_margin_pct  = float(se_breach)
            if se_max_swing  is not None: s.structure.max_swing_levels   = int(se_max_swing)

            # Session Bias
            if sb_opening  is not None: s.session_bias.phase_multipliers["Opening"]       = float(sb_opening)
            if sb_normal   is not None: s.session_bias.phase_multipliers["Normal"]        = float(sb_normal)
            if sb_late     is not None: s.session_bias.phase_multipliers["LateExpansion"] = float(sb_late)
            if sb_closing  is not None: s.session_bias.phase_multipliers["Closing"]       = float(sb_closing)
            if sb_min_conf is not None: s.session_bias.min_raw_confidence                 = float(sb_min_conf)

            from datetime import datetime as _dt
            return f"✓ Applied at {_dt.now().strftime('%H:%M:%S')}"

        except Exception as e:
            logger.error(f"[Settings] Failed to apply: {e}")
            return f"⚠ Error: {e}"

def _build_metrics(data: dict, symbol: str) -> List[Any]:
    mp    = data.get("max_pain")
    walls = data.get("oi_walls")
    pin   = data.get("pin_distance")
    iv    = data.get("iv_skew")
    orng  = data.get("opening_range")

    def _card(label: str, value: str, sub: str = "",
              value_color: str = TEXT) -> html.Div:
        return html.Div(
            style=_CARD_STYLE,
            children=[
                html.Div(label, style=_LABEL_STYLE),
                html.Div(value, style={**_VALUE_STYLE, "color": value_color}),
                html.Div(sub,   style=_SUB_STYLE) if sub else None,
            ],
        )

    cards = []

    # Max pain
    if mp:
        dist_color = GREEN if mp.direction == "BELOW" else (
            RED if mp.direction == "ABOVE" else YELLOW
        )
        cards.append(_card(
            "Max Pain",
            f"{mp.max_pain_strike:.0f}",
            sub=f"{mp.distance_to_pin:+.0f} pts {mp.direction} | {mp.pin_strength}",
            value_color=YELLOW,
        ))

    # Pin distance
    if pin:
        stretch_colors = {
            "NONE": GREEN, "MILD": TEXT,
            "MODERATE": ORANGE, "HIGH": RED, "EXTREME": PURPLE,
        }
        cards.append(_card(
            "Pin Distance",
            f"{pin.distance_pts:+.0f} pts ({pin.distance_pct:.2f}%)",
            sub=pin.pin_signal,
            value_color=stretch_colors.get(pin.stretch_level, TEXT),
        ))

    # OI walls
    if walls:
        cards.append(_card(
            "Call Wall",
            f"{walls.call_wall.strike:.0f}" if walls.call_wall else "—",
            sub=f"OI {walls.call_wall.call_oi/1000:.0f}k" if walls.call_wall else "",
            value_color=GREEN,
        ))
        cards.append(_card(
            "Put Wall",
            f"{walls.put_wall.strike:.0f}" if walls.put_wall else "—",
            sub=f"OI {walls.put_wall.put_oi/1000:.0f}k" if walls.put_wall else "",
            value_color=RED,
        ))
        pcr_color = GREEN if "Bullish" in walls.pcr_signal else (
            RED if "Bearish" in walls.pcr_signal else TEXT
        )
        cards.append(_card(
            "PCR",
            f"{walls.pcr_overall:.2f} / ATM {walls.pcr_atm:.2f}",
            sub=walls.pcr_signal,
            value_color=pcr_color,
        ))
        # GEX summary
        gex_color = RED if walls.gex.is_negative_gex else BLUE
        cards.append(_card(
            "Net GEX",
            f"{walls.gex.total_net_gex:.0f}",
            sub=(
                f"Flip: {walls.gex.gex_flip_point:.0f}  |  "
                f"{'Negative' if walls.gex.is_negative_gex else 'Positive'} GEX"
            ),
            value_color=gex_color,
        ))

    # IV
    if iv:
        ivr_color = (
            RED    if iv.iv_rank >= 70 else
            ORANGE if iv.iv_rank >= 40 else
            GREEN
        )
        cards.append(_card(
            "IV Rank / ATM IV",
            f"IVR {iv.iv_rank:.0f}  |  {iv.atm_iv_avg*100:.1f}%",
            sub=iv.iv_rank_signal,
            value_color=ivr_color,
        ))
        cards.append(_card(
            "IV Skew",
            f"Ratio {iv.skew_ratio:.3f}",
            sub=iv.skew_signal,
            value_color=PURPLE,
        ))
        cards.append(_card(
            "Seller Conviction",
            iv.seller_conviction.split("—")[0].strip() if iv.seller_conviction else "N/A",
            sub=iv.seller_conviction,
            value_color=TEXT,
        ))

    # Opening range
    if orng and orng.is_set:
        cards.append(_card(
            "Opening Range",
            f"{orng.or_low:.0f} — {orng.or_high:.0f}",
            sub=f"{orng.open_type}  |  {orng.price_vs_or}",
            value_color=TEXT,
        ))

    return cards if cards else [
        html.Div(
            "Waiting for data...",
            style={"color": "#7b8097", "fontSize": "12px",
                   "padding": "20px", "textAlign": "center"},
        )
    ]
