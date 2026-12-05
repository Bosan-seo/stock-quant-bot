"""
Interactive Telegram Stock Quant Analysis Bot (Production Stable Version).
Features:
  - Smart Query Routing (Zero-collision US/KRX stock lookup)
  - 3-Strategy Quant Screener (SMA20 Breakout, Oversold Rebound, Value)
  - Macro & Earnings D-Day Calendar
  - Gemini AI 3-Line Comprehensive Quant Diagnosis
  - Resilient Message Delivery (Auto-chunking >3800 chars & Markdown parse-error fallback)
"""
import os
import sys
import logging
import asyncio
from datetime import datetime
from typing import List, Optional, Tuple
import io

# Ensure standard output streams support UTF-8 on Windows
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from dotenv import load_dotenv
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

from core.macro import get_macro_indicators, format_macro_summary, get_single_macro_indicator
from core.market_indices import get_us_market_indices, get_kr_market_indices, format_indices_summary
from core.news_fetcher import get_us_market_news, get_kr_market_news, format_news_summary
from core.ai_analyzer import generate_market_opinion
from core.watchlist import get_watchlist, add_to_watchlist, remove_from_watchlist, format_watchlist_summary
from core.router import route_stock_query
from core.screener import run_quant_screener, format_screener_report
from core.calendar import format_economic_calendar_report
from us_bot.main import analyze_us_stock, analyze_us_stock_with_chart, DEFAULT_WATCHLIST as US_DEFAULT_WATCHLIST
from kr_bot.main import analyze_kr_stock, analyze_kr_stock_with_chart, DEFAULT_KR_WATCHLIST
from kr_bot.fetcher import find_kr_ticker_code
from core.user_config import (
    get_current_style, set_current_style, get_style_name,
    STYLE_STANDARD, STYLE_CONSERVATIVE, STYLE_MOMENTUM, STYLE_MACRO
)
from core.portfolio import (
    buy_portfolio_position,
    sell_portfolio_position,
    format_portfolio_report,
    format_signal_stats_report,
)
from core.scheduler import register_scheduled_jobs
from core.rag_engine import (
    ingest_document_bytes,
    rebuild_trading_playbook,
    answer_knowledge_question,
    format_knowledge_docs_summary,
)
from core.database import import_knowledge_seed_bytes

# Configure logging
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
for logger_name in ["pykrx", "yfinance", "urllib3", "httpx", "httpcore"]:
    logging.getLogger(logger_name).setLevel(logging.ERROR)

logger = logging.getLogger("InteractiveBot")


def get_main_menu_keyboard() -> InlineKeyboardMarkup:
    """Return streamlined inline keyboard buttons for main actions (Plan B: 5 Buttons)."""
    keyboard = [
        [
            InlineKeyboardButton("🇺🇸 미국 증시 브리핑", callback_data="btn_us"),
            InlineKeyboardButton("🇰🇷 국내 증시 브리핑", callback_data="btn_kr"),
        ],
        [
            InlineKeyboardButton("🎯 퀀트 유망주 발굴", callback_data="btn_screener"),
            InlineKeyboardButton("📅 경제 일정 & D-Day", callback_data="btn_calendar"),
        ],
        [
            InlineKeyboardButton("⚙️ AI 진단 스타일 설정", callback_data="btn_style_menu"),
        ]
    ]
    return InlineKeyboardMarkup(keyboard)


def get_style_selection_keyboard() -> InlineKeyboardMarkup:
    """Return inline keyboard buttons for selecting AI diagnosis style."""
    current = get_current_style()
    
    def check(s: str) -> str:
        return " (선택됨 ✅)" if s == current else ""

    keyboard = [
        [InlineKeyboardButton(f"⚖️ 스탠다드 (균형 퀀트){check(STYLE_STANDARD)}", callback_data="set_style_STANDARD")],
        [InlineKeyboardButton(f"🛡️ 보수적 가치/배당 (리스크 관리){check(STYLE_CONSERVATIVE)}", callback_data="set_style_CONSERVATIVE")],
        [InlineKeyboardButton(f"🚀 공격적 모멘텀 (돌파/추세){check(STYLE_MOMENTUM)}", callback_data="set_style_MOMENTUM")],
        [InlineKeyboardButton(f"🧠 매크로/스토리 (시황·거시 연계){check(STYLE_MACRO)}", callback_data="set_style_MACRO")],
        [InlineKeyboardButton("🔙 메인 메뉴로 돌아가기", callback_data="btn_menu_back")]
    ]
    return InlineKeyboardMarkup(keyboard)



