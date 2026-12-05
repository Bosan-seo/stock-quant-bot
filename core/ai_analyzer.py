"""
AI & Rule-based Quant Analysis Engine (v3.0 - RAG + Chart Vision).
Features:
  1. Zero-Calculation Rule (All support/resistance/stop-loss/MTF/supply computed in Python).
  2. Structured Output (JSON Schema) with Gemini Flash / Flash-Lite chain.
  3. Integrates User's Personal Financial Knowledge Base (RAG + Trading Playbook)
     and Multimodal Chart Vision (reads generated 60-day chart card against user rules).
  4. Thread-safe TTL Cache + 0.001s deterministic rule-based fallback.
"""
import os
import re
import json
import base64
import logging
import requests
from typing import Dict, Any, List, Optional
from core.user_config import (
    get_current_style, get_style_name,
    STYLE_STANDARD, STYLE_CONSERVATIVE, STYLE_MOMENTUM, STYLE_MACRO
)
from core.quant_engine import QuantMetrics
from core.cache import ai_cache
from core.database import db_list_knowledge_docs
from core.rag_engine import get_trading_playbook, search_knowledge

logger = logging.getLogger(__name__)

# Gemini model chain (2.5 Flash primary/fallback + verified lite endpoints)
GEMINI_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.5-flash-lite",
]

TELEGRAM_REPORT_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "line1_trend": {
            "type": "STRING",
            "description": "일봉/주봉 MTF 추세, 20일선 이격도, 거래량(RVOL) 및 수급(외인/기관)을 인용한 1문장 한국어 분석"
        },
        "line2_momentum_valuation": {
            "type": "STRING",
            "description": "RSI 방향성, MACD 기울기, 밸류에이션(PER/PBR) 및 최근 뉴스/실적 이벤트를 결합한 1문장 한국어 평가"
        },
        "line3_strategy": {
            "type": "STRING",
            "description": "제공된 1차 지지선, 1차 목표가(저항선), 권장 손절선 수치를 그대로 명시한 매매 대응 전략 1문장"
        }
    },
    "required": ["line1_trend", "line2_momentum_valuation", "line3_strategy"]
}

TELEGRAM_RAG_REPORT_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "line1_trend": {
            "type": "STRING",
            "description": "일봉/주봉 MTF 추세, 20일선 이격도, 거래량(RVOL) 및 수급(외인/기관)을 인용한 1문장 한국어 분석"
        },
        "line2_momentum_valuation": {
            "type": "STRING",
            "description": "RSI 방향성, MACD 기울기, 밸류에이션(PER/PBR) 및 최근 뉴스/실적 이벤트를 결합한 1문장 한국어 평가"
        },
        "line3_strategy": {
            "type": "STRING",
            "description": "제공된 1차 지지선, 1차 목표가(저항선), 권장 손절선 수치를 그대로 명시한 매매 대응 전략 1문장"
        },
        "line4_playbook_insight": {
            "type": "STRING",
            "description": "사용자 학습 자료(빗각·채널·이동평균선·지지저항·세력패턴·투자심리 등) 기준과 첨부된 차트 모습을 대조한 맞춤형 핵심 인사이트 1~2문장"
        }
    },
    "required": ["line1_trend", "line2_momentum_valuation", "line3_strategy", "line4_playbook_insight"]
}

STYLE_INSTRUCTIONS = {
    STYLE_STANDARD: "기술적 지표(일봉·주봉 MTF, RVOL)와 펀더멘털(PER·PBR) 및 사용자 학습 자료의 매매 원칙을 균형 있게 해석하세요.",
    STYLE_CONSERVATIVE: "원금 보존과 하방 경직성을 최우선으로 평가하세요. 주봉 역추세 여부, 배당·PBR 안전마진, 지지선·손절선 이탈 리스크를 경고하세요.",
    STYLE_MOMENTUM: "단기 추세 탄력(20일선 돌파, MACD 기울기, RVOL 거래량 급증, 외인/기관 수급)에 집중해 돌파 및 손절 전략을 제시하세요.",
    STYLE_MACRO: "거시 지표(금리·환율·유가) 및 종목 최신 뉴스·실적 일정·사용자 매크로 자료 관점을 수급과 연결해 서술하세요."
}


def _build_gen_config(model: str, schema: Dict[str, Any], max_tokens: int = 750) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "temperature": 0.1,
        "maxOutputTokens": max_tokens,
        "response_mime_type": "application/json",
        "response_schema": schema,
    }
    if "lite" not in model.lower():
        cfg["thinkingConfig"] = {"thinkingBudget": 0}
    return cfg


