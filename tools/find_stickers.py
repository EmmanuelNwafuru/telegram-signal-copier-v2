"""
Automatically identifies which sticker is BUY and which is SELL
by looking at the text message that follows each sticker.
Updates the .env file directly.
"""
import asyncio
from telethon import TelegramClient
from dotenv import load_dotenv, set_key
import os

load_dotenv()
API_ID     = int(os.getenv("TELEGRAM_API_ID"))
API_HASH   = os.getenv("TELEGRAM_API_HASH")
CANAL_1_ID = int(os.getenv("CANAL_1_ID"))
ENV_FILE   = os.path.join(os.path.dirname(__file__), ".env")

async def main():
    client = TelegramClient("signal_session", API_ID, API_HASH)
    await client.connect()

    print("\nAnalyzing Channel 1 history...\n")

    # Load all messages (oldest first to analyze the sequence)
    messages = []
    async for msg in client.iter_messages(CANAL_1_ID, limit=300):
        messages.append(msg)
    messages.reverse()  # chronological

    sticker_direction = {}  # {sticker_id: "BUY" | "SELL"}

    for i, msg in enumerate(messages):
        if not msg.sticker:
            continue
        sid = msg.sticker.id
        if sid in sticker_direction:
            continue

        # Look for follow-up text in the next 5 messages
        for j in range(i + 1, min(i + 6, len(messages))):
            text = (messages[j].text or "").upper()
            if "BUY GOLD NOW" in text or "BUY GOLD" in text:
                sticker_direction[sid] = "BUY"
                break
            elif "SELL GOLD NOW" in text or "SELL GOLD" in text:
                sticker_direction[sid] = "SELL"
                break

    print("Result:")
    buy_id = sell_id = None
    for sid, direction in sticker_direction.items():
        print(f"  {direction}: {sid}")
        if direction == "BUY":
            buy_id = sid
        else:
            sell_id = sid

    if buy_id and sell_id:
        set_key(ENV_FILE, "CANAL1_BUY_STICKER_ID",  str(buy_id))
        set_key(ENV_FILE, "CANAL1_SELL_STICKER_ID", str(sell_id))
        print("\n✓ .env updated automatically.")
        print("  Restart the bot so Channel 1 becomes operational.")
    else:
        print("\n⚠ Could not determine the direction of some sticker.")
        print("  Review the history manually.")

    await client.disconnect()

asyncio.run(main())
