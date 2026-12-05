"""
Portfolio Management & Signal Backtest Statistics Module (v2.0).
Provides:
  - /buy <ticker/name> <avg_price> <quantity>
  - /sell <ticker/name>
  - /portfolio (Real-time PnL, Stop-Loss / Target Price gap analysis)
  - /stats (T+5 and T+20 Signal Win-Rate & Average Return from SQLite signals table)
"""
import logging
from datetime import datetime
from typing import Dict, Any, List, Optional, Tuple
import pandas as pd

from core.database import (
    db_upsert_portfolio,
    db_remove_portfolio,
    db_get_portfolio,
    db_get_signal_stats,
    db_get_pending_signals,
    db_update_signal_outcome,
)
from core.router import route_stock_query
from core.indicators import add_technical_indicators
from core.quant_engine import compute_quant_metrics
from kr_bot.fetcher import find_kr_ticker_code, get_kr_stock_data
from us_bot.fetcher import get_us_stock_data

logger = logging.getLogger(__name__)


def _fetch_latest_price_and_guides(market: str, ticker: str) -> Tuple[Optional[float], str, Optional[float], Optional[float]]:
    """Fetch current price, company name, ATR-based stop_loss, and resistance_1."""
    if market == "kr":
        df, val = get_kr_stock_data(ticker, days=120)
        name = val.get("name", ticker)
        if df is None or df.empty:
            return val.get("current_price"), name, None, None
        df = add_technical_indicators(df, price_col="Close")
        curr_p = float(val.get("current_price") or df["Close"].iloc[-1])
        m = compute_quant_metrics(df, ticker, name, {"per": val.get("per")}, currency="원")
        return curr_p, name, m.stop_loss, m.resistance_1
    else:
        df, val = get_us_stock_data(ticker, period="6mo")
        name = val.get("name", ticker)
        if df is None or df.empty:
            return None, name, None, None
        df = add_technical_indicators(df, price_col="Close")
        curr_p = float(df["Close"].iloc[-1])
        m = compute_quant_metrics(df, ticker, name, {"per": val.get("pe")}, currency="$")
        return curr_p, name, m.stop_loss, m.resistance_1


def buy_portfolio_position(query: str, avg_price: float, quantity: float) -> Tuple[bool, str]:
    """Register or update a holding in the SQLite `portfolio` table."""
    if avg_price <= 0 or quantity <= 0:
        return False, "⚠️ 매수단가와 수량은 0보다 커야 합니다."

    market_tag, target = route_stock_query(query)
    if market_tag == "KR":
        kr_code = find_kr_ticker_code(target)
        if not kr_code:
            return False, f"❌ 국내 종목 **'{query}'**을(를) 찾을 수 없습니다."
        market = "kr"
        ticker = kr_code
    else:
        market = "us"
        ticker = target.upper()

    curr_p, name, rec_sl, rec_tp = _fetch_latest_price_and_guides(market, ticker)
    if curr_p is None and market == "us":
        # Fallback check KR
        kr_code = find_kr_ticker_code(query)
        if kr_code:
            market = "kr"
            ticker = kr_code
            curr_p, name, rec_sl, rec_tp = _fetch_latest_price_and_guides(market, ticker)
        else:
            return False, f"❌ 종목 **'{query}'**의 시세 데이터를 불러올 수 없습니다."

    # Default guardrail levels if ATR guide unavailable
    stop_loss = rec_sl if rec_sl else round(avg_price * 0.92, 2)
    target_price = rec_tp if rec_tp else round(avg_price * 1.12, 2)

    ok = db_upsert_portfolio(
        market=market,
        ticker=ticker,
        name=name,
        avg_price=avg_price,
        quantity=quantity,
        stop_loss=stop_loss,
        target_price=target_price,
    )
    if not ok:
        return False, "❌ 포트폴리오 DB 저장 중 오류가 발생했습니다."

    curr_sym = "원" if market == "kr" else "$"
    p_fmt = f"{avg_price:,.0f}{curr_sym}" if market == "kr" else f"${avg_price:,.2f}"
    sl_fmt = f"{stop_loss:,.0f}{curr_sym}" if market == "kr" else f"${stop_loss:,.2f}"
    tp_fmt = f"{target_price:,.0f}{curr_sym}" if market == "kr" else f"${target_price:,.2f}"

    return True, (
        f"✅ **포트폴리오 매수 등록 완료!**\n"
        f"• 종목: **{name} ({ticker})**\n"
        f"• 평단가 / 수량: `{p_fmt}` × `{quantity:g}주`\n"
        f"• 자동 가드레일: 손절선 `{sl_fmt}` | 1차 목표가 `{tp_fmt}`"
    )


