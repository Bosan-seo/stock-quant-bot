"""
Deterministic Quant Pre-computation Engine (v2.0).
Computes:
  - Daily technicals: SMA20, SMA60, Bollinger Bands(20,2), RSI(14) + 3d Delta,
    MACD(12,26,9) slope, RVOL, ATR(14)
  - Multi-Timeframe (MTF) Weekly Filter: W-FRI resampling, 20-week SMA & slope
  - KR Investor Supply Factor: Foreign/Institutional 5-day net buying streak
  - Stock-specific context: 48h news headlines & upcoming earnings D-Day
  - Objective 1st support, 1st target/resistance, stop-loss, and mode-weighted score (0~100)
Enforces the Zero-Calculation Rule to prevent LLM hallucinations.
"""
from dataclasses import dataclass, field
from typing import Optional, Dict, Any, List
import numpy as np
import pandas as pd


@dataclass
class QuantMetrics:
    ticker: str
    name: str
    currency: str
    price: float
    change_pct: float
    sma20: float
    sma60: float
    sma20_gap_pct: float
    rsi14: float
    rsi_delta_3d: float
    macd: float
    macd_signal: float
    macd_hist_slope: str
    rvol: float
    atr14: float
    support_1: float
    resistance_1: float
    stop_loss: float
    per_str: str
    pbr_str: str
    div_yield_str: str
    quant_score: int
    recommended_grade: str
    # v2.0 additions
    weekly_sma20: Optional[float] = None
    weekly_slope_pct: float = 0.0
    weekly_trend: str = "주봉 추세 분석 불가"
    foreign_consec_days: int = 0
    inst_consec_days: int = 0
    supply_summary: str = ""
    news_headlines: List[str] = field(default_factory=list)
    earnings_dday: Optional[str] = None


def _compute_mtf_weekly_trend(df: pd.DataFrame, close_col: str, daily_price: float, daily_sma20: float) -> Dict[str, Any]:
    """Resample daily bars to weekly (W-FRI) and analyze 20-week SMA position & slope."""
    try:
        w_df = df[[close_col]].copy()
        if not isinstance(w_df.index, pd.DatetimeIndex):
            w_df.index = pd.to_datetime(w_df.index)
        weekly_close = w_df[close_col].resample("W-FRI").last().dropna()
        if len(weekly_close) < 10:
            return {"w_sma20": None, "w_slope_pct": 0.0, "w_trend": "주봉 데이터 부족 (단기 분석)"}

        w_sma20_series = weekly_close.rolling(20, min_periods=10).mean().dropna()
        if w_sma20_series.empty:
            return {"w_sma20": None, "w_slope_pct": 0.0, "w_trend": "주봉 이평 산출 중"}

        w_curr_close = float(weekly_close.iloc[-1])
        w_sma20_now = float(w_sma20_series.iloc[-1])
        w_sma20_prev = float(w_sma20_series.iloc[-3]) if len(w_sma20_series) >= 3 else float(w_sma20_series.iloc[0])
        w_slope_pct = round(((w_sma20_now - w_sma20_prev) / w_sma20_prev) * 100, 2) if w_sma20_prev > 0 else 0.0

        above_weekly = w_curr_close >= w_sma20_now
        above_daily = daily_price >= daily_sma20

        if above_weekly and w_slope_pct >= 0:
            if above_daily:
                trend = "주봉·일봉 동반 상승 추세 (정배열)"
            else:
                trend = "주봉 상승 추세 내 일봉 눌림목 (추세 내 조정)"
        elif above_weekly and w_slope_pct < 0:
            trend = "주봉 20주선 상단 횡보·탄력 둔화 구간"
        else:
            if above_daily:
                trend = "주봉 하락 추세 속 역추세 단기 반등 (단기 대응)"
            else:
                trend = "주봉·일봉 동반 하락 조정 (보수적 접근)"

        return {
            "w_sma20": round(w_sma20_now, 2),
            "w_slope_pct": w_slope_pct,
            "w_trend": trend,
        }
    except Exception:
        return {"w_sma20": None, "w_slope_pct": 0.0, "w_trend": "주봉 추세 분석 불가"}


