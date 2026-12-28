"""
Интерактивный вход в свой аккаунт и получение Pyrogram session string.

Запуск:
    python -m tg_panel.login

Телефон и код подтверждения (и 2FA-пароль, если включён) вводишь ТЫ сам —
панель и этот скрипт их не сохраняют. На выходе — session string, который
можно вставить в панель.
"""

from __future__ import annotations

import asyncio


async def interactive_login() -> str:
    try:
        from pyrogram import Client
    except ImportError as e:  # pragma: no cover
        raise SystemExit(
            "Нужен pyrogram: pip install -r requirements.txt"
        ) from e

    api_id = int(input("api_id: ").strip())
    api_hash = input("api_hash: ").strip()

    # in_memory=True — на диск ничего не пишем; Pyrogram сам спросит
    # телефон и код в консоли.
    async with Client(
        "login", api_id=api_id, api_hash=api_hash, in_memory=True
    ) as app:
        me = await app.get_me()
        session_string = await app.export_session_string()
        print("\n=== УСПЕХ ===")
        print(f"Аккаунт: {me.first_name} (@{me.username}) id={me.id}")
        print("\nSession string (храни как пароль):\n")
        print(session_string)
        return session_string


if __name__ == "__main__":
    asyncio.run(interactive_login())