def split_text_into_chunks(text: str, max_chars: int = 3800) -> List[str]:
    """Split long text into clean chunks at line breaks to avoid Telegram 4096-char truncation."""
    if len(text) <= max_chars:
        return [text]

    chunks = []
    current_chunk = []
    current_length = 0

    lines = text.split("\n")
    for line in lines:
        if current_length + len(line) + 1 > max_chars and current_chunk:
            chunks.append("\n".join(current_chunk))
            current_chunk = [line]
            current_length = len(line)
        else:
            current_chunk.append(line)
            current_length += len(line) + 1

    if current_chunk:
        chunks.append("\n".join(current_chunk))

    return chunks


async def safe_send_or_edit(
    target_msg,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    status_msg = None
) -> None:
    """
    Safely send or edit Telegram messages with:
      1. Automatic chunking for long messages (>3800 chars)
      2. Markdown parse error fallback to plain text (never cut off or drop)
    """
    chunks = split_text_into_chunks(text, max_chars=3800)

    for idx, chunk in enumerate(chunks):
        is_last = (idx == len(chunks) - 1)
        markup = reply_markup if is_last else None

        # Try editing first status message if provided
        if idx == 0 and status_msg:
            try:
                await status_msg.edit_text(chunk, reply_markup=markup, parse_mode="Markdown")
                continue
            except Exception as e:
                logger.debug(f"Markdown edit failed ({e}), retrying as plain text...")
                try:
                    await status_msg.edit_text(chunk, reply_markup=markup, parse_mode=None)
                    continue
                except Exception as e2:
                    logger.debug(f"Plain text edit failed ({e2}), falling back to new reply.")

        # Send as new message
        try:
            await target_msg.reply_text(chunk, reply_markup=markup, parse_mode="Markdown")
        except Exception as e:
            logger.debug(f"Markdown send failed ({e}), falling back to plain text...")
            try:
                await target_msg.reply_text(chunk, reply_markup=markup, parse_mode=None)
            except Exception as e_final:
                logger.error(f"Failed to send message chunk: {e_final}")


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send welcome message with interactive inline buttons."""
    user_name = update.effective_user.first_name if update.effective_user else "투자자"
    welcome_text = (
        f"👋 안녕하세요, **{user_name}**님!\n"
        f"실시간 주식 분석 & 퀀트 브리핑 봇입니다.\n\n"
        f"원하시는 메뉴를 아래 버튼에서 선택하시거나,\n"
        f"궁금한 **종목명**(예: `삼성전자`, `TSLA`, `카카오`, `NVDA`, `리노공업`)을 채팅창에 바로 입력해 보세요!"
    )
    if update.message:
        await safe_send_or_edit(update.message, welcome_text, get_main_menu_keyboard())


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send help message."""
    help_text = (
        "📖 **[주식 분석 봇 종합 가이드]**\n\n"
        "1️⃣ **원터치 메뉴 버튼**\n"
        "• `🇺🇸 미국장 요약` / `🇰🇷 국내장 요약` : 관심종목 퀀트 데일리 브리핑\n"
        "• `🎯 퀀트 유망주 발굴` : 20일선 돌파 & 낙폭과대 반등주 Top 5 스크리너\n"
        "• `📅 경제 일정 & 실적 D-Day` : FOMC, CPI 및 관심종목 어닝 디데이\n"
        "• `📊 매크로 & 환율` : VIX, 금리, 유가, 원달러, 엔원 환율\n\n"
        "2️⃣ **실시간 종목 즉시 분석 (AI 퀀트 총평)**\n"
        "• 채팅창에 종목명이나 티커를 그냥 입력하시면 3줄 AI 진단과 함께 리포트가 전송됩니다!\n"
        "  - 미국 주식: `AAPL`, `TSLA`, `NVDA`, `MSFT`, `ON`, `OPEN` 등\n"
        "  - 국내 주식: `삼성전자`, `SK하이닉스`, `005930`, `리노공업`, `SB성보` 등\n\n"
        "3️⃣ **AI 진단 스타일 설정 (`/style` 또는 버튼)**\n"
        "• `스탠다드` : 기술적 지표 & 밸류에이션의 균형 잡힌 객관적 진단\n"
        "• `보수적 가치/배당` : 원금 보존 및 하방 리스크/고평가 경고 중심\n"
        "• `공격적 모멘텀` : 20일선 돌파 및 단기 추세/돌파 매매 중심\n"
        "• `매크로/스토리` : 금리·환율 거시 환경 및 섹터 수급 순환매 연계\n\n"
        "4️⃣ **관심종목 & 포트폴리오 관리**\n"
        "• `/add <종목>` / `/del <종목>` / `/list` : 관심종목 관리\n"
        "• `/buy <종목> <매수단가> <수량>` : 보유 종목 매수 등록 (자동 손절·목표선 설정)\n"
        "• `/sell <종목>` : 보유 종목 매도(삭제)\n"
        "• `/portfolio` : 실시간 평가손익 및 가드레일 괴리율 조회\n"
        "• `/stats` : 추천 시그널 T+5 / T+20 백테스트 승률 통계\n\n"
        "5️⃣ **단축 명령어 & 내 자료 RAG 지식 베이스**\n"
        "• `/docs` : 학습된 내 금융자료(.mhtml/.pdf/.md/.txt) 및 플레이북 보기\n"
        "• `/ask <질문>` : 학습 자료 기반 Q&A (예: `/ask 빗각의 절대원칙이 뭐야?`)\n"
        "• 채팅창에 파일(`.mhtml`, `.pdf`, `.md`, `.txt`, `.zip`)을 직접 보내면 즉시 추가 학습!\n"
        "• `/menu` / `/style` / `/screen` / `/calendar`"
    )
    if update.message:
        await safe_send_or_edit(update.message, help_text, get_main_menu_keyboard())


