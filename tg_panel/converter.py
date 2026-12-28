"""
Конвертация Telegram-сессий в формат Pyrogram (session string).

Поддерживается:
  - Telethon .session (SQLite) -> Pyrogram session string
  - Свежий вход через Pyrogram (см. login.py) -> session string

Важно: конвертировать имеет смысл ТОЛЬКО свои аккаунты. Session string даёт
полный доступ к аккаунту, поэтому храни его как пароль.
"""

from __future__ import annotations

import base64
import sqlite3
import struct
from pathlib import Path

# Формат строки сессии Pyrogram v2:
#   dc_id (B), api_id (I), test_mode (?), auth_key (256s), user_id (Q), is_bot (?)
SESSION_STRING_FORMAT = ">BI?256sQ?"


def pack_session_string(
    dc_id: int,
    api_id: int,
    auth_key: bytes,
    user_id: int = 0,
    is_bot: bool = False,
    test_mode: bool = False,
) -> str:
    """Собрать Pyrogram session string из компонентов.

    user_id можно оставить 0 — Pyrogram дозаполнит self при первом коннекте.
    """
    if len(auth_key) != 256:
        raise ValueError(f"auth_key должен быть 256 байт, получено {len(auth_key)}")
    packed = struct.pack(
        SESSION_STRING_FORMAT,
        dc_id,
        int(api_id),
        bool(test_mode),
        auth_key,
        int(user_id),
        bool(is_bot),
    )
    return base64.urlsafe_b64encode(packed).decode().rstrip("=")


def telethon_to_pyrogram(telethon_session_path: str | Path, api_id: int) -> str:
    """Прочитать .session Telethon и выдать Pyrogram session string.

    api_id нужен твой собственный (тот, под которым аккаунт логинился/будет
    работать) — он зашивается в строку.
    """
    path = Path(telethon_session_path)
    if not path.exists():
        raise FileNotFoundError(path)

    conn = sqlite3.connect(str(path))
    try:
        row = conn.execute(
            "SELECT dc_id, auth_key FROM sessions LIMIT 1"
        ).fetchone()
    finally:
        conn.close()

    if not row:
        raise ValueError("В .session нет записи sessions (пустая/битая сессия)")

    dc_id, auth_key = row
    if isinstance(auth_key, str):
        auth_key = auth_key.encode("latin-1")
    return pack_session_string(dc_id=dc_id, api_id=api_id, auth_key=bytes(auth_key))


def inspect_session_string(session_string: str) -> dict:
    """Разобрать строку обратно в поля (для проверки/отладки)."""
    pad = "=" * (-len(session_string) % 4)
    raw = base64.urlsafe_b64decode(session_string + pad)
    dc_id, api_id, test_mode, auth_key, user_id, is_bot = struct.unpack(
        SESSION_STRING_FORMAT, raw
    )
    return {
        "dc_id": dc_id,
        "api_id": api_id,
        "test_mode": test_mode,
        "user_id": user_id,
        "is_bot": is_bot,
        "auth_key_len": len(auth_key),
    }
