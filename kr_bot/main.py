"""
Korean Stock Analysis Bot Main Pipeline (v2.0).
Computes deterministic QuantMetrics (MTF weekly filter, Foreign/Inst supply streak,
ATR, Bollinger, RVOL), fetches 48h stock news, generates dark-theme chart card,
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
from core.chart_generator import generate_stock_chart_card
from core.database import db_record_signal
from core.watchlist import get_watchlist
from kr_bot.fetcher import get_kr_stock_data

DEFAULT_KR_WATCHLIST = []


def analyze_kr_stock_with_chart(ticker_code: str, with_chart: bool = True) -> Tuple[str, Optional[io.BytesIO]]:
    """
    Fetch KRX stock data, compute v2.0 QuantMetrics + MTF + Foreign/Inst supply + News,
    optionally render chart card, and generate Structured AI report.
    """
    df, valuation = get_kr_stock_data(ticker_code, days=240)
    name = valuation.get("name", ticker_code)

    if df is None or df.empty or len(df) < 20:
        return f"### 🇰🇷 **{name} ({ticker_code})**\n- ⚠️ 데이터 수집 불가 또는 거래 데이터 부족\n", None

    df = add_technical_indicators(df, price_col="Close")

    latest = df.iloc[-1]
    prev = df.iloc[-2]

    if valuation.get("current_price") is not None:
        close_price = float(valuation["current_price"])
        change_val = float(valuation.get("change_price", 0.0))
        change_type = valuation.get("change_type", "SAME")
        change_pct = float(valuation.get("change_rate", 0.0))
        if change_type == "FALLING" and change_val > 0:
            change_val = -change_val
        if change_type == "FALLING" and change_pct > 0:
            change_pct = -change_pct
        prev_close = float(valuation.get("prev_close") or (close_price - change_val))
    else:
        close_price = float(latest["Close"])
        prev_close = float(prev["Close"])
        change_val = close_price - prev_close
        change_pct = ((close_price - prev_close) / prev_close) * 100

    sma20 = float(latest["SMA20"]) if not pd.isna(latest["SMA20"]) else None
    prev_sma20 = float(prev["SMA20"]) if not pd.isna(prev["SMA20"]) else None
    rsi14 = float(latest["RSI14"]) if not pd.isna(latest["RSI14"]) else None
    macd = float(latest["MACD"]) if not pd.isna(latest["MACD"]) else None
    macd_signal = float(latest["MACD_Signal"]) if not pd.isna(latest["MACD_Signal"]) else None

    if change_val > 0 or change_pct > 0:
        price_line = f"`{close_price:,.0f}원` (🔺 +{abs(change_val):,.0f}원 / `+{abs(change_pct):.2f}%`)"
    elif change_val < 0 or change_pct < 0:
        price_line = f"`{close_price:,.0f}원` (🔻 -{abs(change_val):,.0f}원 / `-{abs(change_pct):.2f}%`)"
    else:
        price_line = f"`{close_price:,.0f}원` (➖ 보합 `0.00%`)"

    sma_status = "정보 없음"
    if sma20 is not None:
        if prev_sma20 and prev_close < prev_sma20 and close_price >= sma20:
            sma_status = f"🚀 **20일선 상향 돌파** ({sma20:,.0f}원)"
        elif prev_sma20 and prev_close > prev_sma20 and close_price <= sma20:
            sma_status = f"⚠️ **20일선 하향 이탈** ({sma20:,.0f}원)"
        elif close_price >= sma20:
            sma_status = f"🟢 **20일선 상회** ({sma20:,.0f}원)"
        else:
            sma_status = f"🔴 **20일선 하회** ({sma20:,.0f}원)"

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

    per = f"{valuation['per']:.2f}배" if valuation.get("per") is not None else "N/A"
    pbr = f"{valuation['pbr']:.2f}배" if valuation.get("pbr") is not None else "N/A"
    div_yield = f"{valuation['div']:.2f}%" if valuation.get("div") is not None else "N/A"
    eps = f"{valuation['eps']:,.0f}원" if valuation.get("eps") is not None else "N/A"
    bps = f"{valuation['bps']:,.0f}원" if valuation.get("bps") is not None else "N/A"

    market_cap = valuation.get("market_cap", "N/A")
    week52_high = valuation.get("week52_high", "N/A")
    week52_low = valuation.get("week52_low", "N/A")

    # Fetch 48h stock-specific news
    news_items = get_stock_news(name, market="KR", limit=3)
    news_headlines = [n["title"] for n in news_items if n.get("title")]

    style = get_current_style()
    fundamentals = {
        "per": valuation.get("per"),
        "pbr": valuation.get("pbr"),
        "div_yield": valuation.get("div") or 0.0,
        "roe": None,
    }
    supply_info = valuation.get("supply") or {}

    metrics = compute_quant_metrics(
        df,
        ticker_code,
        name,
        fundamentals,
        mode=style,
        currency="원",
        supply_info=supply_info,
        news_headlines=news_headlines,
    )

    if metrics.quant_score >= 65:
        try:
            db_record_signal("kr", ticker_code, name, metrics.recommended_grade, metrics.quant_score, metrics.price)
        except Exception:
            pass

    chart_buf = generate_stock_chart_card(df, metrics) if with_chart else None
    chart_png_bytes = chart_buf.getvalue() if chart_buf else None
    ai_opinion = generate_structured_quant_opinion(metrics, mode=style, chart_png_bytes=chart_png_bytes)

    lines = [
        f"### 🇰🇷 **{name} ({ticker_code})**",
        f"- **현재가**: {price_line}",
    ]
    if market_cap != "N/A" or week52_high != "N/A":
        lines.append(f"- **기업규모/범위**: `시총: {market_cap}` | `52주: {week52_low} ~ {week52_high}`")

    lines.extend([
        f"- **20일 이평선**: {sma_status}",
        f"- **주봉 MTF 추세**: `{metrics.weekly_trend}`",
        f"- **RSI (14)**: {rsi_status} | **3일 변화량**: `{metrics.rsi_delta_3d:+.1f}`",
        f"- **MACD (12,26,9)**: {macd_status}",
        f"- **거래량 강도 (RVOL)**: 20일 평균 대비 `{metrics.rvol}배`",
    ])
    if metrics.supply_summary:
        lines.append(f"- **5일 수급 동향**: `{metrics.supply_summary}`")

    lines.extend([
        f"- **밸류에이션**: `PER: {per}` | `PBR: {pbr}` | `배당수익률: {div_yield}`",
        f"- **주당 가치**: `EPS: {eps}` | `BPS: {bps}`",
        f"- **가격 가이드**: `1차 지지: {metrics.support_1:,.0f}원` | `1차 목표: {metrics.resistance_1:,.0f}원` | `손절선: {metrics.stop_loss:,.0f}원`",
    ])
    if news_headlines:
        lines.append("- **최근 48시간 핵심 뉴스**:")
        for nh in news_headlines[:2]:
            lines.append(f"  · {nh}")
    lines.append(f"\n{ai_opinion}")

    return "\n".join(lines), chart_buf


def analyze_kr_stock(ticker_code: str) -> str:
    """Text-only wrapper for multi-stock watchlist summary."""
    report, _ = analyze_kr_stock_with_chart(ticker_code, with_chart=False)
    return report


def run_kr_bot(watchlist=None) -> str:
    """Run Korean stock analysis workflow."""
    if watchlist is None:
        watchlist = get_watchlist("kr")

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report_header = f"🏯 **[국내 증시(KRX) 데일리 분석 리포트]**\n📅 기준시각: `{now_str}`"

    from core.market_indices import get_kr_market_indices, format_indices_summary
    from core.news_fetcher import get_kr_market_news, format_news_summary
    from core.ai_analyzer import generate_market_opinion

    indices_data = get_kr_market_indices()
    indices_summary = format_indices_summary(indices_data, title="국내 대표 시장 지수 현황")

    news_items = get_kr_market_news(limit=3)
    news_summary = format_news_summary(news_items, title="오늘의 국내 증시 핵심 뉴스")

    market_ai_opinion = generate_market_opinion("KR", indices_data, news_items)

    if watchlist:
        stock_reports = [analyze_kr_stock(t) for t in watchlist]
        stocks_section = (
            f"📊 **국내 주요 종목 분석**\n"
            f"{'-' * 35}\n"
            + "\n\n".join(stock_reports)
        )
    else:
        stocks_section = (
            f"📊 **국내 종목 분석**\n"
            f"{'-' * 35}\n"
            f"• 등록된 국내 관심종목이 없습니다.\n"
            f"• `/add <종목명>` (예: `/add 삼성전자`, `/add 카카오`)로 관심종목을 추가해보세요!"
        )

    full_report = f"{report_header}\n\n{indices_summary}\n\n{news_summary}\n\n{market_ai_opinion}\n\n{stocks_section}"
    send_telegram_message(full_report)
    return full_report


if __name__ == "__main__":
    print("Starting KR Stock Bot pipeline...")
    run_kr_bot()