async def watchlist_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show current watchlist."""
    summary = await asyncio.to_thread(format_watchlist_summary)
    target = update.message or (update.callback_query.message if update.callback_query else None)
    if target:
        await safe_send_or_edit(target, summary, get_main_menu_keyboard())


async def style_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show or change AI diagnosis style."""
    current = get_current_style()
    cur_name = get_style_name(current)
    style_desc = (
        f"⚙️ **[AI 퀀트 진단 스타일 설정]**\n\n"
        f"현재 적용된 스타일: **{cur_name}**\n\n"
        f"투자 성향에 맞춰 원하는 스타일을 선택하세요:\n"
        f"• ⚖️ **스탠다드**: 기술적 지표와 밸류에이션의 균형 잡힌 객관적 진단\n"
        f"• 🛡️ **보수적 가치/배당**: 원금 보존 및 하방 리스크/고평가 경고 중심\n"
        f"• 🚀 **공격적 모멘텀**: 20일선 돌파, MACD, 단기 추세/돌파 매매 중심\n"
        f"• 🧠 **매크로/스토리**: 금리·환율 거시 환경과 섹터 수급 순환매 연계\n\n"
        f"👇 **원하는 스타일 버튼을 터치하여 즉시 변경하세요:**"
    )
    target = update.message or (update.callback_query.message if update.callback_query else None)
    if target:
        await safe_send_or_edit(target, style_desc, get_style_selection_keyboard())


async def add_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /add <ticker/name> command."""
    if not update.message:
        return
    if not context.args:
        await safe_send_or_edit(
            update.message,
            "⚠️ 추가할 종목명 또는 티커를 입력해주세요.\n예시:\n• 미국 주식: `/add TSLA`\n• 국내 주식: `/add 카카오` 또는 `/add 005930`",
            get_main_menu_keyboard()
        )
        return

    query = " ".join(context.args).strip()
    market, target = route_stock_query(query)

    if market == "KR":
        kr_code = find_kr_ticker_code(target)
        target_code = kr_code if kr_code else target
        success, msg = await asyncio.to_thread(add_to_watchlist, target_code, "kr")
    else:
        success, msg = await asyncio.to_thread(add_to_watchlist, target.upper(), "us")

    reply_text = msg
    if success:
        summary = await asyncio.to_thread(format_watchlist_summary)
        reply_text += f"\n\n{summary}"

    await safe_send_or_edit(update.message, reply_text, get_main_menu_keyboard())


async def del_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /del <ticker/name> command."""
    if not update.message:
        return
    if not context.args:
        await safe_send_or_edit(
            update.message,
            "⚠️ 삭제할 종목명 또는 티커를 입력해주세요.\n예시: `/del TSLA` 또는 `/del 삼성전자`",
            get_main_menu_keyboard()
        )
        return

    query = " ".join(context.args)
    success, msg = await asyncio.to_thread(remove_from_watchlist, query)
    reply_text = msg
    if success:
        summary = await asyncio.to_thread(format_watchlist_summary)
        reply_text += f"\n\n{summary}"

    await safe_send_or_edit(update.message, reply_text, get_main_menu_keyboard())


