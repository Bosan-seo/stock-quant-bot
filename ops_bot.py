"""
Sidecar Master DevOps Control Bot (`ops_bot.py`).
Ultra-lightweight (<40MB RAM) standalone Telegram bot for managing `stock-bot.service`
and triggering remote Antigravity tasks via GitHub Issues (Zero inbound ports).

Strict Whitelist Security:
  Only accepts commands and callbacks from `ADMIN_USER_ID` configured in `.env`.
"""
import os
import sys
import shutil
import asyncio
import logging
import subprocess
from typing import Tuple, Dict, Any, Optional
import requests
from dotenv import load_dotenv

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
)

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
for noisy in ["httpx", "httpcore", "urllib3"]:
    logging.getLogger(noisy).setLevel(logging.WARNING)

logger = logging.getLogger("OpsBot")

SERVICE_NAME = os.getenv("STOCK_BOT_SERVICE_NAME", "stock-bot")


def is_authorized(user_id: Optional[int]) -> bool:
    """Strictly verify user_id against ADMIN_USER_ID in environment."""
    admin_raw = (os.getenv("ADMIN_USER_ID") or "").strip()
    if not admin_raw or user_id is None:
        return False
    return str(user_id) == admin_raw


def _run_cmd(args: list, timeout: int = 30) -> Tuple[int, str]:
    """Run a subprocess safely without shell=True and return (returncode, combined_output)."""
    try:
        proc = subprocess.run(
            args,
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return proc.returncode, out
    except FileNotFoundError as e:
        return 127, str(e)
    except subprocess.TimeoutExpired:
        return 124, "Command timed out"
    except Exception as e:
        return 1, str(e)


def collect_server_status() -> Dict[str, Any]:
    """Collect RAM, Swap, CPU load, Disk free space, and systemd service status."""
    ram_total_mb = ram_used_mb = swap_total_mb = swap_used_mb = 0.0
    if os.path.exists("/proc/meminfo"):
        meminfo: Dict[str, int] = {}
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for line in f:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        num = v.strip().split()[0]
                        if num.isdigit():
                            meminfo[k.strip()] = int(num)  # kB
            ram_total_mb = round(meminfo.get("MemTotal", 0) / 1024, 1)
            ram_avail_mb = round(meminfo.get("MemAvailable", 0) / 1024, 1)
            ram_used_mb = round(max(0.0, ram_total_mb - ram_avail_mb), 1)
            swap_total_mb = round(meminfo.get("SwapTotal", 0) / 1024, 1)
            swap_free_mb = round(meminfo.get("SwapFree", 0) / 1024, 1)
            swap_used_mb = round(max(0.0, swap_total_mb - swap_free_mb), 1)
        except Exception as e:
            logger.debug(f"/proc/meminfo read note: {e}")

    # CPU Load
    try:
        load1, load5, load15 = os.getloadavg()
        cpu_load = f"{load1:.2f} / {load5:.2f} / {load15:.2f}"
    except (AttributeError, OSError):
        cpu_load = "N/A (Non-POSIX)"

    # Disk Usage
    du = shutil.disk_usage(PROJECT_ROOT)
    disk_free_gb = round(du.free / (1024 ** 3), 2)
    disk_total_gb = round(du.total / (1024 ** 3), 2)

    # Systemd service state
    rc, svc_out = _run_cmd(["systemctl", "is-active", SERVICE_NAME], timeout=5)
    svc_state = svc_out.splitlines()[0].strip() if (rc == 0 or svc_out) else "unknown"
    if rc == 127:
        svc_state = "systemd-unavailable"

    return {
        "ram_used_mb": ram_used_mb,
        "ram_total_mb": ram_total_mb,
        "swap_used_mb": swap_used_mb,
        "swap_total_mb": swap_total_mb,
        "cpu_load": cpu_load,
        "disk_free_gb": disk_free_gb,
        "disk_total_gb": disk_total_gb,
        "service_state": svc_state,
    }


def format_status_message() -> str:
    st = collect_server_status()
    svc_icon = "🟢" if st["service_state"] == "active" else "🔴"
    return (
        "🛡️ **[Sidecar DevOps 서버 관제 현황]**\n"
        + "=" * 35
        + f"\n• **대상 서비스 (`{SERVICE_NAME}`)**: {svc_icon} `{st['service_state']}`\n"
        + f"• **RAM 사용량**: `{st['ram_used_mb']} MB / {st['ram_total_mb']} MB`\n"
        + f"• **Swap 사용량**: `{st['swap_used_mb']} MB / {st['swap_total_mb']} MB`\n"
        + f"• **CPU Load (1/5/15m)**: `{st['cpu_load']}`\n"
        + f"• **디스크 잔여 공간**: `{st['disk_free_gb']} GB / {st['disk_total_gb']} GB`"
    )


def fetch_service_logs(lines_count: int = 30) -> str:
    """Fetch recent journalctl logs for stock-bot.service, capped safely for Telegram."""
    n = max(5, min(100, int(lines_count)))
    rc, out = _run_cmd(["journalctl", "-u", SERVICE_NAME, "-n", str(n), "--no-pager"], timeout=10)
    if rc == 127:
        log_file = os.path.join(PROJECT_ROOT, "bot.log")
        if os.path.exists(log_file):
            with open(log_file, "r", encoding="utf-8", errors="replace") as f:
                tail_lines = f.readlines()[-n:]
            out = "".join(tail_lines).strip()
        else:
            out = "journalctl을 사용할 수 없으며 bot.log 파일도 없습니다."

    if not out:
        out = "(출력할 로그가 없습니다.)"
    if len(out) > 3500:
        out = out[-3500:]
    return f"📋 **[`{SERVICE_NAME}` 최근 {n}줄 로그]**\n```\n{out}\n```"


def execute_deploy_pipeline(wait_seconds: int = 10) -> Tuple[bool, str]:
    """
    Execute 2-step approved deployment:
      1. git pull origin main
      2. pip install -r requirements.txt
      3. sudo systemctl restart stock-bot
      4. Wait `wait_seconds` and check `systemctl is-active stock-bot`
      5. On failure -> automatic rollback `git reset --hard HEAD~1` & restart
    """
    logs = []
    rc_pull, out_pull = _run_cmd(["git", "pull", "origin", "main"], timeout=60)
    logs.append(f"1) git pull (rc={rc_pull}): {out_pull[:300]}")
    if rc_pull != 0:
        return False, "❌ **배포 중단 (`git pull` 실패)**\n" + "\n".join(logs)

    req_file = os.path.join(PROJECT_ROOT, "requirements.txt")
    rc_pip, out_pip = _run_cmd([sys.executable, "-m", "pip", "install", "-r", req_file], timeout=180)
    logs.append(f"2) pip install (rc={rc_pip})")
    if rc_pip != 0:
        logs.append(out_pip[-400:])
        return False, "❌ **배포 중단 (`pip install` 실패)**\n" + "\n".join(logs)

    rc_rst, out_rst = _run_cmd(["sudo", "systemctl", "restart", SERVICE_NAME], timeout=30)
    logs.append(f"3) systemctl restart (rc={rc_rst}): {out_rst[:200]}")

    # Wait and verify active state
    import time
    time.sleep(wait_seconds)
    rc_chk, out_chk = _run_cmd(["systemctl", "is-active", SERVICE_NAME], timeout=10)
    state = out_chk.splitlines()[0].strip() if out_chk else "unknown"

    if rc_chk == 0 and state == "active":
        return True, (
            f"✅ **[무인 배포 & 서비스 헬스체크 완료!]**\n"
            f"• `{SERVICE_NAME}` 상태: 🟢 `active` ({wait_seconds}초 검증 통과)\n\n"
            + "\n".join(logs)
        )

    # Automatic Rollback
    rc_rb, out_rb = _run_cmd(["git", "reset", "--hard", "HEAD~1"], timeout=30)
    rc_rb_rst, _ = _run_cmd(["sudo", "systemctl", "restart", SERVICE_NAME], timeout=30)
    return False, (
        f"🚨 **[배포 검증 실패 → 자동 롤백 실행!]**\n"
        f"• 재시작 후 상태가 `{state}`로 확인되어 즉시 `HEAD~1`로 복구했습니다.\n"
        f"• 롤백 git reset (rc={rc_rb}): {out_rb[:200]}\n"
        f"• 롤백 후 재시작 (rc={rc_rb_rst})\n\n"
        + "\n".join(logs)
    )


def create_antigravity_github_issue(instruction: str) -> Tuple[bool, str]:
    """
    Create a GitHub Issue labeled `antigravity-task` via GitHub REST API.
    Allows local PC Antigravity agent to pick up tasks via outbound polling (no inbound ports).
    """
    token = (os.getenv("GITHUB_TOKEN") or "").strip()
    repo = (os.getenv("GITHUB_REPO") or "").strip()  # e.g. "Bosan-seo/stock-quant-bot"
    clean_instr = (instruction or "").strip()

    if not clean_instr:
        return False, "⚠️ 작업 지시 내용을 입력해주세요. 예: `/dev 국내장 리포트에 업종별 등락 추가`"
    if not token or not repo:
        return False, "⚠️ `.env`에 `GITHUB_TOKEN` 및 `GITHUB_REPO` (예: `owner/repo`)가 설정되어야 합니다."

    url = f"https://api.github.com/repos/{repo}/issues"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    short_title = clean_instr[:60] + ("..." if len(clean_instr) > 60 else "")
    payload = {
        "title": f"[Antigravity Task] {short_title}",
        "body": (
            f"### 📱 Telegram Ops Bot 원격 작업 지시\n\n"
            f"**지시 내용:**\n{clean_instr}\n\n"
            f"- Triggered via: `ops_bot.py (/dev)`\n"
        ),
        "labels": ["antigravity-task"],
    }

    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=10)
        if resp.status_code in (200, 201):
            data = resp.json()
            issue_num = data.get("number")
            html_url = data.get("html_url", "")
            return True, (
                f"🚀 **[Antigravity 원격 작업 이슈 등록 완료!]**\n"
                f"• Issue: `#{issue_num}`\n"
                f"• Label: `antigravity-task`\n"
                f"• URL: {html_url}"
            )
        return False, f"❌ GitHub API 오류 (`{resp.status_code}`): {resp.text[:200]}"
    except Exception as e:
        return False, f"❌ GitHub API 통신 실패: {e}"


