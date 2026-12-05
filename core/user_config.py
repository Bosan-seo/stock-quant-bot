"""
User preference and analysis style configuration module.
Persists settings such as diagnosis style (STANDARD, CONSERVATIVE, MOMENTUM, MACRO)
in the unified SQLite WAL database (`settings` table).
"""
import logging
from typing import Dict, Any
from core.database import get_setting, set_setting

logger = logging.getLogger(__name__)

# Supported analysis styles
STYLE_STANDARD = "STANDARD"          # ⚖️ 스탠다드 (균형잡힌 퀀트)
STYLE_CONSERVATIVE = "CONSERVATIVE"  # 🛡️ 보수적 가치/배당 (리스크 관리)
STYLE_MOMENTUM = "MOMENTUM"          # 🚀 공격적 모멘텀 (돌파/추세)
STYLE_MACRO = "MACRO"                # 🧠 매크로/스토리 (시황/수급 연계)

STYLE_NAMES = {
    STYLE_STANDARD: "⚖️ 스탠다드 (균형 퀀트)",
    STYLE_CONSERVATIVE: "🛡️ 보수적 가치/배당 (리스크 관리)",
    STYLE_MOMENTUM: "🚀 공격적 모멘텀 (돌파/추세)",
    STYLE_MACRO: "🧠 매크로/스토리 (시황·거시 연계)"
}


def load_user_config() -> Dict[str, Any]:
    """Load configuration from SQLite settings table."""
    style = get_setting("analysis_style", STYLE_STANDARD)
    if style not in STYLE_NAMES:
        style = STYLE_STANDARD
    return {"analysis_style": style}


def save_user_config(config: Dict[str, Any]) -> bool:
    """Save configuration dictionary into SQLite settings table."""
    ok = True
    for k, v in config.items():
        if not set_setting(str(k), str(v)):
            ok = False
    return ok


def get_current_style() -> str:
    """Return currently active analysis style code."""
    style = get_setting("analysis_style", STYLE_STANDARD)
    if style not in STYLE_NAMES:
        return STYLE_STANDARD
    return style


def set_current_style(style: str) -> bool:
    """Update active analysis style in SQLite."""
    if style not in STYLE_NAMES:
        return False
    return set_setting("analysis_style", style)


def get_style_name(style: str) -> str:
    """Return human-readable style name."""
    return STYLE_NAMES.get(style, STYLE_NAMES[STYLE_STANDARD])