def _build_us_market_report_sync() -> str:
    """Synchronous builder for full US market report (executed in worker thread)."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report_header = f"🗽 **[미국 증시 데일리 분석 리포트]**\n📅 기준시각: `{now_str}`"

    indices_data = get_us_market_indices()
    indices_summary = format_indices_summary(indices_data, title="미국 3대 시장 지수 현황")

    news_items = get_us_market_news(limit=3)
    news_summary = format_news_summary(news_items, title="오늘의 미국 증시 핵심 뉴스")

    macro_context = get_macro_indicators()
    market_ai_opinion = generate_market_opinion("US", indices_data, news_items, macro_context=macro_context)

    watchlist = get_watchlist("us")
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

    return f"{report_header}\n\n{indices_summary}\n\n{news_summary}\n\n{market_ai_opinion}\n\n{stocks_section}"


def _build_kr_market_report_sync() -> str:
    """Synchronous builder for full KRX market report (executed in worker thread)."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report_header = f"🏯 **[국내 증시(KRX) 데일리 분석 리포트]**\n📅 기준시각: `{now_str}`"

    indices_data = get_kr_market_indices()
    indices_summary = format_indices_summary(indices_data, title="국내 대표 시장 지수 현황")

    news_items = get_kr_market_news(limit=3)
    news_summary = format_news_summary(news_items, title="오늘의 국내 증시 핵심 뉴스")

    macro_context = get_macro_indicators()
    market_ai_opinion = generate_market_opinion("KR", indices_data, news_items, macro_context=macro_context)

    watchlist = get_watchlist("kr")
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

    return f"{report_header}\n\n{indices_summary}\n\n{news_summary}\n\n{market_ai_opinion}\n\n{stocks_section}"


async def _send_stock_analysis_response(
    target_msg,
    report_text: str,
    chart_buf: Optional[io.BytesIO],
    status_msg=None,
) -> None:
    """Send optional chart image followed by Markdown report safely."""
    if chart_buf is not None:
        try:
            if status_msg:
                try:
                    await status_msg.delete()
                except Exception:
                    pass
                status_msg = None
            await target_msg.reply_photo(photo=chart_buf)
        except Exception as e:
            logger.warning(f"Failed to send chart photo: {e}")
        finally:
            try:
                chart_buf.close()
            except Exception:
                pass

    await safe_send_or_edit(target_msg, report_text, get_main_menu_keyboard(), status_msg=status_msg)


async def us_report_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Generate and send US market report or analyze specific US stock if args provided."""
    target_message = update.message or (update.callback_query.message if update.callback_query else None)
    if not target_message:
        return

    if context.args:
        query_str = " ".join(context.args).strip().upper()
        status_msg = await target_message.reply_text(f"⏳ **{query_str}** (미국장) 차트 및 AI 정밀 분석 중...")
        report, chart_buf = await asyncio.to_thread(analyze_us_stock_with_chart, query_str, True)
        await _send_stock_analysis_response(
            target_message,
            f"🔍 **[미국 종목 실시간 퀀트 분석]**\n\n{report}",
            chart_buf,
            status_msg=status_msg,
        )
        return

    status_msg = await target_message.reply_text("⏳ 미국 증시 지수, 뉴스 및 AI 종합 시황을 분석 중입니다...")
    full_report = await asyncio.to_thread(_build_us_market_report_sync)
    await safe_send_or_edit(target_message, full_report, get_main_menu_keyboard(), status_msg=status_msg)


async def kr_report_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Generate and send KRX market report or analyze specific KR stock if args provided."""
    target_message = update.message or (update.callback_query.message if update.callback_query else None)
    if not target_message:
        return

    if context.args:
        query_str = " ".join(context.args).strip()
        kr_code = await asyncio.to_thread(find_kr_ticker_code, query_str)
        if not kr_code:
            await safe_send_or_edit(
                target_message,
                f"❌ **'{query_str}'** 국내 종목을 찾을 수 없습니다.\n종목명 또는 6자리 코드를 입력해주세요.",
                get_main_menu_keyboard()
            )
            return

        status_msg = await target_message.reply_text(f"⏳ **{query_str}** (국내장) 차트 및 AI 정밀 분석 중...")
        report, chart_buf = await asyncio.to_thread(analyze_kr_stock_with_chart, kr_code, True)
        await _send_stock_analysis_response(
            target_message,
            f"🔍 **[국내 종목 실시간 퀀트 분석]**\n\n{report}",
            chart_buf,
            status_msg=status_msg,
        )
        return

    status_msg = await target_message.reply_text("⏳ 국내 증시(KRX) 지수, 뉴스 및 AI 종합 시황을 분석 중입니다...")
    full_report = await asyncio.to_thread(_build_kr_market_report_sync)
    await safe_send_or_edit(target_message, full_report, get_main_menu_keyboard(), status_msg=status_msg)


def _build_macro_report_sync() -> str:
    macro_data = get_macro_indicators()
    macro_summary = format_macro_summary(macro_data)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return f"🌐 **[글로벌 매크로 & 원자재 지표]**\n📅 기준시각: `{now_str}`\n\n{macro_summary}"