def _fmt_price(val: float, curr: str) -> str:
    return f"{val:,.0f}{curr}" if curr == "원" else f"{curr}{val:,.2f}"


def rule_based_quant_report(m: QuantMetrics) -> str:
    """Instant 0.001s deterministic fallback report using pre-computed QuantMetrics."""
    trend_str = "상회하며 단기 강세 지지력 유지" if m.price >= m.sma20 else "하회하며 매물 소화 국면"
    curr = m.currency
    p_str = _fmt_price(m.price, curr)
    s20_str = _fmt_price(m.sma20, curr)
    sup_str = _fmt_price(m.support_1, curr)
    res_str = _fmt_price(m.resistance_1, curr)
    sl_str = _fmt_price(m.stop_loss, curr)

    supply_note = f" 수급은 {m.supply_summary}." if m.supply_summary else ""
    b1 = (
        f"현재가({p_str})는 20일선({s20_str}, 이격도 {m.sma20_gap_pct:+}%)을 {trend_str} 중이며, "
        f"주봉상 [{m.weekly_trend}] 흐름이고 거래량은 평균 대비 {m.rvol}배입니다.{supply_note}"
    )

    event_note = f" 차기 실적 발표({m.earnings_dday})를 앞두고" if m.earnings_dday else ""
    b2 = (
        f"RSI(14)는 {m.rsi14}(3일 전 대비 {m.rsi_delta_3d:+}), MACD는 {m.macd_hist_slope} 상태이며,"
        f"{event_note} 밸류에이션은 PER {m.per_str}, PBR {m.pbr_str}입니다."
    )
    b3 = f"대응 전략: 1차 지지선 {sup_str} 및 권장 손절선 {sl_str}을 기준으로 1차 목표가 {res_str} 대응을 권장합니다."

    return (
        f"{m.recommended_grade} | 퀀트스코어: `{m.quant_score}점`\n"
        f"• {b1}\n"
        f"• {b2}\n"
        f"• {b3}"
    )