# ---------------- Telegram Handlers ----------------

def _ops_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📊 서버 상태 (/status)", callback_data="ops_status"),
            InlineKeyboardButton("📋 로그 조회 (/logs)", callback_data="ops_logs"),
        ],
        [
            InlineKeyboardButton("🚀 최신 버전 배포 (/deploy)", callback_data="ops_deploy_prompt"),
        ],
    ])


async def _reject_if_unauthorized(update: Update) -> bool:
    user = update.effective_user
    if not is_authorized(user.id if user else None):
        logger.warning(f"Unauthorized access attempt to ops_bot by user_id={user.id if user else None}")
        return True
    return False


async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_unauthorized(update):
        return
    msg = (
        "🛡️ **[Sidecar Master DevOps 관제 봇]**\n\n"
        "• `/status` : RAM, Swap, CPU, Disk 및 `stock-bot` 상태\n"
        "• `/logs [줄수]` : `stock-bot` 최근 로그 확인 (기본 30줄)\n"
        "• `/deploy` : 2단계 승인 후 Git Pull → 재시작 → 실패 시 자동 롤백\n"
        "• `/dev <작업 지시>` : GitHub Issue(`antigravity-task`) 원격 생성"
    )
    if update.message:
        await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=_ops_menu_keyboard())


async def status_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_unauthorized(update):
        return
    target = update.message or (update.callback_query.message if update.callback_query else None)
    if target:
        txt = await asyncio.to_thread(format_status_message)
        await target.reply_text(txt, parse_mode="Markdown", reply_markup=_ops_menu_keyboard())


