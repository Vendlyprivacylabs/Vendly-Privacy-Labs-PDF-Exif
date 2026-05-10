# Vendly PDF Privacy Bot

A Telegram bot that strips all metadata from PDF documents. Zero data stored. Free tier built in.

**Live bot: [@VendlyPDFBot](https://t.me/VendlyPDFBot)**  
**By [Vendly Privacy Labs](https://vendlyprivacylabs.com)**

---

## What it does

Removes hidden metadata from PDF files before you share them — author name, creator software, timestamps, edit history, embedded file attachments, and more. The clean PDF is sent back only to you. No one else sees the file or its contents.

---

## Commands

| Command | Description |
|---|---|
| `/start` | Introduction and quick start |
| `/help` | Full explanation of what gets stripped |
| `/usage` | Check today's usage and remaining allowance |

---

## Zero storage architecture

```
User sends PDF
      │
      ▼
File downloaded to bot
process memory (RAM only)
      │
      ▼
File POSTed to processing API
over localhost — never the internet
      │
      ▼
API strips metadata,
returns clean file
      │
      ▼
Clean PDF sent back to user
(only they see it)
      │
      ▼
Original bytes discarded
Nothing retained anywhere
```

The bot never writes files to disk. The PDF lives only in RAM for the duration of the request — typically under two seconds — then it's gone.

---

## Privacy model

### User ID hashing

The free tier tracks daily usage per user. However, the real Telegram user ID is **never stored**. Before touching the database, the ID is passed through HMAC-SHA256 keyed by `DB_ENCRYPTION_KEY`:

```python
hmac.new(key, str(user_id).encode(), hashlib.sha256).hexdigest()
```

Properties:
- **Deterministic** — same user always produces the same hash (needed for lookups)
- **One-way** — the real ID cannot be recovered from the hash
- **Keyed** — cannot be brute-forced without `DB_ENCRYPTION_KEY`, even with the database file

The database schema contains only `uid_hash`, `day`, and `count`. Never a real user ID.

### Automatic purge

Records older than today are deleted on startup and every 24 hours via a background task. The database never holds more than one day of data, and even that data contains only anonymised hashes.

---

## Free tier

| Limit | Value |
|---|---|
| Scrubs per day | 10 |
| Max file size | 50 MB |
| Reset time | Midnight UTC |

Limits reset automatically. No account or payment required.

---

## Self-hosting

### Requirements

- Python 3.10+
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- A running instance of the [Vendly Processing API](https://github.com/Vendlyprivacylabs)

### Install

```bash
git clone https://github.com/Vendlyprivacylabs/Vendly-Privacy-Labs-pdf-bot
cd Vendly-Privacy-Labs-pdf-bot
pip install -r requirements.txt
```

### Configure

Create a `.env` file:

```
PDF_BOT_TOKEN=your_bot_token_here
PROCESSING_API_URL=http://127.0.0.1:8100
PROCESSING_API_SECRET=your_api_secret_here
OWNER_ID=your_telegram_user_id_here

# Generate with: python3 -c "import secrets; print(secrets.token_hex(32))"
DB_ENCRYPTION_KEY=your_64_char_hex_key_here
```

### Run

```bash
python bot.py
```

---

## Architecture note

This repository contains the Telegram interface only. The PDF processing logic runs inside a separate internal API that is not published here — that is where our competitive advantage lives.

What this repo proves is the **privacy architecture**: how files are handled in memory, how user IDs are anonymised before storage, and how usage records are automatically purged. Anyone can audit that the bot itself stores nothing identifiable.

---

## License

MIT — free to use, modify and self-host.

---

*Part of the [Vendly Privacy Labs](https://vendlyprivacylabs.com) open source toolkit.*
