"""
Управление списком допущенных пользователей.
Хранится в users.json рядом с data.json.
"""

import json
from pathlib import Path

USERS_FILE = Path("users.json")


def load_users() -> dict:
    """Возвращает {'allowed': [user_id, ...]}"""
    try:
        with open(USERS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"allowed": []}


def save_users(data: dict):
    with open(USERS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def get_allowed() -> list[int]:
    return load_users().get("allowed", [])


def is_allowed(user_id: int) -> bool:
    from config import cfg
    if user_id in cfg.admins:
        return True
    return user_id in get_allowed()


def add_user(user_id: int) -> bool:
    """Добавляет пользователя. Возвращает False если уже есть."""
    data = load_users()
    if user_id in data["allowed"]:
        return False
    data["allowed"].append(user_id)
    save_users(data)
    return True


def remove_user(user_id: int) -> bool:
    """Удаляет пользователя. Возвращает False если не был в списке."""
    data = load_users()
    if user_id not in data["allowed"]:
        return False
    data["allowed"].remove(user_id)
    save_users(data)
    return True