def compute_quant_metrics(
    df: pd.DataFrame,
    ticker: str,
    name: str,
    fundamentals: Dict[str, Any],
    mode: str = "standard",
    currency: str = "$",
    supply_info: Optional[Dict[str, Any]] = None,
    news_headlines: Optional[List[str]] = None,
    earnings_dday: Optional[str] = None,
) -> QuantMetrics:
    """
    Compute full v2.0 deterministic QuantMetrics from historical OHLCV DataFrame.
    """
    col_map = {str(c).lower(): c for c in df.columns}
    close_col = col_map.get("close", "Close")
    high_col = col_map.get("high", "High")
    low_col = col_map.get("low", "Low")
    vol_col = col_map.get("volume", "Volume")

    close = df[close_col].astype(float)
    high = df[high_col].astype(float) if high_col in df.columns else close
    low = df[low_col].astype(float) if low_col in df.columns else close
    vol = df[vol_col].astype(float) if vol_col in df.columns else pd.Series(1.0, index=df.index)

    price = float(close.iloc[-1])
    prev_price = float(close.iloc[-2]) if len(close) >= 2 else price
    change_pct = round(((price - prev_price) / prev_price) * 100, 2) if prev_price > 0 else 0.0

    # 1. SMA20, SMA60, Bollinger Bands (20, 2)
    sma20_series = close.rolling(20, min_periods=5).mean()
    sma60_series = close.rolling(60, min_periods=10).mean()
    std20_series = close.rolling(20, min_periods=5).std().fillna(0)
    sma20 = float(sma20_series.iloc[-1])
    sma60 = float(sma60_series.iloc[-1])
    bb_upper = float(sma20 + 2 * std20_series.iloc[-1])
    bb_lower = float(sma20 - 2 * std20_series.iloc[-1])
    sma20_gap_pct = round(((price - sma20) / sma20) * 100, 2) if sma20 > 0 else 0.0

    # 2. RSI(14) & 3-day Delta
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    rsi_series = (100 - (100 / (1 + rs))).fillna(50.0)
    rsi14 = round(float(rsi_series.iloc[-1]), 1)
    rsi_prev_3d = float(rsi_series.iloc[-4]) if len(rsi_series) >= 4 else float(rsi_series.iloc[0])
    rsi_delta_3d = round(float(rsi14 - rsi_prev_3d), 1)

    # 3. MACD (12, 26, 9) & Histogram Slope
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    macd_series = ema12 - ema26
    signal_series = macd_series.ewm(span=9, adjust=False).mean()
    hist_series = macd_series - signal_series

    macd_val = round(float(macd_series.iloc[-1]), 2)
    sig_val = round(float(signal_series.iloc[-1]), 2)
    hist_now = float(hist_series.iloc[-1])
    hist_prev = float(hist_series.iloc[-2]) if len(hist_series) >= 2 else hist_now

    if hist_prev <= 0 and hist_now > 0:
        macd_hist_slope = "골든크로스 발생(상승 추세 전환)"
    elif hist_prev >= 0 and hist_now < 0:
        macd_hist_slope = "데드크로스 발생(하락 조정 전환)"
    elif hist_now > 0 and hist_now > hist_prev:
        macd_hist_slope = "양(+)봉 확대(상승 가속)"
    elif hist_now > 0 and hist_now <= hist_prev:
        macd_hist_slope = "양(+)봉 축소(상승 탄력 둔화)"
    elif hist_now < 0 and hist_now > hist_prev:
        macd_hist_slope = "음(-)봉 축소(하락 진정/반등 모색)"
    else:
        macd_hist_slope = "음(-)봉 확대(하락 모멘텀 심화)"

    # 4. RVOL & ATR(14)
    vol_ma20 = float(vol.iloc[-21:-1].mean()) if len(vol) >= 21 else float(vol.mean())
    rvol = round(float(vol.iloc[-1]) / vol_ma20, 2) if vol_ma20 > 0 else 1.0

    tr = pd.concat([
        high - low,
        (high - close.shift(1)).abs(),
        (low - close.shift(1)).abs()
    ], axis=1).max(axis=1)
    atr14_series = tr.rolling(14, min_periods=3).mean().fillna(price * 0.02)
    atr14 = float(atr14_series.iloc[-1])

    # 5. ATR & Bollinger Bands Support / Resistance / Stop-Loss
    if price >= sma20:
        support_1 = round(max(bb_lower, min(sma20, price - 1.2 * atr14)), 2)
        resistance_1 = round(min(bb_upper, price + 1.8 * atr14), 2)
    else:
        support_1 = round(max(bb_lower, price - 1.2 * atr14), 2)
        resistance_1 = round(sma20, 2)
    stop_loss = round(max(0.01, price - 2.0 * atr14), 2)

    # 6. Multi-Timeframe (Weekly) Trend Filter
    mtf = _compute_mtf_weekly_trend(df, close_col, price, sma20)

    # 7. KR Investor Supply Factor
    supply_data = supply_info or {}
    f_consec = int(supply_data.get("foreign_consec_days", 0) or 0)
    i_consec = int(supply_data.get("inst_consec_days", 0) or 0)
    supply_summary = str(supply_data.get("supply_summary", "")).strip()

    # 8. Safe Valuation Formatting
    def _to_float(val: Any, strip_chars: str) -> Optional[float]:
        if val is None:
            return None
        try:
            s = str(val)
            for ch in strip_chars:
                s = s.replace(ch, "")
            return float(s.replace(",", "").strip())
        except Exception:
            return None

    per = _to_float(fundamentals.get("per"), "배")
    pbr = _to_float(fundamentals.get("pbr"), "배")
    div_y = _to_float(fundamentals.get("div_yield"), "%")

    per_str = f"{per:.1f}배" if per and per > 0 else "N/A(적자 또는 미집계)"
    pbr_str = f"{pbr:.2f}배" if pbr and pbr > 0 else "N/A"
    div_yield_str = f"{div_y:.2f}%" if div_y is not None and div_y >= 0 else "0.0%"

    # 9. Deterministic Quant Score (0~100) incorporating MTF & Supply
    tech_score = 50
    if price > sma20:
        tech_score += 15
    if hist_now > hist_prev:
        tech_score += 12
    if 40 <= rsi14 <= 65 and rsi_delta_3d > 0:
        tech_score += 8
    elif rsi14 < 35 and rsi_delta_3d > 0:
        tech_score += 14
    elif rsi14 > 75:
        tech_score -= 12
    if rvol >= 1.4 and change_pct > 0:
        tech_score += 8

    # MTF adjustment
    if "동반 상승 추세" in mtf["w_trend"] or "상승 추세 내 일봉 눌림목" in mtf["w_trend"]:
        tech_score += 8
    elif "동반 하락 조정" in mtf["w_trend"] or "역추세 단기 반등" in mtf["w_trend"]:
        tech_score -= 8

    # KR Supply adjustment
    if f_consec >= 3 and i_consec >= 2:
        tech_score += 10
    elif f_consec >= 3 or i_consec >= 3:
        tech_score += 5
    elif f_consec <= -3 and i_consec <= -3:
        tech_score -= 8

    val_score = 50
    if per and 0 < per < 15:
        val_score += 20
    elif per and per > 40:
        val_score -= 10
    if pbr and 0 < pbr < 1.2:
        val_score += 15
    if div_y and div_y >= 3.5:
        val_score += 15

    mode_lower = mode.lower()
    if mode_lower == "conservative":
        final_score = int(np.clip(tech_score * 0.35 + val_score * 0.65, 0, 100))
    elif mode_lower == "momentum":
        final_score = int(np.clip(tech_score * 0.85 + val_score * 0.15, 0, 100))
    else:
        final_score = int(np.clip(tech_score * 0.60 + val_score * 0.40, 0, 100))

    if final_score >= 80:
        grade = "🟢 **[적극 매수 / 상승 유력]**"
    elif final_score >= 65:
        grade = "🔵 **[분할 매수 / 눌림목 관심]**"
    elif final_score >= 45:
        grade = "⚖️ **[중립 / 관망 권고]**"
    elif final_score >= 30:
        grade = "🟡 **[비중 축소 / 리스크 관리]**"
    else:
        grade = "🔴 **[보수적 접근 / 손절 고려]**"

    return QuantMetrics(
        ticker=ticker,
        name=name,
        currency=currency,
        price=price,
        change_pct=change_pct,
        sma20=round(sma20, 2),
        sma60=round(sma60, 2),
        sma20_gap_pct=sma20_gap_pct,
        rsi14=rsi14,
        rsi_delta_3d=rsi_delta_3d,
        macd=macd_val,
        macd_signal=sig_val,
        macd_hist_slope=macd_hist_slope,
        rvol=rvol,
        atr14=round(atr14, 2),
        support_1=support_1,
        resistance_1=resistance_1,
        stop_loss=stop_loss,
        per_str=per_str,
        pbr_str=pbr_str,
        div_yield_str=div_yield_str,
        quant_score=final_score,
        recommended_grade=grade,
        weekly_sma20=mtf["w_sma20"],
        weekly_slope_pct=mtf["w_slope_pct"],
        weekly_trend=mtf["w_trend"],
        foreign_consec_days=f_consec,
        inst_consec_days=i_consec,
        supply_summary=supply_summary,
        news_headlines=news_headlines or [],
        earnings_dday=earnings_dday,
    )