def generate_structured_quant_opinion(
    m: QuantMetrics,
    mode: Optional[str] = None,
    macro_summary: str = "",
    chart_png_bytes: Optional[bytes] = None,
) -> str:
    """
    Generate high-precision quant diagnosis grounded in:
      - Pre-computed QuantMetrics (Zero-Calculation Rule)
      - User's RAG knowledge chunks & Master Trading Playbook
      - Multimodal chart PNG image (when provided)
    """
    if not mode:
        mode = get_current_style()

    kb_docs = db_list_knowledge_docs()
    kb_count = len(kb_docs)
    has_kb = kb_count > 0

    cache_key = f"quant_v3_{m.ticker}_{mode}_{m.price}_{m.quant_score}_kb{kb_count}_{1 if chart_png_bytes else 0}"
    cached_result = ai_cache.get(cache_key)
    if cached_result:
        return cached_result

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return f"💡 **AI 퀀트 정밀 진단 [{get_style_name(mode)}]**\n{rule_based_quant_report(m)}"

    style_guide = STYLE_INSTRUCTIONS.get(mode, STYLE_INSTRUCTIONS[STYLE_STANDARD])
    macro_line = f"\n- 현재 거시 매크로 환경: {macro_summary}" if macro_summary else ""
    curr = m.currency
    p_str = _fmt_price(m.price, curr)
    s20_str = _fmt_price(m.sma20, curr)
    sup_str = _fmt_price(m.support_1, curr)
    res_str = _fmt_price(m.resistance_1, curr)
    sl_str = _fmt_price(m.stop_loss, curr)

    supply_line = f"\n- 국내 수급(외인/기관): {m.supply_summary}" if m.supply_summary else ""
    news_line = "\n- 최근 48시간 뉴스: " + " | ".join(m.news_headlines[:3]) if m.news_headlines else ""
    earnings_line = f"\n- 차기 실적 발표(어닝): {m.earnings_dday}" if m.earnings_dday else ""

    # Retrieve relevant RAG context from user's uploaded financial knowledge base
    rag_section = ""
    cited_files: List[str] = []
    if has_kb:
        rag_query = (
            f"{m.name} {m.ticker} 20일선 이평선 배열 지지 저항 돌파 빗각 채널 거래량 세력 매집 심리 손절 "
            f"{m.weekly_trend} {m.macd_hist_slope}"
        )
        hits = search_knowledge(rag_query, top_k=4)
        playbook = get_trading_playbook()
        cited_files = list(dict.fromkeys(h["filename"] for h in hits))
        rag_snippets = "\n".join(
            f"- [{h['filename']} | {h['chunk_type']}]: {h['content'][:420]}"
            for h in hits
        )
        rag_section = (
            f"\n\n[사용자 학습 자료 플레이북 (최우선 적용 원칙)]\n{playbook[:900]}\n\n"
            f"[현재 종목 상황과 연관된 사용자 자료 발췌 Top 4]\n{rag_snippets}"
        )

    chart_instruction = (
        "\n- 첨부된 60일 캔들·이평선(SMA20/60)·볼린저밴드·지지/저항선 차트 이미지의 추세선/채널/거래량 모양도 함께 시각적으로 판독해 반영하세요."
        if chart_png_bytes else ""
    )

    prompt = f"""당신은 월가 출신의 최고 수준 수석 퀀트 애널리스트이자 사용자의 개인 매매 기법을 체득한 전담 트레이더입니다.
제공된 [선계산 퀀트 데이터]와 [사용자 학습 자료]를 종합해 텔레그램 리포트용 정밀 진단을 한국어로 작성하세요.

[진단 모드 지침: {mode.upper()}]
- {style_guide}{macro_line}{chart_instruction}

[선계산 퀀트 데이터 (절대 변경/창작 금지)]
- 종목명: {m.name} ({m.ticker})
- 현재가/등락률: {p_str} ({m.change_pct:+}%)
- 정량 퀀트 스코어: {m.quant_score}/100점 → 파이썬 확정 등급: {m.recommended_grade}
- 일봉 20일선(SMA20): {s20_str} (이격도 {m.sma20_gap_pct:+}%) | 60일선(SMA60): {_fmt_price(m.sma60, curr)}
- 주봉 MTF 추세 필터: {m.weekly_trend} (20주선 기울기 {m.weekly_slope_pct:+}%)
- 상대 거래량(RVOL): 20일 평균 대비 {m.rvol}배
- RSI(14): {m.rsi14} (3일 전 대비 {m.rsi_delta_3d:+})
- MACD 추세: {m.macd} / Signal {m.macd_signal} ({m.macd_hist_slope})
- 밸류에이션: PER {m.per_str}, PBR {m.pbr_str}, 배당수익률 {m.div_yield_str}{supply_line}{news_line}{earnings_line}
- [확정 가격 가이드] 1차 지지선: {sup_str} / 1차 목표가(저항선): {res_str} / 권장 손절선: {sl_str}{rag_section}

[엄격한 작성 제약 조건 - 위반 시 무효]
1. 데이터에 없는 가격이나 지표를 임의로 계산하거나 창작하지 마십시오. 지지선({sup_str}), 목표가({res_str}), 손절선({sl_str})은 위 수치를 정확히 그대로 인용해야 합니다.
2. 각 필드는 반드시 한국어 완결된 문장(마침표 필수)으로 작성하십시오.
3. 확정 등급이 '{m.recommended_grade}'이므로 문장의 논조가 이 등급과 일치하도록 서술하세요.
"""

    parts: List[Dict[str, Any]] = [{"text": prompt}]
    if chart_png_bytes:
        parts.append({
            "inline_data": {
                "mime_type": "image/png",
                "data": base64.b64encode(chart_png_bytes).decode("ascii"),
            }
        })

    active_schema = TELEGRAM_RAG_REPORT_SCHEMA if has_kb else TELEGRAM_REPORT_SCHEMA

    for model in GEMINI_MODELS:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            headers = {"Content-Type": "application/json"}
            payload = {
                "contents": [{"parts": parts}],
                "generationConfig": _build_gen_config(model, active_schema, max_tokens=850),
            }
            resp = requests.post(url, headers=headers, json=payload, timeout=12)
            if resp.status_code == 200:
                data = resp.json()
                candidates = data.get("candidates", [])
                if candidates:
                    raw_json = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "").strip()
                    parsed = json.loads(raw_json)
                    l1 = parsed.get("line1_trend", "").strip()
                    l2 = parsed.get("line2_momentum_valuation", "").strip()
                    l3 = parsed.get("line3_strategy", "").strip()
                    l4 = parsed.get("line4_playbook_insight", "").strip()

                    combined = f"{l1} {l2} {l3} {l4}"
                    hangul_count = len(re.findall(r"[가-힣]", combined))
                    if len(combined) > 0 and (hangul_count / len(combined)) >= 0.35:
                        style_name = get_style_name(mode)
                        out_lines = [
                            f"💡 **AI 퀀트 정밀 진단 [{style_name}]**",
                            f"{m.recommended_grade} | 퀀트스코어: `{m.quant_score}점`",
                            f"• {l1}",
                            f"• {l2}",
                            f"• {l3}",
                        ]
                        if l4:
                            out_lines.append(f"\n📚 **내 금융자료 관점 해석**: {l4}")
                        if cited_files:
                            c_str = ", ".join(f"`{fn}`" for fn in cited_files[:3])
                            out_lines.append(f"🔎 *참조 학습 자료: {c_str}*")
                        final_text = "\n".join(out_lines)
                        ai_cache.set(cache_key, final_text, ttl=600)
                        return final_text
        except Exception as e:
            logger.debug(f"Gemini {model} Structured Output note: {e}")
            continue

    fallback_res = f"💡 **AI 퀀트 정밀 진단 [{get_style_name(mode)}]**\n{rule_based_quant_report(m)}"
    ai_cache.set(cache_key, fallback_res, ttl=180)
    return fallback_res