async def macro_report_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Generate and send macro indicators summary asynchronously."""
    target_message = update.message or (update.callback_query.message if update.callback_query else None)
    if target_message:
        status_msg = await target_message.reply_text("⏳ 글로벌 매크로 지표를 수집 중입니다...")
        report = await asyncio.to_thread(_build_macro_report_sync)
        await safe_send_or_edit(target_message, report, get_main_menu_keyboard(), status_msg=status_msg)


def _build_screener_report_sync() -> str:
    screen_data = run_quant_screener()
    return format_screener_report(screen_data)


async def screener_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Run multi-strategy quant screener asynchronously."""
    target_message = update.message or (update.callback_query.message if update.callback_query else None)
    if target_message:
        status_msg = await target_message.reply_text("⏳ 퀀트 스크리너가 국내/미국 대표 종목을 분석 중입니다 (약 3~5초 소요)...")
        report = await asyncio.to_thread(_build_screener_report_sync)
        await safe_send_or_edit(target_message, report, get_main_menu_keyboard(), status_msg=status_msg)


async def calendar_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send economic calendar and earnings D-Day report asynchronously."""
    target_message = update.message or (update.callback_query.message if update.callback_query else None)
    if target_message:
        status_msg = await target_message.reply_text("⏳ 글로벌 경제 일정 및 실적 일정을 조회 중입니다...")
        report = await asyncio.to_thread(format_economic_calendar_report)
        await safe_send_or_edit(target_message, report, get_main_menu_keyboard(), status_msg=status_msg)


async def button_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline button clicks."""
    query = update.callback_query
    await query.answer()

    data = query.data
    if data == "btn_us":
        await us_report_handler(update, context)
    elif data == "btn_kr":
        await kr_report_handler(update, context)
    elif data == "btn_screener":
        await screener_command_handler(update, context)
    elif data == "btn_calendar":
        await calendar_command_handler(update, context)
    elif data == "btn_macro":
        await macro_report_handler(update, context)
    elif data == "btn_watchlist":
        await watchlist_command_handler(update, context)
    elif data == "btn_style_menu":
        current = get_current_style()
        cur_name = get_style_name(current)
        style_desc = (
            f"⚙️ **[AI 퀀트 진단 스타일 설정]**\n\n"
            f"현재 적용된 스타일: **{cur_name}**\n\n"
            f"투자 성향에 맞춰 원하는 스타일을 선택하세요:\n"
            f"• ⚖️ **스탠다드**: 기술적 지표와 밸류에이션의 균형 잡힌 객관적 진단\n"
            f"• 🛡️ **보수적 가치/배당**: 원금 보존 및 하방 리스크/고평가 경고 중심\n"
            f"• 🚀 **공격적 모멘텀**: 20일선 돌파, MACD, 단기 추세/돌파 매매 중심\n"
            f"• 🧠 **매크로/스토리**: 금리·환율 거시 환경과 섹터 수급 순환매 연계\n\n"
            f"👇 **원하는 스타일 버튼을 터치하여 즉시 변경하세요:**"
        )
        if query.message:
            await safe_send_or_edit(query.message, style_desc, get_style_selection_keyboard())

    elif data.startswith("set_style_"):
        new_style = data.replace("set_style_", "").strip()
        set_current_style(new_style)
        updated_name = get_style_name(new_style)
        msg_text = (
            f"✅ **AI 진단 스타일이 성공적으로 변경되었습니다!**\n\n"
            f"🎯 변경된 스타일: **{updated_name}**\n\n"
            f"앞으로의 모든 종목 분석 및 미국/국내 시황 리포트에 이 성향이 정밀 반영됩니다."
        )
        if query.message:
            await safe_send_or_edit(query.message, msg_text, get_style_selection_keyboard())

    elif data == "btn_menu_back":
        if query.message:
            await safe_send_or_edit(
                query.message,
                "👋 메인 메뉴입니다. 원하시는 작업을 선택해주세요:",
                get_main_menu_keyboard()
            )

    elif data == "btn_help":
        help_text = (
            "💡 **[종목 조회 및 관리 팁]**\n\n"
            "1️⃣ **종목 바로 분석 (AI 퀀트 진단 포함)**\n"
            "채팅창에 원하는 종목을 바로 입력해보세요:\n"
            "• **국내장**: `삼성전자`, `005930`, `리노공업`, `카카오`, `SK하이닉스`\n"
            "• **미국장**: `TSLA`, `AAPL`, `NVDA`, `MSFT`, `ON`, `OPEN`\n\n"
            "2️⃣ **핵심 기능 바로가기**\n"
            "• `🎯 퀀트 유망주 발굴` : 20일선 돌파 & 낙폭과대 반등 유망주 Top 5\n"
            "• `📅 경제 일정 & 실적 D-Day` : FOMC, CPI 및 관심종목 어닝 디데이\n\n"
            "3️⃣ **관심종목 추가/삭제**\n"
            "• 추가: `/add MSFT` 또는 `/add 카카오`\n"
            "• 삭제: `/del TSLA` 또는 `/del 삼성전자`\n"
            "• 목록: `/list`"
        )
        if query.message:
            await safe_send_or_edit(query.message, help_text, get_main_menu_keyboard())


