# telegram-signal-copier-v2

Telegram signal copier for MetaTrader 5. In **PipCommander mode**, Google Gemini interprets every new message from a Telegram channel and the bot executes the resulting trading actions on MT5.

## Features

- Telegram listener with a 0.5s poller and initial "mark old messages as seen" scan
- Any number of Telegram channels: `CANAL_1_ID`, `CANAL_2_ID` and `EXTRA_CHANNELS`
- Gemini intent extraction for entries, TP/SL, partial closes and re-entries
- Stacked entries: the authorized lot is split into legs (e.g. 0.05 -> 5 x 0.01)
  so partial closes can take whole legs off; the sum never exceeds the risk cap
- Versioned prompts (`prompts/`), strict action schema and optional shadow mode
- Deterministic risk guards (kill switch, spread, max positions, 24h loss limit)
- MT5 execution with resync, orphan detection, DCA, risk-based sizing and reconciliation
- Startup recovery: adopts open positions/pending orders and reconciles order
  intents that were sent but whose result was never recorded (crash/reboot safe)
- Auto-restarting watcher that pulls new commits and uploads session data
- Notifications through Telethon or the Telegram Bot API

## Requirements

- Windows with an MT5 terminal already logged in to the trading account
- Python 3.11+ (tested with Python 3.13)
- Telegram API credentials from <https://my.telegram.org>
- A Google Gemini API key from <https://aistudio.google.com/apikey>

## Setup

1. Install dependencies:

   ```powershell
   python -m pip install -r requirements.txt
   ```

2. Create a local `.env` file:

   ```powershell
   python tools/setup_env.py
   ```

   The script asks for Telegram, Gemini and MT5 credentials and writes them to
   `.env`. That file is ignored by Git and must never be committed.

3. Edit `.env` and set at least these values:

   | Variable | Purpose |
   | --- | --- |
   | `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_PHONE` | Telegram user account |
   | `CANAL_1_ID` | Source channel ID (negative ID); `CANAL_2_ID=0` disables channel 2 |
   | `EXTRA_CHANNELS` | More channels as `name:chat_id:mode`, comma separated (`ai`, `legacy` or `shadow`) |
   | `GOOGLE_API_KEY` | Gemini API key |
   | `AI_INTENT_MODE=1` | Enable PipCommander interpretation of every message |
   | `AI_MODEL` | Gemini model, default `gemini-2.5-flash-lite` |
   | `AI_DRY_RUN=1` | Set to `0` only when ready to place real trades |
   | `AI_MIN_CONFIDENCE=0.85` | Minimum Gemini confidence before acting |
   | `AI_PROMPT_VERSION` | Prompt file in `prompts/`, default `pipcommander_v1` |
   | `AI_SHADOW_MODE=1` | Classify and journal without executing |
   | `MAX_OPEN_POSITIONS` | Hard cap on the bot's open positions (`0` = unlimited) |
   | `MAX_DAILY_LOSS_PERCENT` | Rolling 24h realized-loss stop (default 3%) |
   | `MAX_SPREAD_USD` | Maximum allowed spread before blocking entries |
   | `STACKING_ENABLED=1` | Split each authorized lot into several legs |
   | `STACK_MAX_LEGS` | Maximum number of legs per stacked entry |
   | `STACK_LEG_MIN_LOT` / `STACK_LEG_MAX_LOT` | Per-leg bounds (`0` = broker min / no max) |
   | `KILL_SWITCH_FILE` | If this file exists, no new entries are allowed |
   | `MT5_SYMBOL` | Broker symbol, default `XAUUSD-ECNc` |
   | `MT5_SKIP_LOGIN=1` | Reuse the account already logged in to the open terminal |
   | `RISK_PERCENT` | Risk used by AI mode to size lots |
   | `NOTIFY_CHAT_ID` | Where notifications are sent; `me` sends to your saved messages |

   See `.env.example` for all supported options.

4. Run the bot.

   Recommended on Windows:

   ```powershell
   ./run_bot.bat
   ```

   Or directly:

   ```powershell
   python tools/run_bot_watch.py   # auto-restart + data upload
   python main.py                  # single process, no watcher
   ```

## Logs and runtime data

- `logs/bot_runtime.log` — console output when launched with `run_bot.bat`
- `logs/bot_watch.out.log`, `logs/bot_watch.err.log` — output when launched directly
- Tracked data: `data/trade_events.jsonl`, `data/trade_journal.csv` and their `_TEST` versions
- Ignored: `.env`, `*.session`, `*.session-journal`, logs, backups and large tick caches

The watcher checks `origin/main` every 60 seconds. When it sees a new commit it
stops the bot, uploads session data, pulls with `--ff-only` and relaunches.

## Tests

```powershell
python -m pytest -q
```

Do not run the test suite against the live `data/` files while the bot is running
unless you snapshot and restore them first.

## Security notes

- Never commit `.env`, `*.session`, API keys, phone numbers or MT5 credentials.
- `.env.example` is intentionally blank for sensitive values.
- Internal analysis notes and private design documents are intentionally excluded
  from this public repository.
- Channel IDs are read from `.env`, not hardcoded in source.
