"""
Общее состояние между userbot.py и bot.py.
Импортируется обоими модулями.
"""
from telethon import TelegramClient

# user_id -> запущенный TelegramClient юзербота
userbot_clients: dict[int, TelegramClient] = {}

# Telethon-нотифаер (используется при запуске через run.py)
notifier: TelegramClient | None = None

# aiogram Bot (используется при запуске через bot.py)
aiogram_bot = None
