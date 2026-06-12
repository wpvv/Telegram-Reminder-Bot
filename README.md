# Self-Hosted Telegram Reminder Bot

A private, Docker-based replacement for Skeddy. All data stays on your machine.

## Files

```
.
├── bot.py               # Bot logic
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── .env.example         # Copy to .env and fill in
```

## Setup

### 1. Create a Telegram bot

1. Open Telegram and message [@BotFather](https://t.me/botfather)
2. Send `/newbot` and follow the prompts
3. Copy the **bot token** (looks like `123456:ABCdef...`)

### 2. Get your Chat ID

1. Message [@userinfobot](https://t.me/userinfobot) on Telegram
2. It will reply with your **Chat ID** (a number like `987654321`)

### 3. Configure

```bash
cp .env.example .env
nano .env   # fill in BOT_TOKEN, ALLOWED_CHAT_ID, TIMEZONE, OLLAMA_URL
```

Example `.env`:
```
BOT_TOKEN=123456:ABCdef...
ALLOWED_CHAT_ID=987654321
TIMEZONE=Europe/Amsterdam
OLLAMA_URL=http://192.168.1.1:11434
OLLAMA_MODEL=tinyllama
```

> **Ollama:** `OLLAMA_URL` should point to your Ollama host (IP or hostname + port 11434).
> If left empty the bot falls back to regex-only date parsing without LLM assistance.

### 4. Deploy

**Option A — External Ollama** (set `OLLAMA_URL` in `.env` to your host):
```bash
docker compose up -d --build
```

**Option B — Bundled Ollama** (no `OLLAMA_URL` needed, starts Ollama as a sidecar):
```bash
docker compose --profile ollama up -d --build
```

Pull the model once after first start:
```bash
docker exec ollama ollama pull tinyllama
```

Check logs:
```bash
docker compose logs -f
```

---

## Usage

Just send natural language to your bot:

### Reminders

| Message | What happens |
|---|---|
| `remind me in 30 minutes to stretch` | Fires in 30 min |
| `remind me tomorrow at 9am to call the dentist` | Fires next day at 09:00 |
| `remind me on Friday at 18:00 to buy groceries` | Fires that Friday at 18:00 |
| `remind me in 2 hours to take medication` | Fires in 2 hours |

### Lists

Keep named lists (groceries, packing, books to read, …). The LLM figures out the
list name and the item from your message:

| Message | What happens |
|---|---|
| `add milk to my groceries list` | Adds *milk* to **groceries** (creates it if needed) |
| `groceries: eggs and bread` | Adds *eggs and bread* to **groceries** |
| `create a new list called packing` | Makes an empty **packing** list |
| `show me my groceries list` | Lists the items in **groceries** |
| `what lists do I have` | Shows all your lists with item counts |
| `clear the groceries list` | Empties **groceries** but keeps the list |
| `delete my packing list` | Removes the **packing** list entirely |

List names are case-insensitive. Adding an item to an unknown list creates it
automatically.

### Commands

| Command | Description |
|---|---|
| `/list` | Show all upcoming reminders with their IDs |
| `/cancel <job_id>` | Cancel a specific reminder |
| `/lists` | Show all your lists with item counts |
| `/show <name>` | Show the items in a list |
| `/newlist <name>` | Create an empty list |
| `/clearlist <name>` | Remove all items from a list (keep the list) |
| `/deletelist <name>` | Delete a list entirely |
| `/help` | Show usage instructions |

> **Note:** `/list` shows reminders; `/lists` shows your lists.

---

## Data & Persistence

- Reminders **and lists** are stored in a **SQLite database** inside a Docker named volume (`bot-data`)
- The scheduler also persists jobs there — reminders **survive container restarts**
- To back up: `docker run --rm -v reminder-bot_bot-data:/data -v $(pwd):/backup alpine tar czf /backup/reminders-backup.tar.gz /data`

## Security

- The bot **only responds to your chat ID** (set via `ALLOWED_CHAT_ID`)
- Anyone else messaging the bot gets silently ignored
- Keep your `.env` out of version control (add it to `.gitignore`)

## Updating

```bash
docker compose pull   # if using a base image update
docker compose up -d --build
```