def sell_portfolio_position(query: str) -> Tuple[bool, str]:
    """Remove a holding from the SQLite `portfolio` table."""
    clean_q = (query or "").strip()
    if not clean_q:
        return False, "⚠️ 매도(삭제)할 종목명 또는 티커를 입력해주세요."

    kr_code = find_kr_ticker_code(clean_q)
    if kr_code and db_remove_portfolio(kr_code, market="kr"):
        return True, f"💰 포트폴리오에서 국내 종목 **{clean_q} ({kr_code})**을(를) 매도 처리(삭제)했습니다."

    if db_remove_portfolio(clean_q.upper(), market="us"):
        return True, f"💰 포트폴리오에서 미국 종목 **{clean_q.upper()}**을(를) 매도 처리(삭제)했습니다."

    if db_remove_portfolio(clean_q):
        return True, f"💰 포트폴리오에서 **{clean_q}**을(를) 매도 처리(삭제)했습니다."

    return False, f"⚠️ 보유 포트폴리오에서 **'{clean_q}'**을(를) 찾을 수 없습니다."


def format_portfolio_report() -> str:
    """Generate real-time PnL and guardrail gap report for all portfolio holdings."""
    rows = db_get_portfolio("all")
    if not rows:
        return (
            "💼 **[내 포트폴리오 & 리스크 가드레일]**\n"
            + "-" * 35
            + "\n• 현재 등록된 보유 종목이 없습니다.\n"
            + "• `/buy <종목> <매수단가> <수량>` 으로 보유 종목을 등록해보세요!\n"
            + "  예: `/buy 삼성전자 72000 10` 또는 `/buy NVDA 135.5 5`"
        )

    lines = [
        "💼 **[내 포트폴리오 실시간 평가손익 & 가드레일]**",
        f"🕒 기준시각: `{datetime.now().strftime('%Y-%m-%d %H:%M')}`",
        "=" * 35,
    ]

    kr_cost = 0.0
    kr_eval = 0.0
    us_cost = 0.0
    us_eval = 0.0

    for item in rows:
        mkt = item["market"]
        ticker = item["ticker"]
        name = item["name"]
        avg_p = float(item["avg_price"])
        qty = float(item["quantity"])
        sl = item.get("stop_loss")
        tp = item.get("target_price")

        curr_p, live_name, _, _ = _fetch_latest_price_and_guides(mkt, ticker)
        if live_name and live_name != ticker:
            name = live_name

        if curr_p is None:
            lines.append(f"\n• **{name} ({ticker})**: 시세 조회 지연 (평단 `{avg_p:,.2f}` × `{qty:g}주`)")
            continue

        cost = avg_p * qty
        eval_amt = curr_p * qty
        pnl = eval_amt - cost
        pnl_pct = ((curr_p - avg_p) / avg_p) * 100 if avg_p > 0 else 0.0

        if mkt == "kr":
            kr_cost += cost
            kr_eval += eval_amt
            flag = "🇰🇷"
            p_str = f"{curr_p:,.0f}원"
            avg_str = f"{avg_p:,.0f}원"
            pnl_str = f"{pnl:+,.0f}원"
        else:
            us_cost += cost
            us_eval += eval_amt
            flag = "🇺🇸"
            p_str = f"${curr_p:,.2f}"
            avg_str = f"${avg_p:,.2f}"
            pnl_str = f"{pnl:+,.2f}$"

        icon = "🟢" if pnl >= 0 else "🔴"
        sl_gap = f"{((curr_p - sl) / sl) * 100:+.1f}%" if sl and sl > 0 else "N/A"
        tp_gap = f"{((tp - curr_p) / curr_p) * 100:+.1f}%" if tp and curr_p > 0 else "N/A"

        lines.append(
            f"\n{flag} **{name} ({ticker})** | `{qty:g}주`\n"
            f"  • 현재가: `{p_str}` (평단 `{avg_str}`)\n"
            f"  • 평가손익: {icon} `{pnl_str}` (`{pnl_pct:+.2f}%`)\n"
            f"  • 가드레일 괴리: 손절선 대비 `{sl_gap}` | 목표가까지 `{tp_gap}`"
        )

    lines.append("\n" + "-" * 35)
    if kr_cost > 0:
        kr_pnl = kr_eval - kr_cost
        kr_pct = (kr_pnl / kr_cost) * 100
        lines.append(f"🇰🇷 **국내 합계**: 평가 `{kr_eval:,.0f}원` (`{kr_pnl:+,.0f}원` / `{kr_pct:+.2f}%`)")
    if us_cost > 0:
        us_pnl = us_eval - us_cost
        us_pct = (us_pnl / us_cost) * 100
        lines.append(f"🇺🇸 **미국 합계**: 평가 `${us_eval:,.2f}` (`{us_pnl:+,.2f}$` / `{us_pct:+.2f}%`)")

    return "\n".join(lines)


