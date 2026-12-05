"""
Global Economic Calendar & Corporate Earnings D-Day Tracking Module (v2.0).
- Live macroeconomic calendar via public JSON feeds (thisweek / nextweek)
- Dynamic recurring macroeconomic schedule calculation (zero hardcoded years)
- Real-time corporate earnings D-Day tracking via yfinance (supports dict & DataFrame)
"""
import calendar as py_cal
from datetime import datetime, date, timedelta
from typing import Dict, Any, List, Optional
import logging
import requests
import yfinance as yf

from core.watchlist import get_watchlist
from core.cache import market_cache

logger = logging.getLogger(__name__)


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    """Return the n-th occurrence (1-indexed) of weekday (0=Mon..6=Sun) in a given month."""
    first_day = date(year, month, 1)
    offset = (weekday - first_day.weekday()) % 7
    day = 1 + offset + (n - 1) * 7
    last_day = py_cal.monthrange(year, month)[1]
    if day > last_day:
        day -= 7
    return date(year, month, day)


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    """Return the last occurrence of weekday (0=Mon..6=Sun) in a given month."""
    last_day_num = py_cal.monthrange(year, month)[1]
    last_day = date(year, month, last_day_num)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


def _fetch_live_ff_events(today: date) -> List[Dict[str, Any]]:
    """Fetch real-time high-impact USD events from public calendar feed."""
    cached = market_cache.get("ff_live_events")
    if cached is not None:
        return cached

    events: List[Dict[str, Any]] = []
    urls = [
        "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
        "https://nfs.faireconomy.media/ff_calendar_nextweek.json",
    ]
    for url in urls:
        try:
            resp = requests.get(url, timeout=4, headers={"User-Agent": "Mozilla/5.0"})
            if resp.status_code != 200:
                continue
            items = resp.json()
            if not isinstance(items, list):
                continue
            for item in items:
                if item.get("country") not in ("USD", "KRW"):
                    continue
                if item.get("impact") != "High":
                    continue
                raw_dt = str(item.get("date", ""))[:10]
                if len(raw_dt) != 10:
                    continue
                ev_date = datetime.strptime(raw_dt, "%Y-%m-%d").date()
                diff = (ev_date - today).days
                if diff < 0:
                    continue
                title = item.get("title", "Economic Event")
                forecast = item.get("forecast", "")
                prev = item.get("previous", "")
                detail_parts = []
                if forecast:
                    detail_parts.append(f"예상 {forecast}")
                if prev:
                    detail_parts.append(f"이전 {prev}")
                impact_str = " / ".join(detail_parts) if detail_parts else "실시간 주요 거시 지표 발표"

                events.append({
                    "date": raw_dt,
                    "name": f"[{item.get('country')}] {title}",
                    "importance": "⭐⭐⭐⭐" if "FOMC" in title or "CPI" in title or "Non-Farm" in title else "⭐⭐⭐",
                    "impact": impact_str,
                    "days_left": diff,
                    "d_day": "D-Day (오늘!)" if diff == 0 else f"D-{diff}",
                    "source": "live",
                })
        except Exception as e:
            logger.debug(f"Live calendar feed note ({url}): {e}")

    market_cache.set("ff_live_events", events, ttl=1800)
    return events


