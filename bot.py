#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Wealth Booster — Telegram Accounting Bot (Final July–August version)
Features implemented per spec:
- Group-specific exchange rate (INR per USDT)
- Per-day opening balance; automatic rollover at 12:00 AM IST carrying forward remaining balance
- USDT received logging with URxx IDs and TXID validation (invalid/duplicate rejected, global across groups)
- INR paid logging with IPxx IDs (command: /paid)  [ /inr removed on request ]
- Auto-updated /logs and /summary after every add/edit/delete
- /summary format with date, totals = opening + today's activity
- /report PDF with watermark "Wealth Booster" (only command with PDF output)
- Admin-only /edit and /delete controls
- Screenshots/images are silently ignored
- Bot posts a "Boost Your Wealth" message daily at 9 AM IST with rotating quotes
- Welcome message: auto when group whitelisted (+ manual /welcome)
- Reject any TXID that is invalid or has been used in any group where bot is admin (global uniqueness)
- Do not show client names or TXIDs in /logs (per spec); TXID only for validation, not displayed
- UR/IP IDs shown in /logs, no section-wise totals there
- After each transaction entry/edit/delete, bot posts fresh /logs and /summary (full, not truncated)
- Only /report supports PDF output; images are disabled

Environment:
- BOT_TOKEN provided as environment variable
- Storage: JSON persisted to disk (/mnt/data/wealth_booster_state.json)

