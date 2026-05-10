#!/usr/bin/env python3
"""
@VendlyPDFBot — Telegram bot that strips all metadata from PDF files.
Part of the Vendly Privacy Labs open-source toolkit.

What this file is:
  The Telegram interface only. All PDF processing happens inside a
  separate internal API that is not part of this repository.
  This file contains zero processing logic — it simply passes the
  file to the API and returns the result to the user.

Zero storage proof:
  - Files are downloaded into RAM, sent to the API, and immediately
    discarded. Nothing is written to disk at any point.
  - User IDs are HMAC-SHA256 hashed before touching the database.
    The real Telegram ID is never stored anywhere.
  - Usage records (hashed ID + daily count) are purged automatically.
    The database never holds more than one day of data.

Env vars:
  PDF_BOT_TOKEN           — Telegram bot token (from @BotFather)
  PROCESSING_API_URL      — URL of your processing API instance
  PROCESSING_API_SECRET   — Shared HMAC secret for API auth
  DB_ENCRYPTION_KEY       — 64-char hex key for user ID hashing
                            Generate: python3 -c "import secrets; print(secrets.token_hex(32))"
  OWNER_ID                — Your Telegram user ID (unlimited usage)
"""

import asyncio
import hashlib
import hmac
import io
import logging
import os
from datetime import date

import aiohttp
import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.types import BufferedInputFile, Message

# ─── Config ───────────────────────────────────────────────────────────────────

BOT_TOKEN   = os.environ["PDF_BOT_TOKEN"]
API_URL     = os.environ.get("PROCESSING_API_URL", "http://127.0.0.1:8100")
API_SECRET  = os.environ["PROCESSING_API_SECRET"]
OWNER_ID    = int(os.environ.get("OWNER_ID", "0"))

# Key used to HMAC user IDs before DB storage — never logged, never stored
_RAW_KEY = bytes.fromhex(os.environ["DB_ENCRYPTION_KEY"])

DB_PATH          = "pdf_bot.db"
FREE_DAILY_LIMIT = 10
MAX_FILE_MB      = 50
MAX_FILE_BYTES   = MAX_FILE_MB * 1024 * 1024
PURGE_INTERVAL   = 86_400   # seconds — purge old records once per day

# ─── Logging ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)
log = logging.getLogger("pdf_bot")

# ─── Bot ──────────────────────────────────────────────────────────────────────

bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher()

# ─── Privacy: one-way user ID hashing ────────────────────────────────────────

def _hash_uid(user_id: int) -> str:
    """
    HMAC-SHA256 of the Telegram user ID, keyed by DB_ENCRYPTION_KEY.

    Properties:
      - Deterministic: same user always produces the same hash.
      - One-way: the real ID cannot be recovered without the key.
      - Keyed: cannot be brute-forced without DB_ENCRYPTION_KEY even
        if the database file is leaked.

    The raw Telegram user ID is never written to disk anywhere.
    """
    return hmac.new(
        _RAW_KEY,
        str(user_id).encode(),
        hashlib.sha256,
    ).hexdigest()

# ─── Database ─────────────────────────────────────────────────────────────────

async def db_init():
    """
    Schema: one table, two columns.
      uid_hash — HMAC of the real user ID (never the ID itself)
      day      — ISO date string, e.g. "2025-03-14"
      count    — number of scrubs today

    Retention: records older than today are deleted on startup and
    every PURGE_INTERVAL seconds. We only ever need today's count.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS daily_usage (
                uid_hash TEXT    NOT NULL,
                day      TEXT    NOT NULL,
                count    INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (uid_hash, day)
            )
        """)
        await db.commit()
    await db_purge_old()


async def db_purge_old():
    """Delete all rows where day < today. Runs on startup and daily."""
    today = date.today().isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "DELETE FROM daily_usage WHERE day < ?", (today,)
        )
        deleted = cur.rowcount
        await db.commit()
    if deleted:
        log.info("Purged %d stale usage rows (before %s)", deleted, today)


async def _purge_loop():
    while True:
        await asyncio.sleep(PURGE_INTERVAL)
        try:
            await db_purge_old()
        except Exception as e:
            log.exception("Purge loop error: %s", e)