def _generate_dynamic_macro_schedule(today: date, months_ahead: int = 3) -> List[Dict[str, Any]]:
    """
    Dynamically compute recurring major US/KR macroeconomic calendar dates
    relative to `today` (never relies on hardcoded years).
    """
    events: List[Dict[str, Any]] = []
    # FOMC typical meeting months: Jan, Mar, May, Jun, Jul, Sep, Nov, Dec
    fomc_months = {1, 3, 5, 6, 7, 9, 11, 12}
    # BOK MPC typical meeting months: Jan, Feb, Apr, May, Jul, Aug, Oct, Nov
    bok_months = {1, 2, 4, 5, 7, 8, 10, 11}

    for offset_m in range(months_ahead):
        total_m = (today.month - 1) + offset_m
        yr = today.year + (total_m // 12)
        mo = (total_m % 12) + 1

        candidates = [
            (
                _nth_weekday_of_month(yr, mo, 4, 1),  # 1st Friday
                f"미국 {mo}월 비농업 고용보고서 (NFP)",
                "⭐⭐⭐⭐",
                "고용시장 건전성 및 연준 금리 경로 핵심 변수",
            ),
            (
                _nth_weekday_of_month(yr, mo, 2, 2),  # 2nd Wednesday (typical CPI window)
                f"미국 {mo}월 소비자물가지수 (CPI) 발표 구간",
                "⭐⭐⭐⭐",
                "인플레이션 둔화/반등 여부 점검",
            ),
            (
                _last_weekday_of_month(yr, mo, 4),  # Last Friday
                f"미국 {mo}월 PCE 개인소비지출 물가지수",
                "⭐⭐⭐",
                "연준(Fed) 선호 물가 지표",
            ),
        ]

        if mo in fomc_months:
            candidates.append((
                _nth_weekday_of_month(yr, mo, 2, 3),  # 3rd Wednesday
                f"미국 FOMC 기준금리 결정 ({mo}월 정례회의)",
                "⭐⭐⭐⭐⭐",
                "글로벌 유동성 및 통화정책 가이던스",
            ))

        if mo in bok_months:
            candidates.append((
                _nth_weekday_of_month(yr, mo, 3, 2),  # 2nd Thursday
                f"한국은행 금융통화위원회 ({mo}월 금통위)",
                "⭐⭐⭐⭐",
                "국내 기준금리 및 원/달러 환율 영향",
            ))

        for ev_date, name, imp, impact_desc in candidates:
            diff = (ev_date - today).days
            if diff >= 0:
                events.append({
                    "date": ev_date.strftime("%Y-%m-%d"),
                    "name": name,
                    "importance": imp,
                    "impact": impact_desc,
                    "days_left": diff,
                    "d_day": "D-Day (오늘!)" if diff == 0 else f"D-{diff}",
                    "source": "dynamic",
                })

    return events


def get_upcoming_economic_events(limit: int = 6, today: Optional[date] = None) -> List[Dict[str, Any]]:
    """
    Get upcoming global macroeconomic events combining live calendar feed
    and dynamic recurring schedule, sorted by nearest D-Day.
    """
    ref_today = today or datetime.now().date()
    live_events = _fetch_live_ff_events(ref_today)
    dyn_events = _generate_dynamic_macro_schedule(ref_today, months_ahead=3)

    # Merge and deduplicate closely overlapping events on same date/keyword
    combined = list(live_events)
    live_dates = {(e["date"], e["name"][:10]) for e in live_events}
    for de in dyn_events:
        # Skip dynamic placeholder if live feed already covers the exact same date and type
        overlap = any(
            le["date"] == de["date"] and (
                ("Non-Farm" in le["name"] and "NFP" in de["name"]) or
                ("CPI" in le["name"] and "CPI" in de["name"]) or
                ("PCE" in le["name"] and "PCE" in de["name"]) or
                ("FOMC" in le["name"] and "FOMC" in de["name"])
            )
            for le in live_events
        )
        if not overlap and (de["date"], de["name"][:10]) not in live_dates:
            combined.append(de)

    combined.sort(key=lambda x: (x["days_left"], x["date"]))
    return combined[:limit]


def get_stock_earnings_dday(ticker: str) -> Optional[Dict[str, Any]]:
    """
    Fetch upcoming earnings date & D-Day for a single stock ticker via yfinance.
    Handles both dict (yfinance >= 1.x) and DataFrame calendar structures.
    """
    ticker = (ticker or "").strip().upper()
    if not ticker:
        return None

    cache_key = f"earnings_{ticker}"
    cached = market_cache.get(cache_key)
    if cached is not None:
        return cached if cached else None

    today = datetime.now().date()
    try:
        t = yf.Ticker(ticker)
        cal = t.calendar
        earning_val = None

        if isinstance(cal, dict) and cal:
            raw_ed = cal.get("Earnings Date")
            if isinstance(raw_ed, list) and raw_ed:
                earning_val = raw_ed[0]
            elif raw_ed is not None:
                earning_val = raw_ed
        elif cal is not None and hasattr(cal, "empty") and not cal.empty:
            if "Earnings Date" in cal.index:
                earning_val = cal.loc["Earnings Date"].iloc[0]

        if earning_val is not None:
            if isinstance(earning_val, datetime):
                e_date = earning_val.date()
            elif isinstance(earning_val, date):
                e_date = earning_val
            else:
                e_date = datetime.strptime(str(earning_val)[:10], "%Y-%m-%d").date()

            diff = (e_date - today).days
            if diff >= 0:
                res = {
                    "ticker": ticker,
                    "date": e_date.strftime("%Y-%m-%d"),
                    "days_left": diff,
                    "d_day": "D-Day (오늘!)" if diff == 0 else f"D-{diff}",
                }
                market_cache.set(cache_key, res, ttl=3600)
                return res
    except Exception as e:
        logger.debug(f"Earnings fetch note for {ticker}: {e}")

    market_cache.set(cache_key, {}, ttl=3600)
    return None


def get_watchlist_earnings_schedule() -> List[Dict[str, Any]]:
    """Fetch upcoming earnings report dates for all US stocks in the watchlist."""
    us_watchlist = get_watchlist("us")
    earnings_list = []
    for ticker in us_watchlist:
        info = get_stock_earnings_dday(ticker)
        if info:
            earnings_list.append(info)
    earnings_list.sort(key=lambda x: x["days_left"])
    return earnings_list


def format_economic_calendar_report() -> str:
    """Format upcoming economic events and earnings calendar into a Telegram Markdown report."""
    now_str = datetime.now().strftime("%Y-%m-%d")
    lines = [
        "📅 **[글로벌 주요 경제 일정 & 실적 캘린더]**",
        f"🕒 기준일자: `{now_str}`",
        "=" * 35,
    ]

    events = get_upcoming_economic_events(limit=6)
    lines.append("\n🌐 **주요 거시경제 지표 및 중앙은행 발표 일정**")
    lines.append("-" * 35)
    if events:
        for ev in events:
            badge = "🔴 실시간" if ev.get("source") == "live" else "🗓️ 예정"
            lines.append(
                f"• 🚨 **[{ev['d_day']}]** `{ev['date']}` ({badge})\n"
                f"  **{ev['name']}** {ev['importance']}\n"
                f"  └ 💬 *{ev['impact']}*"
            )
    else:
        lines.append("• 예정된 주요 경제 일정이 없습니다.")

    lines.append("\n\n📊 **내 관심종목 차기 실적(어닝) 발표 D-Day**")
    lines.append("-" * 35)
    earnings = get_watchlist_earnings_schedule()
    if earnings:
        for e in earnings:
            lines.append(
                f"• 🔔 **[{e['d_day']}]** `{e['date']}` : 🇺🇸 **{e['ticker']}** 실적 발표 예정"
            )
    else:
        lines.append("• 관심종목 중 확인된 차기 실적 발표 일정이 없습니다.")
        lines.append("• `/add <티커>`로 미국 종목을 등록해두면 어닝 디데이를 자동 추적합니다!")

    return "\n".join(lines)