def _rule_based_market_diagnosis(market_type: str, indices_data: List[Dict[str, Any]], style: Optional[str] = None) -> str:
    """Fallback rule-based market condition summary."""
    if not style:
        style = get_current_style()

    up_count = sum(1 for idx in indices_data if (idx.get("change") or 0) > 0)
    down_count = sum(1 for idx in indices_data if (idx.get("change") or 0) < 0)

    if up_count > down_count:
        rating = "🟢 **[전반적 강세 / 위험 선호 장세]**"
        b1 = "주요 시장 지수가 전일 대비 상승세를 보이며 우호적인 투자 심리가 유지되고 있습니다."
        b2 = "대형 주도주 및 성장 섹터 중심의 견조한 매수세가 시장을 견인 중입니다."
        b3 = "추세 추종 매매가 유리하며 지수 주요 지지선 유지 여부를 모니터링하세요."
    elif down_count > up_count:
        rating = "🟡 **[단기 조정 / 차익 매물 소화]**"
        b1 = "주요 시장 지수가 하락 압력을 받으며 단기 리스크 관리 국면에 진입했습니다."
        b2 = "금리 및 거시 변동성에 따른 경계 심리로 차익 실현 매물이 출회 중입니다."
        b3 = "성급한 추격 매수보다는 하단 지지선 확인 후 분할 매수 접근을 권장합니다."
    else:
        rating = "⚖️ **[혼조세 / 종목별 차별화 장세]**"
        b1 = "시장 지수가 뚜렷한 방향성 없이 팽팽한 수급 공방을 이어가고 있습니다."
        b2 = "지수보다는 개별 실적 우량주 및 특정 테마 중심으로 순환매가 전개되고 있습니다."
        b3 = "철저한 밸류에이션 점검과 손절가 설정을 통한 선별적 대응이 필수적입니다."

    market_name = "미국 증시" if market_type.upper() == "US" else "국내 증시"
    style_tag = get_style_name(style)
    return f"💡 **Gemini AI {market_name} 종합 시황 진단 [{style_tag}]**\n{rating}\n• {b1}\n• {b2}\n• {b3}"


MARKET_REPORT_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "status_tag": {
            "type": "STRING",
            "description": "시장 상태 태그 (🟢 **[강세/위험선호]**, 🔵 **[완만한 상승/순환매]**, ⚖️ **[혼조세/수급공방]**, 🟡 **[조정/리스크관리]** 중 1개)"
        },
        "line1_summary": {
            "type": "STRING",
            "description": "시장 지수 등락률 수치를 구체적으로 인용한 시황 요약 및 주도 요인 1문장"
        },
        "line2_risk": {
            "type": "STRING",
            "description": "거시 매크로(금리, 환율) 및 뉴스 기반 핵심 잠재 리스크 1문장"
        },
        "line3_strategy": {
            "type": "STRING",
            "description": "투자자 실전 대응 전략 1문장"
        }
    },
    "required": ["status_tag", "line1_summary", "line2_risk", "line3_strategy"]
}