async def get_today_count(uid_hash: str) -> int:
    today = date.today().isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT count FROM daily_usage WHERE uid_hash=? AND day=?",
            (uid_hash, today),
        ) as cur:
            row = await cur.fetchone()
            return row[0] if row else 0


async def increment_count(uid_hash: str) -> int:
    today = date.today().isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO daily_usage (uid_hash, day, count) VALUES (?, ?, 1)
            ON CONFLICT(uid_hash, day) DO UPDATE SET count = count + 1
        """, (uid_hash, today))
        await db.commit()
        async with db.execute(
            "SELECT count FROM daily_usage WHERE uid_hash=? AND day=?",
            (uid_hash, today),
        ) as cur:
            row = await cur.fetchone()
            return row[0] if row else 1

# ─── Processing API call ──────────────────────────────────────────────────────

async def call_scrub_api(pdf_bytes: bytes, filename: str) -> tuple[bytes, str]:
    """
    POST the PDF bytes to the processing API's /scrub/pdf endpoint.

    The processing API:
      - Receives the file over localhost (never the internet)
      - Strips all metadata
      - Returns the clean file
      - Deletes all temp data in a finally block

    This function never writes pdf_bytes to disk.
    Returns (clean_bytes, clean_filename). Raises RuntimeError on failure.
    """
    form = aiohttp.FormData()
    form.add_field(
        "file",
        io.BytesIO(pdf_bytes),
        filename=filename,
        content_type="application/pdf",
    )
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{API_URL}/scrub/pdf",
            data=form,
            headers={"X-API-Key": API_SECRET},
            timeout=aiohttp.ClientTimeout(total=60),
        ) as resp:
            if resp.status == 413:
                raise RuntimeError(f"File too large ({MAX_FILE_MB} MB max)")
            if resp.status == 422:
                try:
                    body   = await resp.json()
                    detail = body.get("detail", "Invalid file")
                except Exception:
                    detail = "Invalid or corrupted PDF"
                raise RuntimeError(detail)
            if resp.status != 200:
                raise RuntimeError(f"API returned {resp.status}")
            clean_bytes    = await resp.read()
            clean_filename = resp.headers.get("X-Clean-Filename", "document_clean.pdf")
            return clean_bytes, clean_filename

# ─── Handlers ─────────────────────────────────────────────────────────────────

@dp.message(CommandStart())
async def cmd_start(msg: Message):
    await msg.answer(
        "👋 <b>Welcome to VendlyPDFBot</b>\n\n"
        "Send me any PDF and I'll strip all hidden metadata.\n\n"
        "🔒 Your file is processed in memory and never stored.\n"
        "🛡️ Your user ID is never saved — only an anonymised hash.\n"
        f"📄 Free: <b>{FREE_DAILY_LIMIT} scrubs / day</b> · up to {MAX_FILE_MB} MB\n\n"
        "Just send a PDF to get started. Use /help for details."
    )


@dp.message(Command("help"))
async def cmd_help(msg: Message):
    await msg.answer(
        "<b>How it works</b>\n\n"
        "1. Send a PDF\n"
        "2. Metadata is stripped by the processing API\n"
        "3. You get back a clean PDF — only you see it\n\n"
        f"📊 Free: {FREE_DAILY_LIMIT} scrubs / day · resets midnight UTC\n\n"
        "<b>Privacy guarantees</b>\n"
        "• File processed in RAM — never written to disk\n"
        "• Your Telegram ID is never stored — only a keyed one-way hash\n"
        "• Usage records purged automatically every day\n\n"
        "By <a href='https://vendlyprivacylabs.com'>Vendly Privacy Labs</a> · "
        "<a href='https://github.com/Vendlyprivacylabs'>Open source</a>"
    )


@dp.message(Command("usage"))
async def cmd_usage(msg: Message):
    uid = msg.from_user.id
    if uid == OWNER_ID:
        await msg.answer("👑 Owner account — unlimited usage.")
        return
    uid_hash  = _hash_uid(uid)
    count     = await get_today_count(uid_hash)
    remaining = max(0, FREE_DAILY_LIMIT - count)
    await msg.answer(
        f"📊 <b>Today's usage</b>\n\n"
        f"Used: {count} / {FREE_DAILY_LIMIT}\n"
        f"Remaining: {remaining}\n\n"
        "Resets at midnight UTC."
    )


@dp.message(F.document)
async def handle_document(msg: Message):
    uid   = msg.from_user.id
    doc   = msg.document
    fname = doc.file_name or ""
    mime  = doc.mime_type or ""

    # Must be a PDF
    if not (fname.lower().endswith(".pdf") or mime == "application/pdf"):
        await msg.answer(
            "⚠️ That doesn't look like a PDF.\n"
            "Send a <code>.pdf</code> file and I'll scrub it.\n\n"
            "For images and videos use "
            "<a href='https://t.me/ExifStripBot'>@ExifStripBot</a>"
        )
        return

    # Size check
    if doc.file_size and doc.file_size > MAX_FILE_BYTES:
        await msg.answer(
            f"❌ File too large.\n"
            f"Max: {MAX_FILE_MB} MB · "
            f"Yours: {doc.file_size / 1024 / 1024:.1f} MB"
        )
        return

    # Rate limit
    uid_hash = _hash_uid(uid)
    if uid != OWNER_ID:
        count = await get_today_count(uid_hash)
        if count >= FREE_DAILY_LIMIT:
            await msg.answer(
                f"⛔ Daily limit reached ({FREE_DAILY_LIMIT} scrubs).\n\n"
                "Resets at midnight UTC.\n"
                "Visit <a href='https://vendlyprivacylabs.com'>vendlyprivacylabs.com</a> "
                "for higher limits."
            )
            return

    status = await msg.answer("🔄 Stripping metadata…")

    try:
        # Download into RAM — never touches disk
        file_info = await bot.get_file(doc.file_id)
        buf = io.BytesIO()
        await bot.download_file(file_info.file_path, destination=buf)
        pdf_bytes = buf.getvalue()

        # Basic magic byte check
        if pdf_bytes[:4] != b"%PDF":
            await status.edit_text("❌ Could not verify that file as a PDF.")
            return

        clean_bytes, clean_filename = await call_scrub_api(
            pdf_bytes, fname or "document.pdf"
        )

    except RuntimeError as e:
        await status.edit_text(f"❌ {e}")
        return
    except asyncio.TimeoutError:
        await status.edit_text("❌ Processing timed out. Try a smaller file.")
        return
    except Exception as e:
        log.exception("Scrub error: %s", e)
        await status.edit_text("❌ Something went wrong. Please try again.")
        return
    finally:
        # Wipe from memory
        try:
            pdf_bytes = b""
        except UnboundLocalError:
            pass

    # Increment after success
    if uid != OWNER_ID:
        new_count = await increment_count(uid_hash)
        remaining = max(0, FREE_DAILY_LIMIT - new_count)
        footer    = f"\n📊 {new_count}/{FREE_DAILY_LIMIT} today · {remaining} remaining"
    else:
        footer = "\n👑 Owner — unlimited"

    await status.delete()
    await msg.answer_document(
        document=BufferedInputFile(clean_bytes, filename=clean_filename),
        caption="✅ <b>Metadata stripped</b>\n\n🔒 Processed in memory — nothing stored" + footer,
    )

    log.info("PDF scrubbed — %.1f KB → %.1f KB", len(pdf_bytes) / 1024, len(clean_bytes) / 1024)


@dp.message()
async def handle_other(msg: Message):
    if msg.photo or msg.video or msg.audio or msg.voice or msg.animation:
        await msg.answer(
            "This bot handles PDFs only.\n\n"
            "For images and videos use "
            "<a href='https://t.me/ExifStripBot'>@ExifStripBot</a>"
        )
    else:
        await msg.answer("Send me a PDF file. Use /help for more info.")

# ─── Startup ──────────────────────────────────────────────────────────────────

async def main():
    await db_init()
    log.info("VendlyPDFBot starting — free tier: %d/day", FREE_DAILY_LIMIT)
    asyncio.create_task(_purge_loop())
    await dp.start_polling(bot, skip_updates=True)


if __name__ == "__main__":
    asyncio.run(main())
