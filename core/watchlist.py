"""
Watchlist management module backed by SQLite (WAL mode).
Provides unified, bug-free add/remove/list/format operations for US and KR stocks.
"""
import logging
from typing import Dict, List, Tuple, Optional

from core.database import (
    db_get_watchlist,
    db_add_watchlist,
    db_remove_watchlist,
)

logger = logging.getLogger(__name__)


def load_watchlist() -> Dict[str, List[str]]:
    """Load watchlist from SQLite grouped by market ('us', 'kr')."""
    rows = db_get_watchlist("all")
    data: Dict[str, List[str]] = {"us": [], "kr": []}
    for r in rows:
        mkt = r["market"]
        if mkt in data:
            data[mkt].append(r["ticker"])
    return data


def get_watchlist(market: str = "all") -> List[str]:
    """Get list of ticker symbols for given market ('us', 'kr', or 'all')."""
    rows = db_get_watchlist(market)
    return [r["ticker"] for r in rows]


def add_to_watchlist(query: str, market: Optional[str] = None) -> Tuple[bool, str]:
    """
    Add stock to watchlist in SQLite. Automatically detects market if not specified.

    Args:
        query: Company name or stock ticker (e.g., 'AAPL', '삼성전자', '005930').
        market: Optional explicit market ('us' or 'kr').

    Returns:
        Tuple[bool, str]: (success, message)
    """
    from kr_bot.fetcher import find_kr_ticker_code, get_kr_stock_data
    from us_bot.fetcher import get_us_stock_data

    clean_query = (query or "").strip()
    if not clean_query:
        return False, "⚠️ 추가할 종목명을 입력해주세요."

    existing_us = set(get_watchlist("us"))
    existing_kr = set(get_watchlist("kr"))

    # Determine market automatically if omitted
    target_market = market.lower() if market else None
    if target_market not in ("kr", "us"):
        from core.router import route_stock_query
        routed_mkt, _ = route_stock_query(clean_query)
        target_market = "kr" if routed_mkt == "KR" else "us"

    # 1. Try KRX route
    if target_market == "kr":
        kr_code = find_kr_ticker_code(clean_query)
        if kr_code:
            if kr_code in existing_kr:
                return False, f"ℹ️ **국내 종목({kr_code})**은 이미 관심종목에 등록되어 있습니다."
            _, val = get_kr_stock_data(kr_code, days=30)
            name = val.get("name", kr_code)
            db_add_watchlist("kr", kr_code, name)
            return True, f"✅ 국내 관심종목에 **{name} ({kr_code})**을(를) 추가했습니다!"
        elif market == "kr":
            return False, f"❌ **'{clean_query}'** 국내 종목을 찾을 수 없습니다."

    # 2. Try US route
    us_ticker = clean_query.upper()
    if us_ticker in existing_us:
        return False, f"ℹ️ **미국 종목({us_ticker})**은 이미 관심종목에 등록되어 있습니다."

    df, val = get_us_stock_data(us_ticker, period="1mo")
    if df is not None and not df.empty:
        name = val.get("name", us_ticker)
        db_add_watchlist("us", us_ticker, name)
        return True, f"✅ 미국 관심종목에 **{name} ({us_ticker})**을(를) 추가했습니다!"

    # Fallback: check KRX if market wasn't explicitly US
    if market is None:
        kr_code = find_kr_ticker_code(clean_query)
        if kr_code:
            if kr_code in existing_kr:
                return False, f"ℹ️ **국내 종목({kr_code})**은 이미 관심종목에 등록되어 있습니다."
            _, val = get_kr_stock_data(kr_code, days=30)
            name = val.get("name", kr_code)
            db_add_watchlist("kr", kr_code, name)
            return True, f"✅ 국내 관심종목에 **{name} ({kr_code})**을(를) 추가했습니다!"

    return False, f"❌ **'{clean_query}'** 종목을 찾을 수 없습니다. (종목코드 또는 영문 티커를 확인해주세요.)"


def remove_from_watchlist(query: str, market: Optional[str] = None) -> Tuple[bool, str]:
    """
    Remove stock from watchlist in SQLite.

    Returns:
        Tuple[bool, str]: (success, message)
    """
    from kr_bot.fetcher import find_kr_ticker_code

    clean_query = (query or "").strip()
    if not clean_query:
        return False, "⚠️ 삭제할 종목명을 입력해주세요."

    # Check KRX first if not forced to US
    if market != "us":
        kr_code = find_kr_ticker_code(clean_query)
        if kr_code and db_remove_watchlist("kr", kr_code):
            return True, f"🗑️ 국내 관심종목에서 **{clean_query} ({kr_code})**을(를) 삭제했습니다."

    # Check US
    us_ticker = clean_query.upper()
    if db_remove_watchlist("us", us_ticker):
        return True, f"🗑️ 미국 관심종목에서 **{us_ticker}**을(를) 삭제했습니다."

    # Direct match on KR ticker/name if find_kr_ticker_code missed
    if db_remove_watchlist("kr", clean_query):
        return True, f"🗑️ 국내 관심종목에서 **{clean_query}**을(를) 삭제했습니다."

    return False, f"⚠️ 관심종목 목록에서 **'{clean_query}'**을(를) 찾을 수 없습니다."


def format_watchlist_summary(
    us_stocks: Optional[List[str]] = None,
    kr_stocks: Optional[List[str]] = None
) -> str:
    """
    Format current watchlist into Markdown string.
    Accepts optional lists for backward compatibility or reads directly from SQLite.
    """
    rows = db_get_watchlist("all")
    kr_name_map = {r["ticker"]: r["name"] for r in rows if r["market"] == "kr"}

    if us_stocks is None:
        us_stocks = [r["ticker"] for r in rows if r["market"] == "us"]
    if kr_stocks is None:
        kr_stocks = [r["ticker"] for r in rows if r["market"] == "kr"]

    lines = ["⭐ **[내 등록 관심종목 목록]**", "-" * 35]

    lines.append("🇺🇸 **미국 주식**:")
    if us_stocks:
        lines.append("• " + ", ".join([f"`{s}`" for s in us_stocks]))
    else:
        lines.append("• 등록된 종목이 없습니다.")

    lines.append("\n🇰🇷 **국내 주식**:")
    if kr_stocks:
        kr_items = []
        for code in kr_stocks:
            name = kr_name_map.get(code, code)
            if name == code:
                try:
                    from kr_bot.fetcher import load_krx_master_mapping, _KRX_CODE_TO_NAME
                    load_krx_master_mapping()
                    name = _KRX_CODE_TO_NAME.get(code, code)
                except Exception:
                    pass
            kr_items.append(f"{name}(`{code}`)")
        lines.append("• " + ", ".join(kr_items))
    else:
        lines.append("• 등록된 종목이 없습니다.")

    lines.append("\n" + "-" * 35)
    lines.append("💡 **관리 팁**:")
    lines.append("• 추가: `/add <종목명/티커>` (예: `/add MSFT`, `/add 카카오`)")
    lines.append("• 삭제: `/del <종목명/티커>` (예: `/del TSLA`, `/del 삼성전자`)")

    return "\n".join(lines)