def process_stock_query_with_chart(query_text: str) -> Tuple[str, Optional[io.BytesIO]]:
    """
    Intelligently route and analyze stock query using Smart Classifier,
    returning both the Markdown report and an in-memory chart card.
    """
    clean_text = query_text.strip()
    if not clean_text:
        return "⚠️ 검색할 종목명이나 티커를 입력해주세요.", None

    market, target = route_stock_query(clean_text)

    if market == "US":
        report, chart_buf = analyze_us_stock_with_chart(target, with_chart=True)
        if "데이터 수집 불가" not in report:
            return f"🔍 **[미국 종목 실시간 퀀트 분석]**\n\n{report}", chart_buf
        kr_code = find_kr_ticker_code(clean_text)
        if kr_code:
            kr_report, kr_chart = analyze_kr_stock_with_chart(kr_code, with_chart=True)
            return f"🔍 **[국내 종목 실시간 퀀트 분석]**\n\n{kr_report}", kr_chart

    elif market == "KR":
        kr_code = find_kr_ticker_code(target)
        if kr_code:
            report, chart_buf = analyze_kr_stock_with_chart(kr_code, with_chart=True)
            return f"🔍 **[국내 종목 실시간 퀀트 분석]**\n\n{report}", chart_buf
        us_report, us_chart = analyze_us_stock_with_chart(clean_text.upper(), with_chart=True)
        if "데이터 수집 불가" not in us_report:
            return f"🔍 **[미국 종목 실시간 퀀트 분석]**\n\n{us_report}", us_chart

    return (
        f"❌ **'{clean_text}' 종목을 찾을 수 없습니다.**\n\n"
        f"• **미국 티커 예시**: `AAPL`, `TSLA`, `ON`, `AI`, `OPEN`\n"
        f"• **국내 종목 예시**: `삼성전자`, `리노공업`, `SB성보`, `005930`\n"
        f"• **명시적 검색**: `/us ON` 또는 `/kr 성보`"
    ), None


def process_stock_query(query_text: str) -> str:
    """Text-only stock query helper (used by webhook server)."""
    clean_text = query_text.strip()
    if not clean_text:
        return "⚠️ 검색할 종목명이나 티커를 입력해주세요."

    market, target = route_stock_query(clean_text)
    if market == "US":
        report = analyze_us_stock(target)
        if "데이터 수집 불가" not in report:
            return f"🔍 **[미국 종목 실시간 퀀트 분석]**\n\n{report}"
        kr_code = find_kr_ticker_code(clean_text)
        if kr_code:
            kr_report = analyze_kr_stock(kr_code)
            return f"🔍 **[국내 종목 실시간 퀀트 분석]**\n\n{kr_report}"
    elif market == "KR":
        kr_code = find_kr_ticker_code(target)
        if kr_code:
            report = analyze_kr_stock(kr_code)
            return f"🔍 **[국내 종목 실시간 퀀트 분석]**\n\n{report}"
        us_report = analyze_us_stock(clean_text.upper())
        if "데이터 수집 불가" not in us_report:
            return f"🔍 **[미국 종목 실시간 퀀트 분석]**\n\n{us_report}"

    return (
        f"❌ **'{clean_text}' 종목을 찾을 수 없습니다.**\n\n"
        f"• **미국 티커 예시**: `AAPL`, `TSLA`, `ON`, `AI`, `OPEN`\n"
        f"• **국내 종목 예시**: `삼성전자`, `리노공업`, `SB성보`, `005930`\n"
        f"• **명시적 검색**: `/us ON` 또는 `/kr 성보`"
    )


async def buy_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /buy <ticker/name> <price> <quantity>."""
    if not update.message:
        return
    if not context.args or len(context.args) < 3:
        await safe_send_or_edit(
            update.message,
            "⚠️ 사용법: `/buy <종목명/티커> <매수단가> <수량>`\n예시:\n• `/buy 삼성전자 72000 10`\n• `/buy NVDA 135.5 5`",
            get_main_menu_keyboard(),
        )
        return

    try:
        qty = float(context.args[-1].replace(",", ""))
        avg_p = float(context.args[-2].replace(",", ""))
        query_str = " ".join(context.args[:-2]).strip()
    except ValueError:
        await safe_send_or_edit(
            update.message,
            "⚠️ 매수단가와 수량은 숫자로 입력해주세요.\n예시: `/buy AAPL 220.5 3`",
            get_main_menu_keyboard(),
        )
        return

    status_msg = await update.message.reply_text(f"⏳ **{query_str}** 포트폴리오 등록 및 ATR 가드레일 계산 중...")
    _, msg = await asyncio.to_thread(buy_portfolio_position, query_str, avg_p, qty)
    await safe_send_or_edit(update.message, msg, get_main_menu_keyboard(), status_msg=status_msg)


async def sell_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /sell <ticker/name>."""
    if not update.message:
        return
    if not context.args:
        await safe_send_or_edit(
            update.message,
            "⚠️ 매도(삭제)할 종목명 또는 티커를 입력해주세요.\n예시: `/sell TSLA` 또는 `/sell 삼성전자`",
            get_main_menu_keyboard(),
        )
        return

    query_str = " ".join(context.args).strip()
    _, msg = await asyncio.to_thread(sell_portfolio_position, query_str)
    await safe_send_or_edit(update.message, msg, get_main_menu_keyboard())


