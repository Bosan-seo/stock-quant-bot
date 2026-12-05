"""
US Stock Analysis Bot Main Pipeline (v2.0).
Computes deterministic QuantMetrics (MTF weekly filter, ATR, Bollinger, RVOL),
fetches 48h stock news & earnings D-Day, generates dark-theme chart card,
records buy signals to SQLite, and produces Structured Gemini AI diagnosis.
"""
import io
import os
import sys
from datetime import datetime
from typing import Optional, Tuple
import pandas as pd

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.indicators import add_technical_indicators
from core.notifier import send_telegram_message
from core.quant_engine import compute_quant_metrics
from core.ai_analyzer import generate_structured_quant_opinion
from core.user_config import get_current_style
from core.news_fetcher import get_stock_news
from core.calendar import get_stock_earnings_dday
from core.chart_generator import generate_stock_chart_card
from core.database import db_record_signal
from core.watchlist import get_watchlist
from us_bot.fetcher import get_us_stock_data

DEFAULT_WATCHLIST = []


def analyze_us_stock_with_chart(ticker: str, with_chart: bool = True) -> Tuple[str, Optional[io.BytesIO]]:
    """
    Fetch US stock data, compute v2.0 QuantMetrics + MTF + News + Earnings,
    optionally render chart card, and generate Structured AI report.
    """
    df, valuation = get_us_stock_data(ticker, period="1y")
    if df is None or df.empty or len(df) < 20:
        return f"### 🇺🇸 {ticker}\n- ⚠️ 데이터 수집 불가 또는 데이터 수 부족\n", None

    df = add_technical_indicators(df, price_col="Close")

    latest = df.iloc[-1]
    prev = df.iloc[-2]

    close_price = float(latest["Close"])
    prev_close = float(prev["Close"])
    change_val = close_price - prev_close
    change_pct = ((close_price - prev_close) / prev_close) * 100

    sma20 = float(latest["SMA20"]) if not pd.isna(latest["SMA20"]) else None
    prev_sma20 = float(prev["SMA20"]) if not pd.isna(prev["SMA20"]) else None
    rsi14 = float(latest["RSI14"]) if not pd.isna(latest["RSI14"]) else None
    macd = float(latest["MACD"]) if not pd.isna(latest["MACD"]) else None
    macd_signal = float(latest["MACD_Signal"]) if not pd.isna(latest["MACD_Signal"]) else None

    if change_val > 0:
        price_line = f"`${close_price:,.2f}` (🔺 +${change_val:,.2f} / `+{change_pct:.2f}%`)"
    elif change_val < 0:
        price_line = f"`${close_price:,.2f}` (🔻 -${abs(change_val):,.2f} / `{change_pct:.2f}%`)"
    else:
        price_line = f"`${close_price:,.2f}` (➖ 보합 `0.00%`)"

    sma_status = "정보 없음"
    if sma20 is not None:
        if prev_sma20 and prev_close < prev_sma20 and close_price >= sma20:
            sma_status = f"🚀 **20일선 상향 돌파** (${sma20:,.2f})"
        elif prev_sma20 and prev_close > prev_sma20 and close_price <= sma20:
            sma_status = f"⚠️ **20일선 하향 이탈** (${sma20:,.2f})"
        elif close_price >= sma20:
            sma_status = f"🟢 **20일선 상회** (${sma20:,.2f})"
        else:
            sma_status = f"🔴 **20일선 하회** (${sma20:,.2f})"

    rsi_status = "정보 없음"
    if rsi14 is not None:
        if rsi14 >= 70:
            rsi_status = f"🔥 **과매수 경계** (`{rsi14:.1f}`)"
        elif rsi14 <= 30:
            rsi_status = f"🧊 **과매도 반등 기대** (`{rsi14:.1f}`)"
        else:
            rsi_status = f"⚖️ **중립** (`{rsi14:.1f}`)"

    macd_status = "정보 없음"
    if macd is not None and macd_signal is not None:
        if macd >= macd_signal:
            macd_status = "📈 **골든크로스 / 상승 추세 유지**"
        else:
            macd_status = "📉 **데드크로스 / 하락 조정 추세**"

    name = valuation.get("name", ticker)
    pe = f"{valuation['pe']:.2f}배" if valuation.get("pe") is not None else "N/A"
    pbr = f"{valuation['pbr']:.2f}배" if valuation.get("pbr") is not None else "N/A"
    roe = f"{valuation['roe']:.2f}%" if valuation.get("roe") is not None else "N/A"

    # Fetch stock-specific 48h news & earnings D-Day
    news_items = get_stock_news(ticker, market="US", limit=3)
    news_headlines = [n["title"] for n in news_items if n.get("title")]
    earnings_info = get_stock_earnings_dday(ticker)
    earnings_str = f"{earnings_info['date']} ({earnings_info['d_day']})" if earnings_info else None

    style = get_current_style()
    fundamentals = {
        "per": valuation.get("pe"),
        "pbr": valuation.get("pbr"),
        "div_yield": valuation.get("div_yield") or 0.0,
        "roe": valuation.get("roe"),
    }
    metrics = compute_quant_metrics(
        df,
        ticker,
        name,
        fundamentals,
        mode=style,
        currency="$",
        news_headlines=news_headlines,
        earnings_dday=earnings_str,
    )

    # Record high-conviction buy signals to SQLite for backtest tracking
    if metrics.quant_score >= 65:
        try:
            db_record_signal("us", ticker.upper(), name, metrics.recommended_grade, metrics.quant_score, metrics.price)
        except Exception:
            pass

    ai_opinion = None
    chart_buf = generate_stock_chart_card(df, metrics) if with_chart else None
    chart_png_bytes = chart_buf.getvalue() if chart_buf else None
    ai_opinion = generate_structured_quant_opinion(metrics, mode=style, chart_png_bytes=chart_png_bytes)

    lines = [
        f"### 🇺🇸 **{name} ({ticker})**",
        f"- **현재가**: {price_line}",
        f"- **20일 이평선**: {sma_status}",
        f"- **주봉 MTF 추세**: `{metrics.weekly_trend}`",
        f"- **RSI (14)**: {rsi_status} | **3일 변화량**: `{metrics.rsi_delta_3d:+.1f}`",
        f"- **MACD (12,26,9)**: {macd_status}",
        f"- **거래량 강도 (RVOL)**: 20일 평균 대비 `{metrics.rvol}배`",
        f"- **밸류에이션**: `PER: {pe}` | `PBR: {pbr}` | `ROE: {roe}`",
        f"- **가격 가이드**: `1차 지지: ${metrics.support_1:,.2f}` | `1차 목표: ${metrics.resistance_1:,.2f}` | `손절선: ${metrics.stop_loss:,.2f}`",
    ]
    if earnings_str:
        lines.append(f"- **차기 실적 발표**: `🔔 {earnings_str}`")
    if news_headlines:
        lines.append("- **최근 48시간 핵심 뉴스**:")
        for nh in news_headlines[:2]:
            lines.append(f"  · {nh}")
    lines.append(f"\n{ai_opinion}")

    return "\n".join(lines), chart_buf


