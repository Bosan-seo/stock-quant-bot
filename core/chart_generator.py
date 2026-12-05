"""
In-Memory Dark-Theme Chart Card Generator (v2.0).
Optimized for GCP e2-micro (1GB RAM):
  - Forces headless `Agg` backend before importing pyplot
  - Renders last 60 trading days (Candlesticks, SMA20, SMA60, Bollinger Bands, Volume)
  - Overlays QuantMetrics price guides: Support (green), Target/Resistance (blue), Stop-Loss (red)
  - Writes PNG to io.BytesIO and strictly calls plt.close(fig) + gc.collect() to prevent leaks.
"""
import gc
import io
import logging
from typing import Optional
import numpy as np
import pandas as pd

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

from core.quant_engine import QuantMetrics

logger = logging.getLogger(__name__)


def generate_stock_chart_card(df: pd.DataFrame, metrics: QuantMetrics) -> Optional[io.BytesIO]:
    """
    Generate a compact dark-theme technical chart card as an in-memory PNG BytesIO buffer.
    Returns None if insufficient data.
    """
    if df is None or df.empty or len(df) < 10:
        return None

    fig = None
    try:
        col_map = {str(c).lower(): c for c in df.columns}
        close_col = col_map.get("close", "Close")
        open_col = col_map.get("open", "Open")
        high_col = col_map.get("high", "High")
        low_col = col_map.get("low", "Low")
        vol_col = col_map.get("volume", "Volume")

        work = df.copy()
        work["SMA20"] = work[close_col].astype(float).rolling(20, min_periods=5).mean()
        work["SMA60"] = work[close_col].astype(float).rolling(60, min_periods=10).mean()
        std20 = work[close_col].astype(float).rolling(20, min_periods=5).std().fillna(0)
        work["BB_UP"] = work["SMA20"] + 2 * std20
        work["BB_LOW"] = work["SMA20"] - 2 * std20

        plot_df = work.tail(60).reset_index()
        x = np.arange(len(plot_df))

        opens = plot_df[open_col].astype(float).values if open_col in plot_df.columns else plot_df[close_col].astype(float).values
        highs = plot_df[high_col].astype(float).values if high_col in plot_df.columns else plot_df[close_col].astype(float).values
        lows = plot_df[low_col].astype(float).values if low_col in plot_df.columns else plot_df[close_col].astype(float).values
        closes = plot_df[close_col].astype(float).values
        vols = plot_df[vol_col].astype(float).values if vol_col in plot_df.columns else np.zeros(len(plot_df))

        # Dark theme figure (2 subplots: Price 75% + Volume 25%)
        bg_color = "#0f172a"
        panel_color = "#1e293b"
        grid_color = "#334155"
        text_color = "#e2e8f0"

        fig, (ax_price, ax_vol) = plt.subplots(
            2, 1, figsize=(9.0, 5.4), dpi=110,
            gridspec_kw={"height_ratios": [3.2, 1.0], "hspace": 0.12},
            sharex=True
        )
        fig.patch.set_facecolor(bg_color)
        for ax in (ax_price, ax_vol):
            ax.set_facecolor(panel_color)
            ax.tick_params(colors=text_color, labelsize=8)
            ax.grid(True, color=grid_color, linestyle=":", linewidth=0.6, alpha=0.6)
            for spine in ax.spines.values():
                spine.set_color(grid_color)

        # Bollinger Band shaded area
        ax_price.fill_between(
            x, plot_df["BB_LOW"].values, plot_df["BB_UP"].values,
            color="#64748b", alpha=0.14, label="BB(20,2)"
        )

        # Candlesticks (Green up, Red down)
        for i in range(len(x)):
            o, h, l, c = opens[i], highs[i], lows[i], closes[i]
            is_up = c >= o
            candle_color = "#22c55e" if is_up else "#ef4444"
            ax_price.vlines(x[i], l, h, color=candle_color, linewidth=1.0, zorder=2)
            body_bottom = min(o, c)
            body_height = max(abs(c - o), (np.max(highs) - np.min(lows)) * 0.004)
            rect = Rectangle(
                (x[i] - 0.32, body_bottom), 0.64, body_height,
                facecolor=candle_color, edgecolor=candle_color, linewidth=0.5, zorder=3
            )
            ax_price.add_patch(rect)

            # Volume bar
            ax_vol.bar(x[i], vols[i], width=0.64, color=candle_color, alpha=0.65)

        # Moving Averages
        ax_price.plot(x, plot_df["SMA20"].values, color="#facc15", linewidth=1.4, label="SMA20", zorder=4)
        ax_price.plot(x, plot_df["SMA60"].values, color="#e879f9", linewidth=1.3, label="SMA60", zorder=4)

        # Price Guide Horizontal Lines (from QuantMetrics - Zero-Calculation Rule)
        curr = metrics.currency
        sup_lbl = f"Support 1 ({metrics.support_1:,.0f})" if curr == "원" else f"Support 1 (${metrics.support_1:,.2f})"
        res_lbl = f"Target 1 ({metrics.resistance_1:,.0f})" if curr == "원" else f"Target 1 (${metrics.resistance_1:,.2f})"
        sl_lbl = f"Stop-Loss ({metrics.stop_loss:,.0f})" if curr == "원" else f"Stop-Loss (${metrics.stop_loss:,.2f})"

        ax_price.axhline(metrics.support_1, color="#22c55e", linestyle="--", linewidth=1.2, label=sup_lbl, zorder=5)
        ax_price.axhline(metrics.resistance_1, color="#3b82f6", linestyle="--", linewidth=1.2, label=res_lbl, zorder=5)
        ax_price.axhline(metrics.stop_loss, color="#ef4444", linestyle="--", linewidth=1.2, label=sl_lbl, zorder=5)

        # Title (ASCII-safe fallback so Linux VM without Korean fonts won't show missing glyphs)
        price_title = f"{metrics.price:,.0f} KRW" if curr == "원" else f"${metrics.price:,.2f}"
        ax_price.set_title(
            f"{metrics.ticker} | {price_title} ({metrics.change_pct:+.2f}%) | Score: {metrics.quant_score}/100 | RVOL: {metrics.rvol}x",
            color=text_color, fontsize=11, fontweight="bold", pad=10
        )
        ax_price.legend(
            loc="upper left", fontsize=7.5, ncol=3,
            facecolor="#0f172a", edgecolor=grid_color, labelcolor=text_color, framealpha=0.85
        )
        ax_vol.set_ylabel("Vol", color=text_color, fontsize=8)

        # Date ticks
        date_col = plot_df.columns[0]
        raw_dates = plot_df[date_col]
        tick_step = max(1, len(x) // 6)
        tick_idx = list(range(0, len(x), tick_step))
        tick_labels = [str(raw_dates.iloc[i])[:10] for i in tick_idx]
        ax_vol.set_xticks(tick_idx)
        ax_vol.set_xticklabels(tick_labels, rotation=0, color=text_color, fontsize=7.5)

        fig.subplots_adjust(left=0.08, right=0.97, top=0.90, bottom=0.10)

        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=110, facecolor=bg_color)
        buf.seek(0)
        return buf
    except Exception as e:
        logger.error(f"Chart generation failed for {metrics.ticker}: {e}")
        return None
    finally:
        if fig is not None:
            plt.close(fig)
        plt.close("all")
        gc.collect()