def update_pending_signal_outcomes() -> int:
    """
    Update T+5 and T+20 trading-day forward returns for previously recorded signals.
    Returns number of updated records.
    """
    pending = db_get_pending_signals()
    if not pending:
        return 0

    updated_count = 0
    for sig in pending:
        sig_id = sig["id"]
        mkt = sig["market"]
        ticker = sig["ticker"]
        entry_p = float(sig["entry_price"])
        created_date = str(sig["created_at"])[:10]
        if entry_p <= 0:
            continue

        try:
            if mkt == "kr":
                df, _ = get_kr_stock_data(ticker, days=90)
            else:
                df, _ = get_us_stock_data(ticker, period="3mo")

            if df is None or df.empty:
                continue

            idx_dates = pd.to_datetime(df.index).strftime("%Y-%m-%d")
            future_bars = df[idx_dates > created_date]
            if future_bars.empty:
                continue

            p5 = sig.get("price_5d")
            r5 = sig.get("return_5d")
            p20 = sig.get("price_20d")
            r20 = sig.get("return_20d")

            changed = False
            if p5 is None and len(future_bars) >= 5:
                p5 = float(future_bars["Close"].iloc[4])
                r5 = round(((p5 - entry_p) / entry_p) * 100, 2)
                changed = True

            if p20 is None and len(future_bars) >= 20:
                p20 = float(future_bars["Close"].iloc[19])
                r20 = round(((p20 - entry_p) / entry_p) * 100, 2)
                changed = True

            if changed:
                db_update_signal_outcome(sig_id, price_5d=p5, return_5d=r5, price_20d=p20, return_20d=r20)
                updated_count += 1
        except Exception as e:
            logger.debug(f"Signal outcome update note ({ticker}): {e}")

    return updated_count


def format_signal_stats_report() -> str:
    """Format T+5 and T+20 signal win-rate and average return report."""
    stats = db_get_signal_stats()
    total = stats["total_signals"]
    t5 = stats["t5"]
    t20 = stats["t20"]
    recent = stats["recent"]

    lines = [
        "📊 **[AI 퀀트 추천 시그널 백테스트 성과 통계]**",
        "=" * 35,
        f"• 누적 추적 시그널 수 (`[적극/분할 매수]`): **{total}건**\n",
        f"⏱️ **T+5 영업일 (단기 스윙 성과)**",
        f"• 검증 완료: `{t5['count']}건` | 승률: **{t5['win_rate']}%** | 평균 수익률: `{t5['avg_return']:+.2f}%`\n",
        f"📆 **T+20 영업일 (중기 추세 성과)**",
        f"• 검증 완료: `{t20['count']}건` | 승률: **{t20['win_rate']}%** | 평균 수익률: `{t20['avg_return']:+.2f}%`",
    ]

    if recent:
        lines.append("\n📜 **최근 기록된 매수 시그널 (최대 5건)**")
        lines.append("-" * 35)
        for r in recent[:5]:
            flag = "🇰🇷" if r["market"] == "kr" else "🇺🇸"
            r5_str = f"T+5 `{r['return_5d']:+.1f}%`" if r.get("return_5d") is not None else "T+5 대기"
            r20_str = f"T+20 `{r['return_20d']:+.1f}%`" if r.get("return_20d") is not None else "T+20 대기"
            lines.append(
                f"• {flag} **{r['name']} ({r['ticker']})** (`{r['created_at'][:10]}` / `{r['quant_score']}점`)\n"
                f"  └ {r5_str} | {r20_str}"
            )
    else:
        lines.append("\n💡 *종목 분석 시 점수 65점 이상(`분할/적극 매수`)이 나오면 자동으로 백테스트 DB에 기록됩니다.*")

    return "\n".join(lines)