PTB v20+
"""
import os
import io
import json
from datetime import datetime, time, timedelta, timezone
from typing import Dict, Any, List, Optional
from dataclasses import dataclass, field

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader

from telegram import Update, Chat, ChatMember
from telegram.ext import (
    Application, ApplicationBuilder, CommandHandler, MessageHandler,
    filters, ContextTypes, CallbackContext, AIORateLimiter
)

# ====== Constants & Config ======
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required.")

IST = timezone(timedelta(hours=5, minutes=30))  # Asia/Kolkata
STATE_FILE = "/mnt/data/wealth_booster_state.json"

TRC20_ADDRESS = "TEkTGQDD34g14Zd735mxCgQ44kpQAZxQ5U"
BEP20_ERC20_ADDRESS = "0x7A25a906d7c7d9967B45d306f5a66BDfe86A3Aee"
OFFICIAL_TELEGRAM = "@Wealth_Boosters"

WATERMARK_TEXT = "Wealth Booster"

MOTIVATION_QUOTES = [
    "Small steps lead to big wins — Boost Your Wealth.",
    "Discipline beats motivation — Boost Your Wealth.",
    "Track. Learn. Grow. — Boost Your Wealth.",
    "Consistency compounds like interest — Boost Your Wealth.",
    "Make your money work for you — Boost Your Wealth.",
    "Clarity creates confidence — Boost Your Wealth.",
    "Every rupee counts — Boost Your Wealth.",
    "Plan the trade, trade the plan — Boost Your Wealth.",
]

# ====== Storage Structures ======
def now_ist() -> datetime:
    return datetime.now(IST)

def today_str() -> str:
    return now_ist().strftime("%Y-%m-%d")

def time_str(dt: Optional[datetime] = None) -> str:
    return (dt or now_ist()).strftime("%H:%M:%S")

@dataclass
class LogItem:
    id: str
    time: str
    amount: float
    txid: Optional[str] = None  # only for USDT logs; not displayed in logs

@dataclass
class ChatState:
    date: str = field(default_factory=today_str)
    rate: float = 0.0  # INR per USDT
    opening_usdt: float = 0.0
    usdt_logs: List[LogItem] = field(default_factory=list)
    inr_logs: List[LogItem] = field(default_factory=list)
    whitelisted: bool = False
    ur_counter: int = 0
    ip_counter: int = 0

@dataclass
class GlobalState:
    chats: Dict[str, ChatState] = field(default_factory=dict)  # key: chat_id (str)
    used_txids: Dict[str, str] = field(default_factory=dict)   # txid -> chat_id

# ====== Persistence ======
def load_state() -> GlobalState:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            gs = GlobalState()
            for cid, c in raw.get("chats", {}).items():
                st = ChatState(
                    date=c.get("date", today_str()),
                    rate=float(c.get("rate", 0.0)),
                    opening_usdt=float(c.get("opening_usdt", 0.0)),
                    usdt_logs=[LogItem(**li) for li in c.get("usdt_logs", [])],
                    inr_logs=[LogItem(**li) for li in c.get("inr_logs", [])],
                    whitelisted=bool(c.get("whitelisted", False)),
                    ur_counter=int(c.get("ur_counter", 0)),
                    ip_counter=int(c.get("ip_counter", 0)),
                )
                gs.chats[cid] = st
            gs.used_txids = raw.get("used_txids", {})
            return gs
        except Exception:
            pass
    return GlobalState()

def save_state(gs: GlobalState) -> None:
    serial = {
        "chats": {
            cid: {
                "date": st.date,
                "rate": st.rate,
                "opening_usdt": st.opening_usdt,
                "usdt_logs": [li.__dict__ for li in st.usdt_logs],
                "inr_logs": [li.__dict__ for li in st.inr_logs],
                "whitelisted": st.whitelisted,
                "ur_counter": st.ur_counter,
                "ip_counter": st.ip_counter,
            }
            for cid, st in gs.chats.items()
        },
        "used_txids": gs.used_txids,
    }
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(serial, f, ensure_ascii=False, indent=2)

GLOBAL = load_state()

def get_chat_state(chat_id: int) -> ChatState:
    cid = str(chat_id)
    if cid not in GLOBAL.chats:
        GLOBAL.chats[cid] = ChatState()
    st = GLOBAL.chats[cid]
    # If date changed (new day), auto-rollover
    if st.date != today_str():
        perform_rollover_for_chat(st)
    return st

# ====== Helpers ======
def is_admin(context: ContextTypes.DEFAULT_TYPE, chat: Chat, user_id: int) -> bool:
    # PTB requires async; we handle via cached chat_administrators
    # Will be used inside async handlers; this is a placeholder signature.
    return False

def validate_txid(txid: str) -> bool:
    # Simple sanity check: alphanumeric, length between 20 and 128
    if not txid: return False
    t = txid.strip()
    if not (20 <= len(t) <= 128): return False
    return all(ch.isalnum() for ch in t)

def calc_totals(st: ChatState) -> Dict[str, float]:
    total_usdt_today = sum(x.amount for x in st.usdt_logs)
    total_inr_today = sum(x.amount for x in st.inr_logs)
    total_usdt_cumulative = st.opening_usdt + total_usdt_today
    usdt_value_in_inr = total_usdt_cumulative * st.rate
    remaining_usdt = total_usdt_cumulative
    remaining_inr = usdt_value_in_inr - total_inr_today
    return {
        "total_usdt_today": round(total_usdt_today, 2),
        "total_inr_today": round(total_inr_today, 2),
        "total_usdt_cumulative": round(total_usdt_cumulative, 2),
        "usdt_value_in_inr": round(usdt_value_in_inr, 2),
        "remaining_usdt": round(remaining_usdt, 2),
        "remaining_inr": round(remaining_inr, 2),
    }

def perform_rollover_for_chat(st: ChatState) -> None:
    # Carry forward remaining as opening for the new day
    totals = calc_totals(st)
    st.opening_usdt = totals["remaining_usdt"]
    st.usdt_logs.clear()
    st.inr_logs.clear()
    st.ur_counter = 0
    st.ip_counter = 0
    st.date = today_str()

def format_logs(st: ChatState) -> str:
    date_text = datetime.strptime(st.date, "%Y-%m-%d").strftime("%d %b %Y")
    lines = []
    lines.append(f"🧾 Transaction Logs as on {date_text}\n")
    lines.append("📌 USDT Received:")
    if st.usdt_logs:
        for li in st.usdt_logs:
            lines.append(f"{li.id}. [{li.time}] — **${li.amount:,.2f}**")
    else:
        lines.append("— None —")
    lines.append("\n📌 INR Paid:")
    if st.inr_logs:
        for li in st.inr_logs:
            lines.append(f"{li.id}. [{li.time}] — **₹{li.amount:,.2f}**")
    else:
        lines.append("— None —")
    return "\n".join(lines)

def format_summary(st: ChatState) -> str:
    date_text = datetime.strptime(st.date, "%Y-%m-%d").strftime("%d %b %Y")
    totals = calc_totals(st)
    lines = []
    lines.append(f"📊 Transaction Summary as on {date_text}\n")
    lines.append(f"📌 Exchange Rate           : ₹{st.rate:,.2f} per USDT")
    lines.append("📌 Opening Balance:")
    opening_inr = st.opening_usdt * st.rate
    lines.append(f"   • USDT                  : ${st.opening_usdt:,.2f}")
    lines.append(f"   • INR Value             : ₹{opening_inr:,.2f}\n")
    lines.append("📌 Totals:")
    lines.append(f"   • Total USDT Received   : ${totals['total_usdt_cumulative']:,.2f}")
    lines.append(f"   • Total INR Value       : ₹{totals['usdt_value_in_inr']:,.2f}")
    lines.append(f"   • Total INR Paid        : ₹{totals['total_inr_today']:,.2f}\n")
    lines.append("💰 Remaining Balance:")
    lines.append(f"   • USDT                  : ${totals['remaining_usdt']:,.2f}")
    lines.append(f"   • INR Value             : ₹{totals['remaining_inr']:,.2f}\n")
    lines.append("— — —")
    lines.append(format_logs(st))
    return "\n".join(lines)

def generate_pdf_report(st: ChatState) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    width, height = A4

    # Watermark
    c.saveState()
    c.setFont("Helvetica-Bold", 60)
    c.setFillGray(0.93)
    c.translate(width/2, height/2)
    c.rotate(45)
    c.drawCentredString(0, 0, WATERMARK_TEXT)
    c.restoreState()

    margin = 20 * mm
    x = margin
    y = height - margin

    def write_line(text, font="Helvetica", size=12, leading=16):
        nonlocal y
        c.setFont(font, size)
        c.drawString(x, y, text)
        y -= leading

    date_text = datetime.strptime(st.date, "%Y-%m-%d").strftime("%d %b %Y")
    write_line(f"📄 Report as on {date_text}", "Helvetica-Bold", 16, 22)
    write_line(f"📌 Exchange Rate           : ₹{st.rate:,.2f} per USDT")
    write_line("📌 Opening Balance:")
    write_line(f"   • USDT                  : ${st.opening_usdt:,.2f}")
    opening_inr = st.opening_usdt * st.rate
    write_line(f"   • INR Value             : ₹{opening_inr:,.2f}")
    write_line("")
    write_line("📌 USDT Received:")
    if st.usdt_logs:
        for li in st.usdt_logs:
            write_line(f"{li.id}. [{li.time}] — ${li.amount:,.2f}")
    else:
        write_line("— None —")
    write_line("")
    write_line("📌 INR Paid:")
    if st.inr_logs:
        for li in st.inr_logs:
            write_line(f"{li.id}. [{li.time}] — ₹{li.amount:,.2f}")
    else:
        write_line("— None —")
    write_line("")
    totals = calc_totals(st)
    write_line("📌 Totals:")
    write_line(f"   • Total USDT            : ${totals['total_usdt_cumulative']:,.2f}")
    write_line(f"   • USDT Value in INR     : ₹{totals['usdt_value_in_inr']:,.2f}")
    write_line(f"   • Total INR Paid        : ₹{totals['total_inr_today']:,.2f}")
    write_line("")
    write_line("💰 Remaining Balance:")
    write_line(f"   • USDT                  : ${totals['remaining_usdt']:,.2f}")
    write_line(f"   • INR Value             : ₹{totals['remaining_inr']:,.2f}")

    # Footer with wallets
    y = 20*mm
    c.setFont("Helvetica-Oblique", 9)
    c.drawString(margin, y, f"TRC20: {TRC20_ADDRESS}")
    c.drawRightString(width - margin, y, f"BEP20/ERC20: {BEP20_ERC20_ADDRESS}")

    c.showPage()
    c.save()
    return buf.getvalue()

# ====== Handlers ======
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    st = get_chat_state(chat.id)
    msg = (
        "👋 Welcome to Wealth Booster!\n"
        f"• TRC20: `{TRC20_ADDRESS}`\n"
        f"• BEP20/ERC20: `{BEP20_ERC20_ADDRESS}`\n\n"
        "Use /help to see commands."
    )
    await update.effective_message.reply_text(msg, parse_mode="Markdown")

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = (
        "🛠 Commands\n"
        "• /setrate <INR per USDT>\n"
        "• /setopening $<usdt>\n"
        "• /usdt $<amount> <TXID>\n"
        "• /paid ₹<amount>\n"
        "• /logs — show today's logs\n"
        "• /summary — full summary + logs\n"
        "• /report — PDF report\n"
        "• /edit <URxx|IPxx> <new amount>  (admin only)\n"
        "• /delete <URxx|IPxx>             (admin only)\n"
        "• /whitelist                      (admin only)\n"
        "• /welcome — post welcome message\n\n"
        "Notes:\n"
        "• TXIDs must be unique across all groups.\n"
        "• Daily rollover at 12:00 AM IST; 9:00 AM IST motivational message.\n"
        "• Screenshots/images are ignored."
    )
    await update.effective_message.reply_text(msg)

async def whitelist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    member = await context.bot.get_chat_member(chat.id, user.id)
    if member.status not in ("administrator", "creator"):
        return
    st = get_chat_state(chat.id)
    st.whitelisted = True
    save_state(GLOBAL)
    await post_welcome(chat.id, context)

async def post_welcome(chat_id: int, context: ContextTypes.DEFAULT_TYPE):
    msg = (
        "✅ This group is now whitelisted.\n\n"
        "Welcome to Wealth Booster — your USDT/INR accounting assistant.\n"
        f"Official contact for subscriptions: {OFFICIAL_TELEGRAM}"
    )
    await context.bot.send_message(chat_id, msg)

async def welcome(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await post_welcome(update.effective_chat.id, context)

async def setrate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    st = get_chat_state(chat.id)
    if not context.args:
        await update.effective_message.reply_text("Usage: /setrate <INR per USDT>")
        return
    try:
        rate = float(context.args[0])
        if rate <= 0:
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text("Please provide a valid positive number for rate.")
        return
    st.rate = rate
    save_state(GLOBAL)
    await update.effective_message.reply_text(f"✅ Exchange rate set to ₹{rate:,.2f} per USDT.")
    await send_logs_and_summary(chat.id, context)

async def setopening(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    st = get_chat_state(chat.id)
    if not context.args or not context.args[0].startswith("$"):
        await update.effective_message.reply_text("Usage: /setopening $<usdt>")
        return
    try:
        opening = float(context.args[0].replace("$",""))
        if opening < 0:
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text("Provide a valid non-negative USDT amount, e.g. /setopening $500")
        return
    st.opening_usdt = opening
    save_state(GLOBAL)
    await update.effective_message.reply_text(f"✅ Opening USDT set to ${opening:,.2f}.")
    await send_logs_and_summary(chat.id, context)

async def usdt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    st = get_chat_state(chat.id)

    parts = context.args
    if len(parts) < 2 or not parts[0].startswith("$"):
        await update.effective_message.reply_text("Usage: /usdt $<amount> <TXID>")
        return

    try:
        amt = float(parts[0].replace("$",""))
        if amt <= 0: raise ValueError
    except ValueError:
        await update.effective_message.reply_text("Invalid amount. Example: /usdt $500 ABC123...")
        return

    txid = " ".join(parts[1:]).strip()
    if not validate_txid(txid):
        await update.effective_message.reply_text("❌ Invalid TXID format. Please paste the correct alphanumeric TXID.")
        return

    # Global uniqueness
    if txid in GLOBAL.used_txids:
        await update.effective_message.reply_text("⛔ This TXID has already been used in another group or earlier — rejected.")
        return

    st.ur_counter += 1
    log_id = f"UR{st.ur_counter:02d}"
    li = LogItem(id=log_id, time=time_str(), amount=round(amt,2), txid=txid)
    st.usdt_logs.append(li)
    GLOBAL.used_txids[txid] = str(chat.id)
    save_state(GLOBAL)
    await update.effective_message.reply_text(f"✅ Logged USDT: {log_id} — ${amt:,.2f}")
    await send_logs_and_summary(chat.id, context)

async def paid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    st = get_chat_state(chat.id)

    parts = context.args
    if len(parts) < 1 or not parts[0].startswith("₹"):
        await update.effective_message.reply_text("Usage: /paid ₹<amount>")
        return
    try:
        amt = float(parts[0].replace("₹","").replace(",",""))
        if amt <= 0: raise ValueError
    except ValueError:
        await update.effective_message.reply_text("Invalid amount. Example: /paid ₹50000")
        return

    st.ip_counter += 1
    log_id = f"IP{st.ip_counter:02d}"
    li = LogItem(id=log_id, time=time_str(), amount=round(amt,2))
    st.inr_logs.append(li)
    save_state(GLOBAL)
    await update.effective_message.reply_text(f"✅ Logged INR Paid: {log_id} — ₹{amt:,.2f}")
    await send_logs_and_summary(chat.id, context)

async def logs_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    st = get_chat_state(chat.id)
    await update.effective_message.reply_text(format_logs(st), disable_web_page_preview=True)

async def summary_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    st = get_chat_state(chat.id)
    await update.effective_message.reply_text(format_summary(st), disable_web_page_preview=True)

async def report_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    st = get_chat_state(chat.id)
    pdf_bytes = generate_pdf_report(st)
    filename = f"Report_{st.date}.pdf"
    await update.effective_message.reply_document(document=pdf_bytes, filename=filename, caption="📄 Report generated.")

async def edit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    member = await context.bot.get_chat_member(chat.id, user.id)
    if member.status not in ("administrator", "creator"):
        return
    if len(context.args) < 2:
        await update.effective_message.reply_text("Usage: /edit <URxx|IPxx> <new amount>")
        return
    target_id = context.args[0].upper()
    try:
        new_amt = float(context.args[1].replace("$","").replace("₹","").replace(",",""))
    except ValueError:
        await update.effective_message.reply_text("Invalid amount.")
        return
    st = get_chat_state(chat.id)
    found = False
    for li in st.usdt_logs:
        if li.id == target_id:
            li.amount = round(new_amt,2)
            found = True
            break
    if not found:
        for li in st.inr_logs:
            if li.id == target_id:
                li.amount = round(new_amt,2)
                found = True
                break
    if not found:
        await update.effective_message.reply_text("ID not found.")
        return
    save_state(GLOBAL)
    await update.effective_message.reply_text(f"✅ Edited {target_id} to {new_amt:,.2f}.")
    await send_logs_and_summary(chat.id, context)

async def delete_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    member = await context.bot.get_chat_member(chat.id, user.id)
    if member.status not in ("administrator", "creator"):
        return
    if not context.args:
        await update.effective_message.reply_text("Usage: /delete <URxx|IPxx>")
        return
    target_id = context.args[0].upper()
    st = get_chat_state(chat.id)
    for i, li in enumerate(st.usdt_logs):
        if li.id == target_id:
            # free its TXID from global set (optional: keep used to prevent reuse)
            # We KEEP TXID reserved to prevent reuse across groups.
            st.usdt_logs.pop(i)
            save_state(GLOBAL)
            await update.effective_message.reply_text(f"🗑 Deleted {target_id}.")
            await send_logs_and_summary(chat.id, context)
            return
    for i, li in enumerate(st.inr_logs):
        if li.id == target_id:
            st.inr_logs.pop(i)
            save_state(GLOBAL)
            await update.effective_message.reply_text(f"🗑 Deleted {target_id}.")
            await send_logs_and_summary(chat.id, context)
            return
    await update.effective_message.reply_text("ID not found.")

async def send_logs_and_summary(chat_id: int, context: ContextTypes.DEFAULT_TYPE):
    st = get_chat_state(chat_id)
    await context.bot.send_message(chat_id, format_logs(st), disable_web_page_preview=True)
    await context.bot.send_message(chat_id, format_summary(st), disable_web_page_preview=True)

# Ignore screenshots/images
async def ignore_images(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Silently ignore per spec
    return

# ====== Jobs ======
async def daily_rollover_job(context: CallbackContext):
    # Run at 12:00 AM IST
    for cid, st in GLOBAL.chats.items():
        # Only rollover if not already today
        if st.date != today_str():
            perform_rollover_for_chat(st)
    save_state(GLOBAL)

async def morning_quote_job(context: CallbackContext):
    # 9:00 AM IST post to whitelisted groups
    idx = (int(datetime.now(IST).strftime("%j")) % len(MOTIVATION_QUOTES))  # rotate by day of year
    quote = MOTIVATION_QUOTES[idx]
    for cid, st in GLOBAL.chats.items():
        if st.whitelisted:
            try:
                await context.bot.send_message(int(cid), quote)
            except Exception:
                pass

# ====== Main ======
def main():
    app: Application = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .rate_limiter(AIORateLimiter())
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("whitelist", whitelist))
    app.add_handler(CommandHandler("welcome", welcome))
    app.add_handler(CommandHandler("setrate", setrate))
    app.add_handler(CommandHandler("setopening", setopening))
    app.add_handler(CommandHandler("usdt", usdt))
    app.add_handler(CommandHandler("paid", paid))
    app.add_handler(CommandHandler("logs", logs_cmd))
    app.add_handler(CommandHandler("summary", summary_cmd))
    app.add_handler(CommandHandler("report", report_cmd))
    app.add_handler(CommandHandler("edit", edit_cmd))
    app.add_handler(CommandHandler("delete", delete_cmd))

    # Ignore screenshots/photos/doc images
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, ignore_images))

    # Jobs: schedule at IST times
    jq = app.job_queue
    jq.run_daily(daily_rollover_job, time=time(hour=0, minute=0, tzinfo=IST), name="rollover")
    jq.run_daily(morning_quote_job, time=time(hour=9, minute=0, tzinfo=IST), name="morning_quote")

    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