async def portfolio_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /portfolio command asynchronously."""
    target_message = update.message or (update.callback_query.message if update.callback_query else None)
    if not target_message:
        return
    status_msg = await target_message.reply_text("⏳ 보유 포트폴리오 실시간 평가손익 및 가드레일을 계산 중입니다...")
    report = await asyncio.to_thread(format_portfolio_report)
    await safe_send_or_edit(target_message, report, get_main_menu_keyboard(), status_msg=status_msg)


async def stats_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /stats command asynchronously."""
    target_message = update.message or (update.callback_query.message if update.callback_query else None)
    if not target_message:
        return
    report = await asyncio.to_thread(format_signal_stats_report)
    await safe_send_or_edit(target_message, report, get_main_menu_keyboard())


async def docs_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /docs command to inspect learned financial knowledge base."""
    target_message = update.message or (update.callback_query.message if update.callback_query else None)
    if not target_message:
        return
    report = await asyncio.to_thread(format_knowledge_docs_summary)
    await safe_send_or_edit(target_message, report, get_main_menu_keyboard())


async def ask_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /ask <question> against user's uploaded financial knowledge base."""
    if not update.message:
        return
    if not context.args:
        await safe_send_or_edit(
            update.message,
            "⚠️ 질문 내용을 입력해주세요.\n예시:\n• `/ask 빗각의 절대원칙이 뭐야?`\n• `/ask 이동평균선 매수 타점 정리해줘`",
            get_main_menu_keyboard(),
        )
        return

    question = " ".join(context.args).strip()
    status_msg = await update.message.reply_text("⏳ 학습된 금융자료에서 관련 내용을 검색 및 분석 중입니다...")
    answer = await asyncio.to_thread(answer_knowledge_question, question)
    await safe_send_or_edit(update.message, answer, get_main_menu_keyboard(), status_msg=status_msg)


def _ingest_and_refresh_playbook_sync(filename: str, raw_bytes: bytes) -> dict:
    res = ingest_document_bytes(filename, raw_bytes, analyze_images=True)
    if res.get("status") == "ok" or res.get("total_ingested", 0) > 0:
        rebuild_trading_playbook()
    return res


