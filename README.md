# ChatWarden

A Telegram bot that keeps spam and scams out of group chats. It is built for Ukrainian- and Russian-speaking communities: a small text classifier trained on typical "easy money", crypto, casino and begging messages runs inside the bot, and an optional AI check gives a second opinion on messages the classifier is unsure about.

## What it does

- **Deletes scam messages and bans the sender**, using the classifier and, if enabled, Cloudflare Workers AI.
- **Bans newcomers who post links, @mentions or forwarded messages.**
- **Blocks posts made on behalf of outside channels.** The group itself and its linked channel are allowed.
- **Sees through common tricks**, such as emoji stuffing, Latin letters mixed into Cyrillic words and invisible characters.
- **Learns from admins.** Reply to a missed spam message with `/train` and the model retrains right away.
- **Checks edited messages** as well as new ones.

## How a message is checked

1. A post from an outside channel is deleted and the channel is banned.
2. Bots, group admins, messages without text or a caption, and messages starting with `/` are skipped.
3. Members with 10 or more accepted messages are trusted and skipped. The count is shared across all groups the bot is in.
4. A forwarded message, link or @mention from anyone else leads to deletion and a ban.
5. The classifier gives the text a spam probability. Above 0.65 counts as spam.
6. If the probability is between 0.3 and 0.9 and the text has at least 12 letters, the AI is asked, and its answer replaces the classifier's. If the AI is off or unavailable, the classifier decides.

Spam is deleted and its author is banned. Any other message adds one to the author's count.

## Commands

All commands work in groups and only for admins.

| Command | What it does |
| --- | --- |
| `/train` (as a reply) | Deletes the message, bans its author or channel, and retrains the model on its text. Limited to once every 30 seconds per admin. Messages from other admins are left alone. |
| `/test` (as a reply) | Shows the spam probability, the AI verdict and the cleaned text. Takes no action. |
| `/stats` | Shows the number of tracked and trusted users, the number of learned examples, and whether the AI is on. |

## Getting started

You need Python 3.12 or newer and a bot token from [@BotFather](https://t.me/BotFather).

```bash
git clone https://github.com/artchaoos/ChatWarden1.git
cd ChatWarden1
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

export BOT_TOKEN="your-token"   # Windows PowerShell: $env:BOT_TOKEN="your-token"
python bot.py
```

Then add the bot to your group and make it an admin with permission to **delete messages** and **ban users**.

Run only one copy of the bot per token, because it receives updates by long polling.

## Configuration

Settings are read from environment variables. The bot does not load `.env` files by itself.

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `BOT_TOKEN` | Yes | | Telegram bot token |
| `DATABASE_URL` | No | | Postgres connection string. Without it, the bot uses SQLite |
| `DB_PATH` | No | `bot.db` | Path to the SQLite file |
| `CF_ACCOUNT_ID` | No | | Cloudflare account ID, needed for the AI check |
| `CF_API_TOKEN` | No | | Cloudflare API token with access to Workers AI, needed for the AI check |
| `CF_MODEL` | No | `@cf/google/gemma-4-26b-a4b-it` | Workers AI model |
| `CF_API_BASE` | No | `https://api.cloudflare.com/client/v4` | Cloudflare API address |
| `PORT` | No | `10000` | Port of the health check server |

### Storage

The database keeps each user's message count and the examples added with `/train`. Tables are created automatically.

On hosts with a temporary disk, such as Render, set `DATABASE_URL`, or this data will be lost on restart. The Postgres storage is tuned for [Neon](https://neon.tech): it connects only when needed and saves counts every 15 minutes, so the database can go to sleep.

### AI check

Set both `CF_ACCOUNT_ID` and `CF_API_TOKEN` to turn it on. Only the message text is sent to Cloudflare, without names or IDs. After an error the check pauses for a minute, and after the daily free limit runs out it pauses until 00:00 UTC.

## Deployment

Install with `pip install -r requirements.txt` and start with `python bot.py`. The bot also answers `Bot is alive!` at `/` on `PORT`, which works for hosting health checks and uptime monitors.

## Project structure

| File | Purpose |
| --- | --- |
| `bot.py` | Message filter, commands and startup |
| `train.py` | Training examples, text cleanup and the classifier |
| `ai.py` | Cloudflare Workers AI check |
| `storage.py` | SQLite and Postgres storage |

To improve the built-in model, add examples to `base_scam` or `normal_texts` in `train.py`. The model is trained at every start, so there is no model file to update.
