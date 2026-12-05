"""
Proactive Alpha Push Scheduler Module (v2.0) using python-telegram-bot JobQueue.
Scheduled Tasks (Asia/Seoul timezone):
  1. Pre-market Briefings:
     - KRX: Weekdays 08:20 KST
     - US:  Weekdays 22:50 KST
  2. Intraday Anomaly Scanner (every 30 mins):
     - Scans for RVOL >= 2.5 + SMA20 upward breakout with same-day deduplication
  3. Portfolio Guardrail Monitor (every 10 mins):
     - Alerts immediately when a holding drops below stop_loss or reaches target_price
  4. Daily Signal Outcome Batch Updater:
     - Updates T+5 / T+20 forward returns in SQLite `signals` table after market close
"""
import os
import asyncio
import logging
from datetime import datetime, time as dtime
from typing import Set, Tuple, Optional
import pytz

from core.database import db_get_portfolio
from core.watchlist import get_watchlist
from core.macro import get_macro_indicators, format_macro_summary
from core.market_indices import get_kr_market_indices, get_us_market_indices, format_indices_summary
from core.news_fetcher import get_kr_market_news, get_us_market_news, format_news_summary
from core.screener import scan_intraday_anomalies
from core.portfolio import _fetch_latest_price_and_guides, update_pending_signal_outcomes

logger = logging.getLogger(__name__)
KST = pytz.timezone("Asia/Seoul")

# Same-day deduplication sets: (YYYY-MM-DD, ticker, alert_type)
_ALERTED_ANOMALIES: Set[Tuple[str, str, str]] = set()
_ALERTED_GUARDRAILS: Set[Tuple[str, str, str]] = set()


def _get_target_chat_id() -> Optional[str]:
    return (os.getenv("TELEGRAM_CHAT_ID") or os.getenv("ADMIN_USER_ID") or "").strip() or None


async def _safe_push_message(bot, chat_id: str, text: str) -> None:
    try:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode="Markdown")
    except Exception:
        try:
            await bot.send_message(chat_id=chat_id, text=text, parse_mode=None)
        except Exception as e:
            logger.error(f"Proactive push failed: {e}")


def _build_premarket_briefing_sync(market: str) -> str:
    """Build concise pre-market briefing with macro + indices + portfolio/watchlist news."""
    now_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
    macro_data = get_macro_indicators()
    macro_txt = format_macro_summary(macro_data)

    portfolio_tickers = [p["ticker"] for p in db_get_portfolio(market.lower())]
    watchlist_tickers = get_watchlist(market.lower())
    focus_tickers = list(dict.fromkeys(portfolio_tickers + watchlist_tickers))

    if market.upper() == "KR":
        header = f"🔔 **[국내장 장전 Alpha 브리핑]** (`{now_str}`)"
        idx_txt = format_indices_summary(get_kr_market_indices(), title="전일 국내 주요 지수")
        news_txt = format_news_summary(get_kr_market_news(limit=3), title="개장 전 핵심 이슈 Top 3")
    else:
        header = f"🔔 **[미국장 개장 전 Alpha 브리핑]** (`{now_str}`)"
        idx_txt = format_indices_summary(get_us_market_indices(), title="전일 미국 주요 지수")
        news_txt = format_news_summary(get_us_market_news(limit=3), title="개장 전 월가 핵심 이슈 Top 3")

    focus_line = ", ".join(focus_tickers[:10]) if focus_tickers else "등록된 관심/보유 종목 없음"
    return (
        f"{header}\n\n"
        f"{macro_txt}\n\n"
        f"{idx_txt}\n\n"
        f"{news_txt}\n\n"
        f"⭐ **오늘의 집중 모니터링 종목**: `{focus_line}`"
    )


async def job_premarket_kr(context) -> None:
    chat_id = _get_target_chat_id()
    if not chat_id:
        return
    msg = await asyncio.to_thread(_build_premarket_briefing_sync, "KR")
    await _safe_push_message(context.bot, chat_id, msg)


async def job_premarket_us(context) -> None:
    chat_id = _get_target_chat_id()
    if not chat_id:
        return
    msg = await asyncio.to_thread(_build_premarket_briefing_sync, "US")
    await _safe_push_message(context.bot, chat_id, msg)


def _is_any_market_active(now_kst: datetime) -> bool:
    """Check if KRX (09:00-15:35 KST Mon-Fri) or US regular session (22:30-06:00 KST) is active."""
    wd = now_kst.weekday()
    hhmm = now_kst.hour * 100 + now_kst.minute
    kr_open = (wd < 5) and (900 <= hhmm <= 1535)
    us_evening = (wd < 5) and (hhmm >= 2230)
    us_morning = (wd in (1, 2, 3, 4, 5)) and (hhmm <= 605)
    return kr_open or us_evening or us_morning


def _scan_anomalies_dedup_sync() -> list:
    today_str = datetime.now(KST).strftime("%Y-%m-%d")
    anomalies = scan_intraday_anomalies(rvol_threshold=2.5)
    fresh = []
    for item in anomalies:
        key = (today_str, item["market"], item["ticker"])
        if key not in _ALERTED_ANOMALIES:
            _ALERTED_ANOMALIES.add(key)
            fresh.append(item)
    return fresh