def analyze_us_stock(ticker: str) -> str:
    """Text-only wrapper for multi-stock watchlist summary."""
    report, _ = analyze_us_stock_with_chart(ticker, with_chart=False)
    return report


def run_us_bot(watchlist=None) -> str:
    """Run US stock analysis workflow."""
    if watchlist is None:
        watchlist = get_watchlist("us")

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report_header = f"🗽 **[미국 증시 데일리 분석 리포트]**\n📅 기준시각: `{now_str}`"

    from core.market_indices import get_us_market_indices, format_indices_summary
    from core.news_fetcher import get_us_market_news, format_news_summary
    from core.ai_analyzer import generate_market_opinion

    indices_data = get_us_market_indices()
    indices_summary = format_indices_summary(indices_data, title="미국 3대 시장 지수 현황")

    news_items = get_us_market_news(limit=3)
    news_summary = format_news_summary(news_items, title="오늘의 미국 증시 핵심 뉴스")

    market_ai_opinion = generate_market_opinion("US", indices_data, news_items)

    if watchlist:
        stock_reports = [analyze_us_stock(t) for t in watchlist]
        stocks_section = (
            f"📈 **관심 종목 기술적 & 밸류에이션 분석**\n"
            f"{'-' * 35}\n"
            + "\n\n".join(stock_reports)
        )
    else:
        stocks_section = (
            f"📈 **관심 종목 분석**\n"
            f"{'-' * 35}\n"
            f"• 등록된 미국 관심종목이 없습니다.\n"
            f"• `/add <티커>` (예: `/add AAPL`, `/add TSLA`)로 관심종목을 추가해보세요!"
        )

    full_report = f"{report_header}\n\n{indices_summary}\n\n{news_summary}\n\n{market_ai_opinion}\n\n{stocks_section}"
    send_telegram_message(full_report)
    return full_report


if __name__ == "__main__":
    print("Starting US Stock Bot pipeline...")
    run_us_bot()