async def document_upload_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle uploaded .mhtml, .pdf, .md, .txt, .zip, or .gz seed files in Telegram chat."""
    if not update.message or not update.message.document:
        return
    doc = update.message.document
    fname = doc.file_name or "uploaded_file"
    ext = os.path.splitext(fname)[1].lower()
    if ext not in (".mhtml", ".pdf", ".md", ".txt", ".zip", ".gz"):
        await safe_send_or_edit(
            update.message,
            f"⚠️ 지원하지 않는 파일 형식(`{ext}`)입니다.\n지원 형식: `.mhtml`, `.pdf`, `.md`, `.txt`, `.zip`, `.gz`",
            get_main_menu_keyboard(),
        )
        return

    status_msg = await update.message.reply_text(f"⏳ `{fname}` 다운로드 및 지식 베이스 반영 중...")
    tg_file = await context.bot.get_file(doc.file_id)
    raw_bytes = bytes(await tg_file.download_as_bytearray())

    if ext == ".gz":
        res = await asyncio.to_thread(import_knowledge_seed_bytes, raw_bytes)
        reply = (
            f"✅ **사전 학습된 지식 시드 DB 일괄 반영 완료!**\n"
            f"• 파일명: `{fname}`\n"
            f"• 추가된 문서: `{res.get('docs_imported', 0)}개` | 지식 청크: `{res.get('chunks_imported', 0)}개`\n\n"
            f"`/docs` 로 학습 목록을 확인하거나 종목명·`/ask` 로 바로 질문해 보세요!"
        )
        await safe_send_or_edit(update.message, reply, get_main_menu_keyboard(), status_msg=status_msg)
        return

    res = await asyncio.to_thread(_ingest_and_refresh_playbook_sync, fname, raw_bytes)

    status = res.get("status")
    if status == "ok":
        reply = (
            f"✅ **새 금융자료 학습 완료!**\n"
            f"• 파일명: `{fname}`\n"
            f"• 추출 텍스트: `{res.get('char_count', 0):,}자` | 차트 이미지: `{res.get('image_count', 0)}장` (해설 `{res.get('visual_insights', 0)}건`)\n"
            f"• 저장 청크: `{res.get('chunk_count', 0)}개` | 플레이북 자동 갱신 완료\n\n"
            f"이제 종목을 물어보시면 이 자료 기준을 반영해 분석합니다!"
        )
    elif status == "zip_processed":
        reply = (
            f"✅ **ZIP 일괄 학습 완료!**\n"
            f"• 파일명: `{fname}` | 신규 학습 문서: `{res.get('total_ingested', 0)}개`"
        )
    elif status == "skipped_duplicate":
        reply = f"ℹ️ `{fname}` 파일은 이미 동일한 내용으로 지식 베이스에 학습되어 있습니다."
    else:
        reply = f"⚠️ `{fname}` 처리 결과: `{status}`"

    await safe_send_or_edit(update.message, reply, get_main_menu_keyboard(), status_msg=status_msg)


async def check_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /check <query> command with chart card."""
    if not context.args:
        if update.message:
            await safe_send_or_edit(
                update.message,
                "⚠️ 조회할 종목을 입력해주세요.\n예시: `/check TSLA` 또는 `/check 삼성전자`",
                get_main_menu_keyboard()
            )
        return

    query_str = " ".join(context.args)
    if update.message:
        status_msg = await update.message.reply_text(f"⏳ **{query_str}** 차트 및 퀀트 정밀 분석 중입니다...")
        result_text, chart_buf = await asyncio.to_thread(process_stock_query_with_chart, query_str)
        await _send_stock_analysis_response(update.message, result_text, chart_buf, status_msg=status_msg)


async def text_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle arbitrary text inputs as stock queries with non-blocking async execution and chart card."""
    if not update.message or not update.message.text:
        return

    text = update.message.text.strip()
    if text.startswith("/"):
        return

    status_msg = await update.message.reply_text(f"⏳ **{text}** 차트 및 퀀트 분석 중...")
    result_text, chart_buf = await asyncio.to_thread(process_stock_query_with_chart, text)
    await _send_stock_analysis_response(update.message, result_text, chart_buf, status_msg=status_msg)


def run_interactive_bot() -> None:
    """Start polling loop for interactive telegram bot."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token or "your_telegram" in token.lower():
        print("❌ Error: TELEGRAM_BOT_TOKEN is not configured in .env file.")
        return

    print("🚀 Interactive Telegram Stock Bot is starting polling...")
    print("Press Ctrl+C to stop.")

    app = ApplicationBuilder().token(token).build()

    # Register Command Handlers
    app.add_handler(CommandHandler(["start", "menu"], start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler(["us", "usa"], us_report_handler))
    app.add_handler(CommandHandler(["kr", "kor", "krx"], kr_report_handler))
    app.add_handler(CommandHandler("macro", macro_report_handler))
    app.add_handler(CommandHandler(["screen", "screener", "pick"], screener_command_handler))
    app.add_handler(CommandHandler(["calendar", "events", "dday"], calendar_command_handler))
    app.add_handler(CommandHandler(["list", "watchlist"], watchlist_command_handler))
    app.add_handler(CommandHandler(["style", "mode"], style_command_handler))
    app.add_handler(CommandHandler("add", add_command_handler))
    app.add_handler(CommandHandler(["del", "remove"], del_command_handler))
    app.add_handler(CommandHandler("buy", buy_command_handler))
    app.add_handler(CommandHandler("sell", sell_command_handler))
    app.add_handler(CommandHandler(["portfolio", "pf"], portfolio_command_handler))
    app.add_handler(CommandHandler("stats", stats_command_handler))
    app.add_handler(CommandHandler("docs", docs_command_handler))
    app.add_handler(CommandHandler("ask", ask_command_handler))
    app.add_handler(CommandHandler(["check", "stock"], check_command_handler))

    # Register Callback Query Handler for Buttons
    app.add_handler(CallbackQueryHandler(button_callback_handler))

    # Register Document Upload Handler (.mhtml, .pdf, .md, .txt, .zip)
    app.add_handler(MessageHandler(filters.Document.ALL, document_upload_handler))

    # Register General Text Message Handler (auto stock detection)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message_handler))

    # Register Proactive Alpha Push & Signal Tracking Jobs
    register_scheduled_jobs(app)

    # Run polling loop
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    run_interactive_bot()