async def job_intraday_anomaly_scanner(context) -> None:
    chat_id = _get_target_chat_id()
    if not chat_id:
        return
    now_kst = datetime.now(KST)
    if not _is_any_market_active(now_kst):
        return

    fresh = await asyncio.to_thread(_scan_anomalies_dedup_sync)
    if not fresh:
        return

    lines = [
        f"🚨 **[장중 이상 수급 & 20일선 돌파 포착!]** (`{now_kst.strftime('%H:%M KST')}`)",
        "• 조건: `RVOL ≥ 2.5배` + `20일 이동평균선 상향 돌파`",
        "-" * 35,
    ]
    for item in fresh[:5]:
        flag = "🇰🇷" if item["market"] == "KR" else "🇺🇸"
        curr = "원" if item["market"] == "KR" else "$"
        p_str = f"{item['price']:,.0f}" if item["market"] == "KR" else f"{item['price']:.2f}"
        lines.append(
            f"• {flag} **{item['name']} ({item['ticker']})**: `{p_str}{curr}` "
            f"(`{item['change_pct']:+.2f}%`) | RVOL **`{item['rvol']}배`**"
        )
    await _safe_push_message(context.bot, chat_id, "\n".join(lines))


def _check_guardrails_sync() -> list:
    rows = db_get_portfolio("all")
    if not rows:
        return []

    today_str = datetime.now(KST).strftime("%Y-%m-%d")
    alerts = []
    for item in rows:
        mkt = item["market"]
        ticker = item["ticker"]
        name = item["name"]
        sl = item.get("stop_loss")
        tp = item.get("target_price")
        curr_p, live_name, _, _ = _fetch_latest_price_and_guides(mkt, ticker)
        if curr_p is None:
            continue
        if live_name:
            name = live_name

        curr_sym = "원" if mkt == "kr" else "$"
        p_str = f"{curr_p:,.0f}{curr_sym}" if mkt == "kr" else f"${curr_p:,.2f}"

        if sl and curr_p <= sl:
            key = (today_str, ticker, "STOP_LOSS")
            if key not in _ALERTED_GUARDRAILS:
                _ALERTED_GUARDRAILS.add(key)
                sl_str = f"{sl:,.0f}{curr_sym}" if mkt == "kr" else f"${sl:,.2f}"
                alerts.append(
                    f"🚨 **[손절 가드레일 이탈 경보]**\n"
                    f"• 종목: **{name} ({ticker})**\n"
                    f"• 현재가 `{p_str}` ≤ 설정 손절선 `{sl_str}`\n"
                    f"• 비중 축소 또는 손절 대응을 점검하세요."
                )
        elif tp and curr_p >= tp:
            key = (today_str, ticker, "TARGET_HIT")
            if key not in _ALERTED_GUARDRAILS:
                _ALERTED_GUARDRAILS.add(key)
                tp_str = f"{tp:,.0f}{curr_sym}" if mkt == "kr" else f"${tp:,.2f}"
                alerts.append(
                    f"🎯 **[1차 목표가 도달 익절 알림]**\n"
                    f"• 종목: **{name} ({ticker})**\n"
                    f"• 현재가 `{p_str}` ≥ 목표가 `{tp_str}`\n"
                    f"• 분할 익절 또는 트레일링 스탑 상향을 권장합니다."
                )
    return alerts


async def job_portfolio_guardrail(context) -> None:
    chat_id = _get_target_chat_id()
    if not chat_id:
        return
    now_kst = datetime.now(KST)
    if not _is_any_market_active(now_kst):
        return

    alerts = await asyncio.to_thread(_check_guardrails_sync)
    for alert_msg in alerts:
        await _safe_push_message(context.bot, chat_id, alert_msg)


async def job_update_signal_outcomes(context) -> None:
    updated = await asyncio.to_thread(update_pending_signal_outcomes)
    logger.info(f"Signal outcome batch completed: {updated} signals updated.")


def register_scheduled_jobs(app) -> bool:
    """
    Register proactive Alpha Push and Signal Tracking jobs on python-telegram-bot JobQueue.
    Returns True if JobQueue was active and jobs were registered, False otherwise.
    """
    jq = getattr(app, "job_queue", None)
    if jq is None:
        logger.warning("JobQueue is not available (install python-telegram-bot[job-queue]). Proactive scheduler disabled.")
        return False

    # 1. Pre-market Briefings (PTB v20+ days: 0=Sun, 1=Mon..5=Fri, 6=Sat)
    weekdays = (1, 2, 3, 4, 5)
    tue_to_sat = (2, 3, 4, 5, 6)
    jq.run_daily(job_premarket_kr, time=dtime(hour=8, minute=20, tzinfo=KST), days=weekdays, name="premarket_kr")
    jq.run_daily(job_premarket_us, time=dtime(hour=22, minute=50, tzinfo=KST), days=weekdays, name="premarket_us")

    # 2. Intraday Anomaly Scanner (every 30 mins)
    jq.run_repeating(job_intraday_anomaly_scanner, interval=1800, first=120, name="intraday_anomaly_scanner")

    # 3. Portfolio Guardrail Monitor (every 10 mins)
    jq.run_repeating(job_portfolio_guardrail, interval=600, first=60, name="portfolio_guardrail")

    # 4. Daily Signal Outcome Updater (after KR & US close)
    jq.run_daily(job_update_signal_outcomes, time=dtime(hour=16, minute=10, tzinfo=KST), days=weekdays, name="signals_kr_close")
    jq.run_daily(job_update_signal_outcomes, time=dtime(hour=6, minute=30, tzinfo=KST), days=tue_to_sat, name="signals_us_close")

    logger.info("Registered 6 proactive Alpha Push & Signal Backtest jobs on JobQueue.")
    return True
