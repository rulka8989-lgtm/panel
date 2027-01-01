"""
Telegram-бот управления панелью.

Запуск: APP в server_run.sh поднимает его автоматически, если задан bot_token.
Вручную: python -m tg_panel.bot

Доступ только у владельца (bot_owner_id из настроек). Токен — от @BotFather.
api_id/api_hash берутся из общих настроек панели.
"""

from __future__ import annotations

import asyncio

from . import analytics
from .store import Store

store = Store()
_states: dict = {}   # uid -> {"step": ..., ...}


def _api():
    aid = store.get_setting("api_id")
    ah = store.get_setting("api_hash")
    return (int(aid) if aid and aid.isdigit() else None), (ah or None)


def _owner():
    o = store.get_setting("bot_owner_id")
    return int(o) if o and o.isdigit() else None


def _menu():
    from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Статус", callback_data="status"),
         InlineKeyboardButton("🔄 Проверить все", callback_data="check")],
        [InlineKeyboardButton("➕ Добавить аккаунт", callback_data="add")],
        [InlineKeyboardButton("📋 Список аккаунтов", callback_data="list")],
        [InlineKeyboardButton("💾 Бэкап сейчас", callback_data="backup")],
    ])


def make_backup() -> tuple:
    """Выгрузить все аккаунты (session string + метаданные) в JSON-файл для восстановления."""
    import json
    import os
    import tempfile
    import time
    data = []
    for a in store.list_accounts():
        conn = store.get_connection(a.id)
        api_id = api_hash = ss = None
        if conn:
            api_id, api_hash, ss, _ = conn
        data.append({
            "label": a.label, "group": a.group_label, "username": a.username,
            "tg_user_id": a.tg_user_id, "api_id": api_id, "api_hash": api_hash,
            "session_string": ss, "proxy": a.proxy,
        })
    path = os.path.join(tempfile.gettempdir(), "accounts_backup_" + time.strftime("%Y%m%d_%H%M") + ".json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return path, len(data)


def main():
    token = store.get_setting("bot_token")
    if not token:
        print("[bot] нет bot_token — бот не запускается")
        return
    api_id, api_hash = _api()
    if not api_id or not api_hash:
        print("[bot] нет api_id/api_hash — задай их в веб-панели, затем перезапусти")
        return

    from pyrogram import Client, filters

    app = Client("tgpanel_bot", api_id=api_id, api_hash=api_hash,
                 bot_token=token, in_memory=True)

    def allowed(obj) -> bool:
        owner = _owner()
        uid = obj.from_user.id if getattr(obj, "from_user", None) else None
        return owner is not None and uid == owner

    @app.on_message(filters.command("id"))
    async def cmd_id(c, m):
        await m.reply(
            f"Твой user_id: `{m.from_user.id}`\n\n"
            "Впиши его в веб-панели (раздел «Управление через Telegram-бота») "
            "и перезапусти — тогда появится доступ к управлению."
        )

    @app.on_message(filters.command("start"))
    async def cmd_start(c, m):
        if not allowed(m):
            await m.reply("Нет доступа. Отправь /id и впиши свой user_id в веб-панели.")
            return
        await m.reply("Панель диспетчера Telegram. Выбери действие:", reply_markup=_menu())

    @app.on_message(filters.command("cancel"))
    async def cmd_cancel(c, m):
        _states.pop(m.from_user.id, None)
        await m.reply("Отменено.", reply_markup=_menu())

    @app.on_message(filters.command("backup"))
    async def cmd_backup(c, m):
        if not allowed(m):
            return
        try:
            path, n = make_backup()
            await m.reply_document(path, caption=f"💾 Бэкап: {n} аккаунтов.")
        except Exception as e:  # noqa: BLE001
            await m.reply(f"Ошибка бэкапа: {e}")

    @app.on_callback_query()
    async def on_cb(c, q):
        if not allowed(q):
            await q.answer("Нет доступа", show_alert=True)
            return
        data = q.data
        if data == "status":
            a = store.list_accounts()
            ready = sum(1 for x in a if x.status == "ready")
            dead = sum(1 for x in a if x.status == "dead")
            await q.message.reply(f"Всего: {len(a)}\nЖивых: {ready}\nМёртвых: {dead}")
            await q.answer()
        elif data == "check":
            await q.answer("Проверяю...")
            a = store.list_accounts()
            if not a:
                await q.message.reply("Аккаунтов нет.")
                return
            res = await analytics.check_many(a, store)
            await q.message.reply(f"Проверено. Живых: {res['ok']}, мёртвых: {res['dead']}")
        elif data == "list":
            a = store.list_accounts()
            if not a:
                await q.message.reply("Пока пусто.")
            else:
                lines = [f"{'🟢' if x.status == 'ready' else '🔴'} {x.label} — @{x.username or '—'}"
                         for x in a]
                await q.message.reply("\n".join(lines[:50]))
            await q.answer()
        elif data == "backup":
            await q.answer("Делаю бэкап...")
            try:
                path, n = make_backup()
                await q.message.reply_document(path, caption=f"💾 Бэкап: {n} аккаунтов. Храни в надёжном месте — внутри session string (полный доступ).")
            except Exception as e:  # noqa: BLE001
                await q.message.reply(f"Ошибка бэкапа: {e}")
        elif data == "add":
            _states[q.from_user.id] = {"step": "phone"}
            await q.message.reply("Пришли номер телефона в формате +7XXXXXXXXXX\n(или /cancel для отмены)")
            await q.answer()

    @app.on_message(filters.text & ~filters.command(["start", "id", "cancel"]))
    async def on_text(c, m):
        if not allowed(m):
            return
        uid = m.from_user.id
        st = _states.get(uid)
        if not st:
            await m.reply("Нажми /start и выбери действие.")
            return
        api_id, api_hash = _api()
        try:
            if st["step"] == "phone":
                phone = m.text.strip()
                ss, pch = await analytics.send_login_code(api_id, api_hash, phone)
                st.update(step="code", phone=phone, ss=ss, pch=pch)
                await m.reply("Код отправлен в Telegram на этот номер. Пришли код:")
            elif st["step"] == "code":
                code = m.text.strip().replace(" ", "")
                res = await analytics.login_submit_code(
                    api_id, api_hash, st["ss"], st["phone"], st["pch"], code)
                if res.get("need_password"):
                    st.update(step="password", ss=res["session_string"])
                    await m.reply("Включён облачный пароль (2FA). Пришли его:")
                else:
                    store.add_account(st["phone"], api_id, api_hash,
                                      res["session_string"], res["id"], res["username"])
                    _states.pop(uid, None)
                    await m.reply(f"✅ Аккаунт @{res['username']} добавлен в базу.", reply_markup=_menu())
            elif st["step"] == "password":
                res = await analytics.login_submit_password(
                    api_id, api_hash, st["ss"], m.text.strip())
                store.add_account(st["phone"], api_id, api_hash,
                                  res["session_string"], res["id"], res["username"])
                _states.pop(uid, None)
                await m.reply(f"✅ Аккаунт @{res['username']} добавлен в базу.", reply_markup=_menu())
        except Exception as e:  # noqa: BLE001
            _states.pop(uid, None)
            await m.reply(f"Ошибка: {e}\nНачни заново через /start.")

    async def backup_loop():
        import datetime
        while True:
            try:
                hour = int(store.get_setting("backup_hour") or 21)
            except ValueError:
                hour = 21
            now = datetime.datetime.now()
            target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
            if target <= now:
                target += datetime.timedelta(days=1)
            await asyncio.sleep(max(60, (target - now).total_seconds()))
            try:
                owner = _owner()
                if owner:
                    path, n = make_backup()
                    await app.send_document(owner, path, caption=f"🌙 Ежевечерний бэкап: {n} аккаунтов.")
            except Exception as e:  # noqa: BLE001
                print("[bot] backup error:", e)

    async def reminders_loop():
        import datetime
        while True:
            now = datetime.datetime.now()
            target = now.replace(hour=11, minute=0, second=0, microsecond=0)
            if target <= now:
                target += datetime.timedelta(days=1)
            await asyncio.sleep(max(60, (target - now).total_seconds()))
            try:
                owner = _owner()
                rem = store.due_reminders()
                if owner and rem:
                    await app.send_message(
                        owner, "🔔 Напоминания по закупке:\n\n" + "\n".join(rem))
            except Exception as e:  # noqa: BLE001
                print("[bot] reminders error:", e)

    async def runner():
        await app.start()
        asyncio.create_task(backup_loop())
        asyncio.create_task(reminders_loop())
        print("[bot] запущен (бэкап + напоминания включены)", flush=True)
        await asyncio.Event().wait()  # работаем, пока процесс жив

    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