def generate_market_opinion(
    market_type: str,
    indices_data: List[Dict[str, Any]],
    news_items: List[Dict[str, str]],
    macro_context: Optional[Dict[str, Any]] = None,
    style: Optional[str] = None
) -> str:
    """
    Generate 3-line comprehensive macro/market condition opinion using Gemini AI Structured Output
    and user's macro knowledge chunks when available.
    """
    if not style:
        style = get_current_style()

    kb_count = len(db_list_knowledge_docs())
    cache_key = f"market_v3_{market_type}_{style}_kb{kb_count}"
    cached = ai_cache.get(cache_key)
    if cached:
        return cached

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return _rule_based_market_diagnosis(market_type, indices_data, style)

    market_name = "미국 증시 (Wall Street)" if market_type.upper() == "US" else "국내 증시 (KRX/코스피·코스닥)"

    idx_lines = []
    for idx in indices_data:
        name = idx.get("name", "")
        price = idx.get("price")
        pct = idx.get("change_pct")
        if price is not None and pct is not None:
            idx_lines.append(f"{name}: {price:,.2f} ({pct:+.2f}%)")
    indices_str = " / ".join(idx_lines) if idx_lines else "지수 데이터 수집 중"

    news_lines = [item.get("title", "") for item in news_items if item.get("title")]
    news_str = " | ".join(news_lines[:3]) if news_lines else "주요 속보 수집 중"

    macro_str = ""
    if macro_context:
        macro_parts = []
        for k, v in macro_context.items():
            if isinstance(v, dict) and v.get("price") is not None:
                macro_parts.append(f"{v.get('name', k)}: {v.get('price')}{v.get('unit', '')} ({v.get('change_pct', 0):+.2f}%)")
        if macro_parts:
            macro_str = "\n• 거시 매크로 환경: " + " / ".join(macro_parts[:4])

    macro_rag = ""
    if kb_count > 0:
        hits = search_knowledge("매크로 유동성 금리 달러 환율 시장 추세", top_k=2)
        if hits:
            macro_rag = "\n\n[사용자 학습 매크로 프레임워크]\n" + "\n".join(
                f"- [{h['filename']}]: {h['content'][:350]}" for h in hits
            )

    style_guide = STYLE_INSTRUCTIONS.get(style, STYLE_INSTRUCTIONS[STYLE_STANDARD])

    prompt = f"""당신은 최고 수준의 글로벌 거시경제 및 주식 시장 전략가(Chief Macro Strategist)입니다.
아래 시장 지수 데이터, 핵심 뉴스, 거시 매크로 변수를 정밀 분석하여 텔레그램 리포트용 '3줄 {market_name} 종합 시황 진단 및 투자 전략'을 한국어로 작성하세요.

[분석 스타일 지침]
- {style_guide}

[시장 현황]
• 시장: {market_name}
• 주요 지수 현황: {indices_str}
• 실시간 핵심 뉴스: {news_str}{macro_str}{macro_rag}

[엄격한 작성 규칙]
1. status_tag: 반드시 🟢 **[강세/위험선호]**, 🔵 **[완만한 상승/순환매]**, ⚖️ **[혼조세/수급공방]**, 🟡 **[조정/리스크관리]**, 🔴 **[하락/경계심리]** 중 1개 선택.
2. line1_summary: 주요 지수 등락률 수치를 직접 인용하여 시황을 요약하세요.
3. line2_risk: 매크로 및 뉴스 기반 잠재 리스크를 1문장으로 제시하세요.
4. line3_strategy: 실전 대응 전략을 1문장으로 제시하세요.
"""

    for model in GEMINI_MODELS:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            headers = {"Content-Type": "application/json"}
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": _build_gen_config(model, MARKET_REPORT_SCHEMA, max_tokens=650),
            }
            resp = requests.post(url, headers=headers, json=payload, timeout=10)
            if resp.status_code == 200:
                data = resp.json()
                candidates = data.get("candidates", [])
                if candidates:
                    raw_json = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "").strip()
                    parsed = json.loads(raw_json)
                    tag = parsed.get("status_tag", "⚖️ **[혼조세 / 수급 공방]**")
                    l1 = parsed.get("line1_summary", "")
                    l2 = parsed.get("line2_risk", "")
                    l3 = parsed.get("line3_strategy", "")

                    header_name = "미국 증시" if market_type.upper() == "US" else "국내 증시"
                    style_tag = get_style_name(style)
                    result = (
                        f"💡 **Gemini AI {header_name} 종합 시황 진단 [{style_tag}]**\n"
                        f"{tag}\n"
                        f"• {l1}\n"
                        f"• {l2}\n"
                        f"• {l3}"
                    )
                    ai_cache.set(cache_key, result, ttl=300)
                    return result
        except Exception as e:
            logger.debug(f"Market Gemini {model} Structured Output note: {e}")
            continue

    fallback = _rule_based_market_diagnosis(market_type, indices_data, style)
    ai_cache.set(cache_key, fallback, ttl=180)
    return fallback
