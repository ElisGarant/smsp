"""
Единый модуль конфигурации.
Читает config.toml, валидирует и отдаёт типизированные значения.
"""

import sys
import tomllib
from pathlib import Path
from dataclasses import dataclass

CONFIG_PATH = Path(__file__).parent / "config.toml"


@dataclass(frozen=True)
class Config:
    api_id:       int
    api_hash:     str
    bot_token:    str
    owner_id:     int
    admins:       frozenset  # owner_id + все из [admins] в config.toml
    session_name: str
    data_file:    str


def load() -> Config:
    if not CONFIG_PATH.exists():
        print(
            f"[ERROR] Файл конфигурации не найден: {CONFIG_PATH}\n"
            "Скопируй config.toml.example → config.toml и заполни значения.",
            file=sys.stderr,
        )
        sys.exit(1)

    with open(CONFIG_PATH, "rb") as f:
        raw = tomllib.load(f)

    tg  = raw.get("telegram", {})
    st  = raw.get("storage",  {})

    errors = []
    api_id    = tg.get("api_id", 0)
    api_hash  = tg.get("api_hash", "")
    bot_token = tg.get("bot_token", "")
    owner_id  = tg.get("owner_id", 0)
    admins    = tg.get("admins", [])

    if not isinstance(api_id, int) or api_id == 0:
        errors.append("telegram.api_id — укажи числовой API ID с my.telegram.org/apps")
    if not api_hash or api_hash == "ВАШ_API_HASH":
        errors.append("telegram.api_hash — укажи API Hash с my.telegram.org/apps")
    if not bot_token or bot_token == "ВАШ_BOT_TOKEN":
        errors.append("telegram.bot_token — укажи токен бота от @BotFather")
    if not isinstance(owner_id, int) or owner_id == 0:
        errors.append("telegram.owner_id — укажи свой числовой Telegram ID (узнать у @userinfobot)")

    if errors:
        print("[ERROR] Заполни config.toml:\n" + "\n".join(f"  ✗ {e}" for e in errors), file=sys.stderr)
        sys.exit(1)

    # owner всегда является админом
    admin_set = frozenset([owner_id] + [int(a) for a in admins if str(a).isdigit()])

    return Config(
        api_id       = api_id,
        api_hash     = api_hash,
        bot_token    = bot_token,
        owner_id     = owner_id,
        admins       = admin_set,
        session_name = tg.get("session_name", "userbot"),
        data_file    = st.get("data_file", "data.json"),
    )


# Синглтон — загружается один раз при импорте
cfg = load()