async def logs_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_unauthorized(update):
        return
    lines_n = 30
    if context.args:
        try:
            lines_n = int(context.args[0])
        except ValueError:
            lines_n = 30
    target = update.message or (update.callback_query.message if update.callback_query else None)
    if target:
        txt = await asyncio.to_thread(fetch_service_logs, lines_n)
        try:
            await target.reply_text(txt, parse_mode="Markdown")
        except Exception:
            await target.reply_text(txt, parse_mode=None)


async def deploy_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_unauthorized(update):
        return
    target = update.message or (update.callback_query.message if update.callback_query else None)
    if not target:
        return
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ 배포 승인", callback_data="ops_deploy_confirm"),
            InlineKeyboardButton("❌ 취소", callback_data="ops_deploy_cancel"),
        ]
    ])
    await target.reply_text(
        f"⚠️ **[프로덕션 배포 승인 확인]**\n"
        f"`git pull origin main` → 패키지 설치 → `sudo systemctl restart {SERVICE_NAME}`를 실행합니다.\n"
        f"실패 시 자동으로 `HEAD~1` 롤백됩니다. 진행할까요?",
        parse_mode="Markdown",
        reply_markup=kb,
    )


async def dev_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_unauthorized(update):
        return
    if not update.message:
        return
    instruction = " ".join(context.args) if context.args else ""
    _, msg = await asyncio.to_thread(create_antigravity_github_issue, instruction)
    await update.message.reply_text(msg, parse_mode="Markdown", disable_web_page_preview=True)


async def ops_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    if await _reject_if_unauthorized(update):
        await query.answer("⛔ 권한이 없습니다.", show_alert=True)
        return

    await query.answer()
    data = query.data

    if data == "ops_status":
        await status_handler(update, context)
    elif data == "ops_logs":
        await logs_handler(update, context)
    elif data == "ops_deploy_prompt":
        await deploy_handler(update, context)
    elif data == "ops_deploy_cancel":
        if query.message:
            await query.message.edit_text("🚫 배포가 취소되었습니다.")
    elif data == "ops_deploy_confirm":
        if query.message:
            await query.message.edit_text("⏳ 배포 파이프라인 실행 중... (10초 헬스체크 대기 포함)")
            _, res_msg = await asyncio.to_thread(execute_deploy_pipeline, 10)
            try:
                await query.message.edit_text(res_msg, parse_mode="Markdown")
            except Exception:
                await query.message.edit_text(res_msg, parse_mode=None)


def run_ops_bot() -> None:
    token = (os.getenv("OPS_BOT_TOKEN") or "").strip()
    if not token:
        print("❌ Error: OPS_BOT_TOKEN is not configured in .env file.")
        return

    print("🛡️ Sidecar Ops Control Bot starting polling...")
    app = ApplicationBuilder().token(token).build()
    app.add_handler(CommandHandler(["start", "help"], start_handler))
    app.add_handler(CommandHandler("status", status_handler))
    app.add_handler(CommandHandler("logs", logs_handler))
    app.add_handler(CommandHandler("deploy", deploy_handler))
    app.add_handler(CommandHandler("dev", dev_handler))
    app.add_handler(CallbackQueryHandler(ops_callback_handler))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    run_ops_bot()
