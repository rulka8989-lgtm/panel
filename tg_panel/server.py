"""
Веб-панель диспетчера (Flask — чисто-питоновый стек, без компиляции).

Запуск (обычно через server_run.sh):
    APP_PORT=8000 python -m tg_panel.server

Разделы:
  /            — дашборд всех аккаунтов: статусы, прокси, группы, «проверить все»
  /analyze     — анализ канала/группы (можно «авто»-выбор аккаунта)
  /dialogs/<id>— каналы/группы аккаунта
  /deals       — трекер закупки рекламы (CPV/CPM, статусы)
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import traceback
import uuid
from pathlib import Path
from urllib.parse import urlencode

from flask import Flask, redirect, render_template, request

from . import ai, analytics, converter, jobs
from .store import Store

app = Flask(__name__)
store = Store()

PANEL_VERSION = "50"


def get_api_saved():
    """Сохранённые общие api_id/api_hash (или (None, None))."""
    aid = store.get_setting("api_id")
    ah = store.get_setting("api_hash")
    api_id = None
    if aid:
        try:
            api_id = int(aid)
        except ValueError:
            api_id = None
    return api_id, (ah or None)


def resolve_api(form):
    """api_id/api_hash из формы, иначе из сохранённых. Если заданы в форме —
    запоминаем как общие (чтобы больше не вводить). Бросает ValueError с понятным текстом."""
    raw = (form.get("api_id") or "").strip()
    ah = (form.get("api_hash") or "").strip()
    d_id, d_ah = get_api_saved()
    if not raw and d_id:
        raw = str(d_id)
    if not ah and d_ah:
        ah = d_ah
    if not raw or not ah:
        raise ValueError("Укажи api_id и api_hash (или сохрани их один раз в разделе «API-доступ» вверху)")
    try:
        api_id = int(raw)
    except ValueError:
        raise ValueError("api_id должен быть числом")
    if store.get_setting("api_id") != str(api_id):
        store.set_setting("api_id", str(api_id))
    if store.get_setting("api_hash") != ah:
        store.set_setting("api_hash", ah)
    return api_id, ah


@app.context_processor
def _inject_globals():
    aid, _ = get_api_saved()
    import json as _json
    sp = store.get_setting("shared_proxy")
    sp_str = ""
    if sp:
        try:
            p = _json.loads(sp)
            sp_str = f"{p.get('scheme')}://{p.get('hostname')}:{p.get('port')}"
        except Exception:  # noqa: BLE001
            sp_str = ""
    return {
        "panel_version": PANEL_VERSION,
        "api_saved": aid is not None,
        "api_id_val": aid or "",
        "bot_token_set": bool(store.get_setting("bot_token")),
        "bot_owner": store.get_setting("bot_owner_id") or "",
        "shared_proxy_str": sp_str,
    }


@app.route("/settings/proxy_shared", methods=["POST"])
def settings_proxy_shared():
    raw = (request.form.get("shared_proxy") or "").strip()
    import json as _json
    if not raw:
        store.set_setting("shared_proxy", "")
        return redir("/", msg="Общий прокси очищен")
    try:
        proxy = analytics.parse_proxy(raw)
    except Exception as e:  # noqa: BLE001
        return redir("/", err=f"Прокси: {e}")
    store.set_setting("shared_proxy", _json.dumps(proxy))
    msg = "Общий прокси сохранён — применяется ко всем аккаунтам без своего прокси"
    if request.form.get("force_all"):
        for a in store.list_accounts():
            store.set_proxy(a.id, None)
        msg = "Общий прокси сохранён и включён для ВСЕХ аккаунтов (индивидуальные очищены)"
    return redir("/", msg=msg)


@app.route("/scout", methods=["GET"])
def scout_form():
    flt = request.args.get("status", "work")
    allfound = store.list_found()
    # сводная оценка «бери сейчас»: живой + по теме + есть контакт
    for r in allfound:
        hs = r.get("health_score")
        aic = r.get("ai_score")
        contact = bool(r.get("ad_contact"))
        base = hs if hs is not None else 0
        r["take"] = round(base * 0.6 + (aic if aic is not None else 50) * 0.3
                          + (20 if contact else 0), 1)
        r["hot"] = (hs is not None and hs >= 60) and (aic is None or aic >= 55) and contact

    _hidden = ("подозрительный", "отказ", "blacklist", "deal", "бартер")
    if flt == "all":
        found = allfound
    elif flt == "work":
        found = [r for r in allfound if r["status"] not in _hidden]
    elif flt == "shortlist":
        found = sorted([r for r in allfound if r["status"] not in _hidden and r["hot"]],
                       key=lambda x: x["take"], reverse=True)
    else:
        found = [r for r in allfound if r["status"] == flt]
    counts = {"all": len(allfound),
              "work": sum(1 for r in allfound if r["status"] not in _hidden),
              "shortlist": sum(1 for r in allfound if r["status"] not in _hidden and r["hot"]),
              "подозрительный": sum(1 for r in allfound if r["status"] == "подозрительный"),
              "бартер": sum(1 for r in allfound if r["status"] == "бартер"),
              "blacklist": sum(1 for r in allfound if r["status"] == "blacklist")}
    key = (store.get_setting("claude_api_key") or "").strip()
    key_mask = (key[:6] + "…" + key[-4:]) if len(key) > 12 else ("задан" if key else "")
    return render_template("scout.html", active="scout",
                           accounts=store.list_accounts(), found=found,
                           flt=flt, counts=counts,
                           bot_username=_sales_bot(),
                           ai_on=bool(key), ai_key_mask=key_mask,
                           ai_model=(store.get_setting("claude_model") or ai.DEFAULT_MODEL),
                           msg=request.args.get("msg", ""),
                           err=request.args.get("err", ""))


@app.route("/settings/ai", methods=["POST"])
def settings_ai():
    f = request.form
    if f.get("clear") == "1":
        store.set_setting("claude_api_key", "")
        return redir("/scout", msg="Ключ Claude удалён — ИИ-режим выключен")
    key = (f.get("claude_api_key") or "").strip()
    model = (f.get("claude_model") or "").strip()
    if key:
        store.set_setting("claude_api_key", key)
    if model:
        store.set_setting("claude_model", model)
    return redir("/scout", msg="Настройки ИИ сохранены")


@app.route("/scout/run", methods=["POST"])
def scout_run():
    f = request.form
    ai_mode = f.get("ai_mode") == "1" and ai.available(store)
    brief = (f.get("brief") or "").strip()
    keywords = [x.strip() for x in (f.get("keywords") or "").splitlines() if x.strip()]
    if ai_mode and brief:
        keywords = keywords  # запросы допридумает ИИ ниже (может быть пусто)
    elif not keywords:
        return redir("/scout", err="Задай ключевые слова (или включи ИИ-режим и опиши задачу)")
    keywords = keywords[:40]
    min_subs = max(0, _to_int(f.get("min_subs"), 0) or 0)
    per_kw = max(1, min(50, _to_int(f.get("per_kw"), 20) or 20))
    account_id = f.get("account_id", "auto")
    # кандидаты: конкретный аккаунт, либо все живые (панель сама возьмёт не замороженного)
    cand_accounts = []
    if account_id == "auto":
        allacc = store.list_accounts()
        cand_accounts = [a for a in allacc if a.status == "ready"] or allacc
    else:
        a = store.get_account(_to_int(account_id))
        if a:
            cand_accounts = [a]
    candidates = []
    for a in cand_accounts:
        conn = store.get_connection(a.id)
        if conn:
            candidates.append({"id": a.id, "label": a.label,
                               "api_id": conn[0], "api_hash": conn[1],
                               "ss": conn[2], "proxy": conn[3]})
    if not candidates:
        return redir("/scout", err="Нет аккаунтов для поиска")

    def task(jid):
        def log_cb(m):
            jobs.log(jid, m)

        def progress_cb(n, t):
            jobs.set_progress(jid, n, t)

        kws = list(keywords)
        # ИИ придумывает поисковые запросы из свободной задачи
        if ai_mode and brief:
            jobs.log(jid, "🤖 ИИ придумывает поисковые запросы из задачи…")
            try:
                gen = ai.expand_keywords(store, brief, n=12)
                if gen:
                    jobs.log(jid, "🤖 Запросы: " + ", ".join(gen))
                    # объединяем с тем, что вписал пользователь
                    seen = set()
                    kws = [k for k in (kws + gen) if not (k.lower() in seen or seen.add(k.lower()))]
            except ai.AIUnavailable as e:
                jobs.log(jid, f"⚠ ИИ недоступен ({e}) — ищу по введённым словам.")
            except Exception as e:  # noqa: BLE001
                jobs.log(jid, f"⚠ ИИ не дал запросы ({str(e)[:60]}) — ищу по введённым словам.")
        kws = kws[:40]
        if not kws:
            jobs.log(jid, "Нет поисковых запросов.")
            jobs.finish(jid, result={"found": 0, "new": 0})
            return

        jobs.set_progress(jid, 0, len(kws))
        jobs.log(jid, f"Агент ищет площадки по {len(kws)} запросам. Мин. подписчиков: {min_subs}. "
                      f"Кандидатов-аккаунтов: {len(candidates)}.")
        try:
            res = asyncio.run(analytics.discover_channels(
                candidates, kws,
                min_subs=min_subs, per_kw=per_kw, store=store,
                log_cb=log_cb, progress_cb=progress_cb,
                cancel_cb=lambda: jobs.is_cancelled(jid)))
        except Exception as e:  # noqa: BLE001
            jobs.log(jid, f"Ошибка: {e}")
            res = {"found": 0, "new": 0}

        # ИИ оценивает найденные каналы под задачу
        if ai_mode and res.get("found", 0) and not jobs.is_cancelled(jid):
            jobs.log(jid, "🤖 ИИ оценивает найденные каналы…")
            try:
                rows = store.list_found(status="new")
                chans = [{"username": r["username"], "title": r["title"],
                          "subscribers": r["subscribers"],
                          "description": r.get("ad_contact")} for r in rows]
                scores = ai.score_channels(store, brief or ", ".join(kws), chans)
                for uname, sc in scores.items():
                    store.set_found_ai(uname, sc.get("score"), sc.get("note"))
                jobs.log(jid, f"🤖 Оценено каналов: {len(scores)}")
            except ai.AIUnavailable as e:
                jobs.log(jid, f"⚠ ИИ-оценка недоступна ({e}).")
            except Exception as e:  # noqa: BLE001
                jobs.log(jid, f"⚠ ИИ-оценка не удалась ({str(e)[:60]}).")

        jobs.log(jid, f"Готово: новых {res.get('new', 0)}, уже были {res.get('seen_again', 0)}, "
                      f"пропущено отработанных/ЧС {res.get('skipped', 0)}. "
                      f"Смотри «Рабочие» — там только свежие и не отсеянные.")
        jobs.finish(jid, result=res)

    jid = jobs.run_bg("Поиск площадок (агент)", task, len(keywords))
    return redirect(f"/job/{jid}/view")


@app.route("/scout/deep", methods=["POST"])
def scout_deep():
    """Глубокая проверка найденных каналов на живой/накрутку (по реальным просмотрам)."""
    only_id = _to_int(request.form.get("id"))
    if only_id:
        rec = store.get_found(only_id)
        rows = [rec] if rec else []
    else:
        rows = store.list_found(status="new")
    usernames = [r["username"] for r in rows if r.get("username")][:30]
    if not usernames:
        return redir("/scout", err="Нечего проверять")
    allacc = store.list_accounts()
    cand_accounts = [a for a in allacc if a.status == "ready"] or allacc
    candidates = []
    for a in cand_accounts:
        conn = store.get_connection(a.id)
        if conn:
            candidates.append({"id": a.id, "label": a.label,
                               "api_id": conn[0], "api_hash": conn[1],
                               "ss": conn[2], "proxy": conn[3]})
    if not candidates:
        return redir("/scout", err="Нет живого аккаунта для анализа")

    def task(jid):
        jobs.set_progress(jid, 0, len(usernames))
        jobs.log(jid, f"Глубокая проверка {len(usernames)} каналов на живость/накрутку "
                      "(смотрю реальные просмотры против подписчиков)…")

        def log_cb(m):
            jobs.log(jid, m)

        def progress_cb(n, t):
            jobs.set_progress(jid, n, t)

        try:
            res = asyncio.run(analytics.deep_check_channels(
                candidates, usernames, store=store,
                log_cb=log_cb, progress_cb=progress_cb,
                cancel_cb=lambda: jobs.is_cancelled(jid)))
        except Exception as e:  # noqa: BLE001
            jobs.log(jid, f"Ошибка: {e}")
            res = {"checked": 0, "suspicious": 0}
        # автоотсев: совсем плохие (<25) -> сразу в ЧС; 25-40 -> «подозрительный»
        filtered = 0
        for r in store.list_found():
            hs = r.get("health_score")
            if hs is None or r["status"] not in ("new", "интересно"):
                continue
            if hs < 25:
                store.set_found_status(r["id"], "blacklist")
                filtered += 1
            elif hs < 40:
                store.set_found_status(r["id"], "подозрительный")
                filtered += 1
        jobs.log(jid, f"Готово: проверено {res.get('checked', 0)}. "
                      f"Отсеяно в «подозрительные»: {filtered}. Остались нормальные каналы.")
        jobs.finish(jid, result={**res, "filtered": filtered})

    jid = jobs.run_bg("Проверка на накрутку", task, len(usernames))
    return redirect(f"/job/{jid}/view")


@app.route("/scout/contact", methods=["POST"])
def scout_contact():
    """Связь с админом канала: готовит черновик и шлёт владельцу в бот (ты отправляешь сам)."""
    rec = store.get_found(_to_int(request.form.get("id")))
    if not rec:
        return redir("/scout", err="Канал не найден")
    contact = (rec.get("ad_contact") or "").lstrip("@")
    manager_link = f"https://t.me/{contact}" if contact else f"https://t.me/{rec['username']}"
    draft = _outreach_draft(rec)
    health = ""
    if rec.get("health_score") is not None:
        health = f", здоровье {rec['health_score']} ({rec.get('verdict') or ''})"
    msg = (
        "✉ Связь по рекламе\n"
        f"Канал: @{rec['username']}"
        + (f" · {rec['subscribers']} подп." if rec.get("subscribers") else "")
        + health + "\n"
        f"Контакт админа: {manager_link}\n"
        + ("(в описании канала контакт не нашёлся — ссылка на сам канал)\n" if not contact else "")
        + "\nЧерновик (скопируй и отправь сам):\n— — —\n" + draft
    )
    ok, err = _bot_notify(msg)
    store.set_found_status(rec["id"], "интересно")
    if ok:
        return redir("/scout", msg=f"Отправил в бот: контакт @{rec['username']} и черновик. Открой Telegram.")
    return redir("/scout", err=f"Бот не отправил ({err}). Контакт: {manager_link}")


def _scout_candidates():
    allacc = store.list_accounts()
    cand_accounts = [a for a in allacc if a.status == "ready"] or allacc
    out = []
    for a in cand_accounts:
        conn = store.get_connection(a.id)
        if conn:
            out.append({"id": a.id, "label": a.label, "api_id": conn[0],
                        "api_hash": conn[1], "ss": conn[2], "proxy": conn[3]})
    return out


@app.route("/scout/similar", methods=["POST"])
def scout_similar():
    """Найти похожие каналы на заданный (по теме/запросу + ИИ)."""
    import re
    rec = store.get_found(_to_int(request.form.get("id")))
    if not rec:
        return redir("/scout", err="Канал не найден")
    kws = []
    if rec.get("query"):
        kws.append(rec["query"])
    kws += [w.lower() for w in re.findall(r"[A-Za-zА-Яа-я]{4,}", rec.get("title") or "")][:3]
    if ai.available(store):
        try:
            gen = ai.expand_keywords(
                store, f"каналы, похожие на @{rec['username']} ({rec.get('title') or ''}) — та же тема и аудитория", n=10)
            kws += gen
        except Exception:  # noqa: BLE001
            pass
    seen = set()
    kws = [k for k in kws if k and not (k.lower() in seen or seen.add(k.lower()))][:15]
    if not kws:
        return redir("/scout", err="Не удалось собрать запросы для похожих")
    candidates = _scout_candidates()
    if not candidates:
        return redir("/scout", err="Нет живого аккаунта для поиска")

    def task(jid):
        jobs.set_progress(jid, 0, len(kws))
        jobs.log(jid, f"Ищу каналы, похожие на @{rec['username']}. Запросы: {', '.join(kws)}")
        try:
            res = asyncio.run(analytics.discover_channels(
                candidates, kws, min_subs=0, per_kw=15, store=store,
                log_cb=lambda m: jobs.log(jid, m),
                progress_cb=lambda n, t: jobs.set_progress(jid, n, t),
                cancel_cb=lambda: jobs.is_cancelled(jid)))
        except Exception as e:  # noqa: BLE001
            jobs.log(jid, f"Ошибка: {e}")
            res = {"new": 0, "seen_again": 0, "skipped": 0}
        jobs.log(jid, f"Похожие: новых {res.get('new', 0)}, уже были {res.get('seen_again', 0)}. "
                      "Смотри «Рабочие».")
        jobs.finish(jid, result=res)

    jid = jobs.run_bg(f"Похожие на @{rec['username']}", task, len(kws))
    return redirect(f"/job/{jid}/view")


@app.route("/scout/status", methods=["POST"])
def scout_status():
    store.set_found_status(_to_int(request.form.get("id")), request.form.get("status", "new"))
    return redir("/scout", msg="Статус обновлён")


@app.route("/scout/to_deal", methods=["POST"])
def scout_to_deal():
    rec = store.get_found(_to_int(request.form.get("id")))
    if not rec:
        return redir("/scout", err="Запись не найдена")
    store.add_deal(channel="@" + rec["username"], subscribers=rec.get("subscribers"),
                   note=(f"контакт: {rec['ad_contact']}" if rec.get("ad_contact") else ""),
                   ref_code=_make_ref_code(rec["username"]))
    store.set_found_status(rec["id"], "deal")
    return redir("/scout", msg=f"@{rec['username']} → в трекер закупки (создана реф-ссылка)")


@app.route("/scout/delete", methods=["POST"])
def scout_delete():
    if request.form.get("all") == "1":
        store.clear_found()
        return redir("/scout", msg="Список найденного очищен")
    store.delete_found(_to_int(request.form.get("id")))
    return redir("/scout", msg="Удалено")


@app.route("/talk", methods=["GET"])
def talk_form():
    ids = _ids_from(request.args.get("ids", ""))
    allacc = store.list_accounts()
    selected = [a for a in allacc if a.id in ids] if ids else allacc
    addressable = [a for a in selected if a.username]
    return render_template("talk.html", active="talk", selected=selected,
                           addressable=addressable,
                           sel_ids=",".join(str(a.id) for a in selected),
                           phrases="\n".join(analytics.DEFAULT_CHAT_PHRASES))


@app.route("/talk/apply", methods=["POST"])
def talk_apply():
    f = request.form
    ids = _ids_from(f.get("ids", ""))
    accounts = [a for a in store.list_accounts() if a.id in ids]
    if len(accounts) < 2:
        return redir("/talk", err="Нужно минимум 2 аккаунта для общения")
    phrases = [x.strip() for x in (f.get("phrases") or "").splitlines() if x.strip()]
    rounds = max(1, min(5000, _to_int(f.get("rounds"), 30) or 30))
    dmin = max(1.0, _to_float(f.get("delay_min"), 5.0) or 5.0)
    dmax = max(dmin, _to_float(f.get("delay_max"), 20.0) or 20.0)
    concurrency = max(1, min(len(accounts), _to_int(f.get("concurrency"), 8) or 8))

    workers = []
    for a in accounts:
        conn = store.get_connection(a.id)
        if conn:
            workers.append({"id": a.id, "label": a.label, "username": a.username,
                            "api_id": conn[0], "api_hash": conn[1],
                            "ss": conn[2], "proxy": conn[3]})

    def task(jid):
        jobs.set_progress(jid, 0, rounds)
        jobs.log(jid, f"Общение между своими аккаунтами. Участников: {len(workers)}, сообщений: {rounds}, "
                      f"пауза {dmin:g}–{dmax:g}с.")

        def log_cb(msg):
            jobs.log(jid, msg)

        def progress_cb(n, total):
            jobs.set_progress(jid, n, total)

        try:
            res = asyncio.run(analytics.converse_accounts(
                workers, phrases=phrases, rounds=rounds,
                delay_min=dmin, delay_max=dmax, concurrency=concurrency,
                log_cb=log_cb, progress_cb=progress_cb,
                cancel_cb=lambda: jobs.is_cancelled(jid)))
        except Exception as e:  # noqa: BLE001
            jobs.log(jid, f"Ошибка: {e}")
            res = {"sent": 0, "errors": 0, "started": 0}
        jobs.log(jid, f"Итог: отправлено {res.get('sent', 0)}, ошибок {res.get('errors', 0)}, "
                      f"в сети было {res.get('started', 0)} аккаунтов")
        jobs.finish(jid, result=res)

    jid = jobs.run_bg("Общение аккаунтов (прогрев)", task, rounds)
    return redirect(f"/job/{jid}/view")


@app.route("/channels", methods=["GET"])
def channels_form():
    ids = _ids_from(request.args.get("ids", ""))
    allacc = store.list_accounts()
    selected = [a for a in allacc if a.id in ids] if ids else allacc
    ready = [a for a in selected if a.username]
    return render_template("channels.html", active="channels", selected=selected,
                           ready=ready, sel_ids=",".join(str(a.id) for a in selected))


@app.route("/channels/apply", methods=["POST"])
def channels_apply():
    f = request.form
    ids = _ids_from(f.get("ids", ""))
    accounts = [a for a in store.list_accounts() if a.id in ids]
    if not accounts:
        return redir("/channels", err="Не выбраны аккаунты")
    pool = analytics.normalize_usernames(f.get("usernames", ""))
    if not pool:
        return redir("/channels", err="Список ников пуст или все невалидны (5-32 симв., латиница/цифры/_)")
    check_delay = max(1.0, _to_float(f.get("check_delay"), 3.0) or 3.0)
    concurrency = max(1, min(len(accounts), _to_int(f.get("concurrency"), 6) or 6))
    cap = max(1, min(50, _to_int(f.get("per_account_cap"), 3) or 3))
    title_tpl = (f.get("title_tpl") or "").strip()

    workers = []
    for a in accounts:
        conn = store.get_connection(a.id)
        if conn:
            workers.append({"id": a.id, "label": a.label, "tg": a.tg_user_id,
                            "api_id": conn[0], "api_hash": conn[1],
                            "ss": conn[2], "proxy": conn[3]})

    def task(jid):
        jobs.set_progress(jid, 0, len(workers))
        jobs.log(jid, f"Список: {len(pool)} ников. Аккаунтов: {len(workers)}. "
                      f"До {cap} каналов на аккаунт. Одновременно: {concurrency}, пауза {check_delay:g}с.")
        jobs.log(jid, "Каждый аккаунт со своим @ берёт свободные ники и создаёт на них каналы. Без своего @ — пропускается.")
        done = {"n": 0}

        def log_cb(msg):
            jobs.log(jid, msg)

        def claimed_cb(acc_id, username, chat_id):
            try:
                store.add_channel(acc_id, username, chat_id=chat_id, title=username)
            except Exception:  # noqa: BLE001
                pass

        def done_cb():
            done["n"] += 1
            jobs.set_progress(jid, done["n"], len(workers))

        try:
            res = asyncio.run(analytics.claim_channels_parallel(
                workers, pool, title_tpl=title_tpl, per_account_cap=cap,
                check_delay=check_delay, concurrency=concurrency,
                log_cb=log_cb, claimed_cb=claimed_cb, done_cb=done_cb,
                cancel_cb=lambda: jobs.is_cancelled(jid)))
        except Exception as e:  # noqa: BLE001
            jobs.log(jid, f"Ошибка: {e}")
            res = {"created": [], "skipped_no_username": 0, "left": len(pool)}
        if jobs.is_cancelled(jid):
            jobs.log(jid, "⛔ Остановлено.")
        created = res.get("created", [])
        jobs.log(jid, f"Итог: создано каналов {len(created)}, пропущено без @ {res.get('skipped_no_username', 0)}, "
                      f"осталось свободных ников: {res.get('left', 0)}")
        jobs.finish(jid, result={"created": [f"{l} → @{u}" for l, u in created],
                                 "left": res.get("left", 0)})

    jid = jobs.run_bg("Занятие ников каналами", task, len(workers))
    return redirect(f"/job/{jid}/view")


@app.route("/profile", methods=["GET"])
def profile_form():
    ids = _ids_from(request.args.get("ids", ""))
    allacc = store.list_accounts()
    selected = [a for a in allacc if a.id in ids] if ids else allacc
    return render_template("profile.html", active="profile", selected=selected,
                           total=len(allacc),
                           sel_ids=",".join(str(a.id) for a in selected))


@app.route("/profile/apply", methods=["POST"])
def profile_apply():
    import os
    import tempfile
    import time
    f = request.form
    ids = _ids_from(f.get("ids", ""))
    accounts = [a for a in store.list_accounts() if a.id in ids]
    if not accounts:
        return redir("/profile", err="Не выбраны аккаунты")
    first = (f.get("first_name") or "").strip() or None
    last = (f.get("last_name") or "").strip() or None
    bio = (f.get("bio") or "").strip() or None
    uname_base = (f.get("username_base") or "").strip()
    try:
        start_n = int(f.get("start_n") or 1)
    except ValueError:
        start_n = 1
    try:
        pause = max(0.0, float(f.get("pause") or 4))
    except ValueError:
        pause = 4.0
    each_own = f.get("each_own") == "1"

    avatars = []
    tmpdir = tempfile.mkdtemp()
    for i, uf in enumerate(request.files.getlist("avatars")):
        if uf and uf.filename:
            p = os.path.join(tmpdir, f"av{i}_{os.path.basename(uf.filename)}")
            uf.save(p)
            avatars.append(p)

    def task(jid):
        jobs.set_progress(jid, 0, len(accounts))
        jobs.log(jid, f"Оформляю {len(accounts)} аккаунтов...")
        ok = 0
        n = start_n
        for i, a in enumerate(accounts):
            if jobs.is_cancelled(jid):
                jobs.log(jid, f"⛔ Остановлено. Успели оформить: {ok} из {len(accounts)}")
                break
            conn = store.get_connection(a.id)
            if not conn:
                continue
            api_id, api_hash, ss, proxy = conn
            username = (uname_base + str(n)) if uname_base else None
            n += 1
            photo = None
            if avatars:
                photo = avatars[i % len(avatars)] if each_own else avatars[0]
            jobs.log(jid, f"▶ {a.label}{(' → @' + username) if username else ''}...")
            try:
                r = asyncio.run(analytics.apply_profile(
                    api_id, api_hash, ss, proxy,
                    first_name=first, last_name=last, bio=bio,
                    username=username, photo_path=photo))
                if r.get("username_final"):
                    store.set_health(a.id, "ready", a.tg_user_id, r["username_final"])
                if r.get("ok"):
                    ok += 1
                    jobs.log(jid, f"✓ {a.label}: " + ", ".join(r.get("changes", [])))
                else:
                    jobs.log(jid, f"⚠ {a.label}: " + "; ".join(r.get("errors", [])))
            except Exception as e:  # noqa: BLE001
                jobs.log(jid, f"✗ {a.label}: ошибка — {e}")
            jobs.set_progress(jid, i + 1, len(accounts))
            if i < len(accounts) - 1 and pause:
                jobs.log(jid, f"   пауза {pause:g} сек...")
                time.sleep(pause)
        jobs.log(jid, f"Готово: успешно {ok} из {len(accounts)}")
        jobs.finish(jid, result={"ok": ok, "total": len(accounts)})

    jid = jobs.run_bg("Оформление профилей", task, len(accounts))
    return redirect(f"/job/{jid}/view")


@app.route("/bio/apply", methods=["POST"])
def bio_apply():
    f = request.form
    if f.get("all_accounts") == "1":
        accounts = store.list_accounts()
    else:
        ids = _ids_from(f.get("ids", ""))
        accounts = [a for a in store.list_accounts() if a.id in ids]
    if not accounts:
        return redir("/profile", err="Нет аккаунтов для описания")
    bio = (f.get("bio") or "").strip()
    if not bio:
        return redir("/profile", err="Введи текст описания")
    if len(bio) > 70:
        bio = bio[:70]  # лимит Telegram
    pause = max(0.0, _to_float(f.get("pause"), 3.0) or 3.0)
    concurrency = max(1, min(len(accounts), _to_int(f.get("concurrency"), 8) or 8))

    workers = []
    for a in accounts:
        conn = store.get_connection(a.id)
        if conn:
            workers.append({"id": a.id, "label": a.label,
                            "api_id": conn[0], "api_hash": conn[1],
                            "ss": conn[2], "proxy": conn[3]})

    def task(jid):
        jobs.set_progress(jid, 0, len(workers))
        jobs.log(jid, f"Описание «{bio}» для {len(workers)} аккаунтов. Одновременно: {concurrency}, пауза {pause:g}с.")
        done = {"n": 0}

        def log_cb(msg):
            jobs.log(jid, msg)

        def done_cb():
            done["n"] += 1
            jobs.set_progress(jid, done["n"], len(workers))

        try:
            res = asyncio.run(analytics.set_bios_parallel(
                workers, bio, pause=pause, concurrency=concurrency,
                log_cb=log_cb, done_cb=done_cb,
                cancel_cb=lambda: jobs.is_cancelled(jid)))
        except Exception as e:  # noqa: BLE001
            jobs.log(jid, f"Ошибка: {e}")
            res = {"ok": 0, "fail": len(workers)}
        if jobs.is_cancelled(jid):
            jobs.log(jid, "⛔ Остановлено.")
        jobs.log(jid, f"Готово: обновлено {res.get('ok', 0)}, с ошибкой {res.get('fail', 0)}")
        jobs.finish(jid, result=res)

    jid = jobs.run_bg("Описание аккаунтов", task, len(workers))
    return redirect(f"/job/{jid}/view")


@app.route("/photos/apply", methods=["POST"])
def photos_apply():
    import tempfile
    f = request.form
    ids = _ids_from(f.get("ids", ""))
    accounts = [a for a in store.list_accounts() if a.id in ids]
    if not accounts:
        return redir("/profile", err="Не выбраны аккаунты для аватарок")

    uf = request.files.get("photos_zip")
    if not uf or not uf.filename:
        return redir("/profile", err="Прикрепи ZIP-архив с фотками")

    tmpdir = tempfile.mkdtemp(prefix="avatars_")
    photos = _extract_images_from_zip(uf.stream, tmpdir)
    if not photos:
        return redir("/profile", err="В архиве не нашлось картинок (jpg/png/webp) или это не ZIP")

    pause = max(0.0, _to_float(f.get("pause"), 4.0) or 4.0)
    concurrency = max(1, min(len(accounts), _to_int(f.get("concurrency"), 6) or 6))
    unique = f.get("unique") == "1"  # каждому своё фото (по кругу) или всем одно и то же

    workers = []
    for i, a in enumerate(accounts):
        conn = store.get_connection(a.id)
        if not conn:
            continue
        photo = photos[i % len(photos)] if unique else photos[0]
        workers.append({"id": a.id, "label": a.label,
                        "api_id": conn[0], "api_hash": conn[1],
                        "ss": conn[2], "proxy": conn[3], "photo": photo})

    def task(jid):
        jobs.set_progress(jid, 0, len(workers))
        mode = "каждому своё фото по кругу" if unique else "одно фото всем"
        jobs.log(jid, f"Фоток в архиве: {len(photos)}. Аккаунтов: {len(workers)}. "
                      f"Режим: {mode}. Одновременно: {concurrency}, пауза {pause:g}с.")
        done = {"n": 0}

        def log_cb(msg):
            jobs.log(jid, msg)

        def done_cb():
            done["n"] += 1
            jobs.set_progress(jid, done["n"], len(workers))

        try:
            res = asyncio.run(analytics.set_photos_parallel(
                workers, pause=pause, concurrency=concurrency,
                log_cb=log_cb, done_cb=done_cb,
                cancel_cb=lambda: jobs.is_cancelled(jid)))
        except Exception as e:  # noqa: BLE001
            jobs.log(jid, f"Ошибка: {e}")
            res = {"ok": 0, "fail": len(workers)}
        if jobs.is_cancelled(jid):
            jobs.log(jid, "⛔ Остановлено.")
        jobs.log(jid, f"Готово: обновлено {res.get('ok', 0)}, с ошибкой {res.get('fail', 0)}")
        jobs.finish(jid, result=res)

    jid = jobs.run_bg("Обновление аватарок из архива", task, len(workers))
    return redirect(f"/job/{jid}/view")


@app.route("/usernames", methods=["GET"])
def usernames_form():
    ids = _ids_from(request.args.get("ids", ""))
    allacc = store.list_accounts()
    selected = [a for a in allacc if a.id in ids] if ids else allacc
    return render_template("usernames.html", active="usernames", selected=selected,
                           sel_ids=",".join(str(a.id) for a in selected))


@app.route("/usernames/apply", methods=["POST"])
def usernames_apply():
    import time
    f = request.form
    ids = _ids_from(f.get("ids", ""))
    accounts = [a for a in store.list_accounts() if a.id in ids]
    if not accounts:
        return redir("/usernames", err="Не выбраны аккаунты")
    pool = analytics.normalize_usernames(f.get("usernames", ""))
    if not pool:
        return redir("/usernames", err="Список юзернеймов пуст или все невалидны (5-32 симв., латиница/цифры/_)")
    check_delay = max(1.0, _to_float(f.get("check_delay"), 3.0) or 3.0)
    concurrency = max(1, min(len(accounts), _to_int(f.get("concurrency"), 8) or 8))

    # заранее резолвим подключения (в потоке работаем с готовыми данными)
    workers = []
    for a in accounts:
        conn = store.get_connection(a.id)
        if conn:
            workers.append({"id": a.id, "label": a.label, "tg": a.tg_user_id,
                            "api_id": conn[0], "api_hash": conn[1],
                            "ss": conn[2], "proxy": conn[3]})

    def task(jid):
        jobs.set_progress(jid, 0, len(workers))
        jobs.log(jid, f"Список: {len(pool)} ников. Аккаунтов: {len(workers)}. "
                      f"Одновременно работают: {concurrency}. Пауза проверки: {check_delay:g}с.")
        jobs.log(jid, "Все аккаунты параллельно тянут ники из общего списка — кто первый проверил свободный, тот и занял.")
        done = {"n": 0}
        by_id = {w["id"]: w for w in workers}

        def log_cb(msg):
            jobs.log(jid, msg)

        def claimed_cb(acc_id, username):
            w = by_id.get(acc_id)
            store.set_health(acc_id, "ready", w["tg"] if w else None, username)

        def done_cb():
            done["n"] += 1
            jobs.set_progress(jid, done["n"], len(workers))

        try:
            res = asyncio.run(analytics.claim_usernames_parallel(
                workers, pool, check_delay=check_delay, concurrency=concurrency,
                log_cb=log_cb, claimed_cb=claimed_cb, done_cb=done_cb,
                cancel_cb=lambda: jobs.is_cancelled(jid)))
        except Exception as e:  # noqa: BLE001
            jobs.log(jid, f"Ошибка: {e}")
            res = {"claimed": [], "left": len(pool)}
        got = res.get("claimed", [])
        if jobs.is_cancelled(jid):
            jobs.log(jid, "⛔ Остановлено.")
        jobs.log(jid, f"Итог: занято {len(got)} ников, осталось свободных кандидатов: {res.get('left', 0)}")
        jobs.finish(jid, result={"claimed": [f"{l} → @{u}" for l, u in got], "left": res.get("left", 0)})

    jid = jobs.run_bg("Занятие юзернеймов (параллельно)", task, len(workers))
    return redirect(f"/job/{jid}/view")


@app.route("/account/<int:account_id>")
def account_detail(account_id: int):
    acc = store.get_account(account_id)
    conn = store.get_connection(account_id)
    if not acc or not conn:
        return render_template("account.html", acc=acc, err="Аккаунт не найден", proxy=None)
    # Страница открывается мгновенно; данные подтянет JS через /account/<id>/health
    return render_template("account.html", acc=acc, err="", proxy=conn[3],
                           channels=store.list_channels(account_id))


@app.route("/account/<int:account_id>/health")
def account_health_json(account_id: int):
    from flask import jsonify
    conn = store.get_connection(account_id)
    acc = store.get_account(account_id)
    if not conn or not acc:
        return jsonify({"error": "нет аккаунта"}), 404
    api_id, api_hash, ss, proxy = conn
    do_spam = request.args.get("spam") == "1"
    out = {"error": None}
    try:
        out["curip"] = analytics.proxy_ip(proxy)
    except Exception:  # noqa: BLE001
        out["curip"] = None
    try:
        h = run_async(analytics.account_health(api_id, api_hash, ss, proxy, do_spam=do_spam))
        if h.get("id"):
            store.set_health(account_id, "ready", h.get("id"), h.get("username"))
        out["health"] = h
    except Exception as e:  # noqa: BLE001
        out["error"] = err_detail(e)
        store.set_health(account_id, "dead", error=str(e)[:200])
    return jsonify(out)


@app.route("/account/<int:account_id>/channels")
def account_channels_json(account_id: int):
    """Подтянуть реальные каналы аккаунта из Telegram и сверить с записями."""
    from flask import jsonify
    conn = store.get_connection(account_id)
    if not conn:
        return jsonify({"error": "нет аккаунта"}), 404
    api_id, api_hash, ss, proxy = conn
    try:
        live = run_async(analytics.list_owned_channels(api_id, api_hash, ss, proxy))
        store.reconcile_channels(account_id, live)
        return jsonify({"error": None, "channels": store.list_channels(account_id)})
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": err_detail(e),
                        "channels": store.list_channels(account_id)}), 200


@app.route("/settings/bot", methods=["POST"])
def settings_bot():
    f = request.form
    token = (f.get("bot_token") or "").strip()
    owner = (f.get("bot_owner_id") or "").strip()
    cur_token = store.get_setting("bot_token") or ""
    if not token and cur_token:
        token = cur_token  # пустое поле — не менять токен
    if token:
        store.set_setting("bot_token", token)
    if owner:
        if not owner.isdigit():
            return redir("/", err="user_id должен быть числом (узнай его, отправив боту /id)")
        store.set_setting("bot_owner_id", owner)
    # попробуем поднять бота сразу (без ожидания «Запустить»)
    try:
        import subprocess, sys
        subprocess.Popen([sys.executable, "-m", "tg_panel.bot"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except Exception:  # noqa: BLE001
        pass
    return redir("/", msg="Бот сохранён. Открой его в Telegram и напиши /start")


# промежуточные входы по телефону (между шагами), живут в памяти процесса
_pending: dict = {}


@app.route("/settings/api", methods=["POST"])
def settings_api():
    f = request.form
    aid = (f.get("api_id") or "").strip()
    ah = (f.get("api_hash") or "").strip()
    cur_id, cur_ah = get_api_saved()
    if not ah and cur_ah:
        ah = cur_ah  # оставить прежний hash, если поле пустое
    if not aid or not ah:
        return redir("/", err="Заполни api_id и api_hash")
    try:
        int(aid)
    except ValueError:
        return redir("/", err="api_id должен быть числом")
    store.set_setting("api_id", aid)
    store.set_setting("api_hash", ah)
    return redir("/", msg="API-доступ сохранён — больше вводить его для каждого аккаунта не нужно")


@app.after_request
def _no_cache(resp):
    # встроенный браузер окна любит кэшировать — запрещаем, чтобы всегда
    # показывалась актуальная страница панели
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


def run_async(coro):
    return asyncio.run(coro)


def err_detail(e: Exception) -> str:
    """Понятный текст ошибки + хвост трейсбека (и в panel.log тоже)."""
    tb = traceback.format_exc()
    print("PANEL ERROR:\n" + tb, flush=True)
    tail = "\n".join(tb.strip().splitlines()[-5:])
    return f"{type(e).__name__}: {e}\n{tail}"


def redir(path: str, **params) -> "flask.Response":
    if params:
        path = path + "?" + urlencode(params)
    return redirect(path, code=303)


# ---------- дашборд аккаунтов ----------
@app.route("/")
def index():
    group = request.args.get("group", "")
    accounts = store.list_accounts(group or None)
    for a in accounts:
        a.age_est = analytics.estimate_age(a.tg_user_id) if a.tg_user_id else ""
    ready = sum(1 for a in accounts if a.status == "ready")
    dead = sum(1 for a in accounts if a.status == "dead")
    other = len(accounts) - ready - dead
    return render_template(
        "accounts.html", active="accounts",
        accounts=accounts, groups=store.groups(), group=group,
        ready=ready, dead=dead, other=other,
        msg=request.args.get("msg", ""), err=request.args.get("err", ""),
    )


@app.route("/job/<jid>")
def job_json(jid):
    from flask import jsonify
    j = jobs.get(jid)
    if not j:
        return jsonify({"error": "not found"}), 404
    return jsonify(j)


@app.route("/job/<jid>/view")
def job_view(jid):
    j = jobs.get(jid)
    return render_template("job.html", job=j, jid=jid)


@app.route("/job/<jid>/cancel", methods=["POST"])
def job_cancel(jid):
    from flask import jsonify
    jobs.cancel(jid)
    return jsonify({"ok": True})


@app.route("/jobs/active")
def jobs_active():
    from flask import jsonify
    return jsonify({"active": jobs.list_active()})


def _ids_from(val):
    out = []
    for p in (val or "").split(","):
        p = p.strip()
        if p.isdigit():
            out.append(int(p))
    return out


def _to_int(val, default=None):
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return default


def _to_float(val, default=None):
    if val is None:
        return default
    try:
        return float(str(val).strip().replace(",", "."))
    except (TypeError, ValueError):
        return default


def _make_ref_code(channel: str) -> str:
    """Короткий трек-код для реф-ссылки t.me/бот?start=<code>. Только [a-z0-9_]."""
    import re
    import secrets
    base = re.sub(r"[^a-z0-9_]", "", (channel or "ch").lstrip("@").lower())[:20] or "ch"
    for _ in range(6):
        code = f"{base}_{secrets.token_hex(2)}"
        if not store.deal_by_ref(code):
            return code
    return f"{base}_{secrets.token_hex(4)}"


def _sales_bot() -> str:
    return (store.get_setting("sales_bot_username") or "prowg_bot").lstrip("@")


def _bot_notify(text: str) -> tuple[bool, str]:
    """Отправить сообщение владельцу через панельный бот (Bot API)."""
    import requests
    token = (store.get_setting("bot_token") or "").strip()
    owner = (store.get_setting("bot_owner_id") or "").strip()
    if not token or not owner:
        return False, "Не настроен бот (токен/owner) в разделе добавления аккаунтов"
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": owner, "text": text, "disable_web_page_preview": True},
            timeout=20)
        if r.status_code == 200 and r.json().get("ok"):
            return True, ""
        detail = ""
        try:
            detail = r.json().get("description", "")
        except Exception:  # noqa: BLE001
            detail = r.text[:150]
        return False, f"Telegram: {detail[:150]}"
    except Exception as e:  # noqa: BLE001
        return False, str(e)[:150]


def _outreach_draft(rec: dict) -> str:
    """Черновик сообщения админу: ИИ, если есть ключ; иначе шаблон."""
    if ai.available(store):
        try:
            return ai.draft_outreach(store, {
                "username": rec.get("username"), "title": rec.get("title"),
                "subscribers": rec.get("subscribers")})
        except Exception:  # noqa: BLE001
            pass
    return ("Здравствуйте! Интересует реклама в вашем канале "
            f"@{rec.get('username')}. Подскажите, пожалуйста, стоимость "
            "рекламного поста, доступные форматы и свободные даты? Спасибо!")


def _proxy_to_str(p) -> str:
    if not p:
        return ""
    auth = ""
    if p.get("username"):
        auth = p["username"] + (":" + p["password"] if p.get("password") else "") + "@"
    return f"{p.get('scheme', 'socks5')}://{auth}{p.get('hostname')}:{p.get('port')}"


_IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
_ZIP_MAX_FILES = 1000
_ZIP_MAX_BYTES = 300 * 1024 * 1024  # 300 МБ суммарно


def _extract_images_from_zip(file_storage, dest_dir):
    """Безопасно достать картинки из загруженного ZIP (архив — недоверенные данные).

    Защита от zip-slip и зип-бомб: берём только basename, только картинки,
    с лимитами по числу файлов и суммарному размеру. Возвращает отсортированный
    список путей.
    """
    import os
    import zipfile

    out = []
    total = 0
    try:
        with zipfile.ZipFile(file_storage) as zf:
            names = [n for n in zf.namelist() if not n.endswith("/")]
            for n in names:
                base = os.path.basename(n)
                if not base or base.startswith(".") or "__MACOSX" in n:
                    continue
                if os.path.splitext(base)[1].lower() not in _IMG_EXT:
                    continue
                info = zf.getinfo(n)
                if info.file_size <= 0 or info.file_size > 20 * 1024 * 1024:
                    continue
                total += info.file_size
                if total > _ZIP_MAX_BYTES or len(out) >= _ZIP_MAX_FILES:
                    break
                # уникальное безопасное имя в нашей папке
                safe = f"{len(out):03d}_{base}".replace("/", "_").replace("\\", "_")
                dest = os.path.join(dest_dir, safe)
                with zf.open(info) as src, open(dest, "wb") as dst:
                    dst.write(src.read())
                out.append(dest)
    except zipfile.BadZipFile:
        return []
    out.sort()
    return out


@app.route("/accounts/check_selected", methods=["POST"])
def accounts_check_selected():
    ids = _ids_from(request.form.get("ids", ""))
    accounts = [a for a in store.list_accounts() if a.id in ids]
    if not accounts:
        return redir("/", err="Не выбраны аккаунты")
    return _start_check_job(accounts)


@app.route("/accounts/check_frozen", methods=["POST"])
def accounts_check_frozen():
    ids = _ids_from(request.form.get("ids", ""))
    accounts = [a for a in store.list_accounts() if a.id in ids] if ids else store.list_accounts()
    if not accounts:
        return redir("/", err="Нет аккаунтов")
    concurrency = max(1, min(len(accounts), _to_int(request.form.get("concurrency"), 8) or 8))
    workers = []
    for a in accounts:
        conn = store.get_connection(a.id)
        if conn:
            workers.append({"id": a.id, "label": a.label,
                            "api_id": conn[0], "api_hash": conn[1],
                            "ss": conn[2], "proxy": conn[3]})

    def task(jid):
        jobs.set_progress(jid, 0, len(workers))
        jobs.log(jid, f"Проверяю {len(workers)} аккаунтов на заморозку (параллельно, {concurrency} сразу)…")

        def log_cb(m):
            jobs.log(jid, m)

        def progress_cb(n, t):
            jobs.set_progress(jid, n, t)

        try:
            res = asyncio.run(analytics.check_frozen_parallel(
                workers, store, concurrency=concurrency,
                log_cb=log_cb, progress_cb=progress_cb,
                cancel_cb=lambda: jobs.is_cancelled(jid)))
        except Exception as e:  # noqa: BLE001
            jobs.log(jid, f"Ошибка: {e}")
            res = {"ok": 0, "frozen": 0, "dead": 0}
        jobs.log(jid, f"Итог: живых {res.get('ok', 0)}, ЗАМОРОЖЕНО {res.get('frozen', 0)}, не вошли {res.get('dead', 0)}")
        jobs.finish(jid, result=res)

    jid = jobs.run_bg("Проверка на заморозку", task, len(workers))
    return redirect(f"/job/{jid}/view")


def _start_check_job(accounts):
    def task(jid):
        jobs.set_progress(jid, 0, len(accounts))
        jobs.log(jid, f"Проверяю {len(accounts)} аккаунтов...")

        def cb(n, total, msg):
            jobs.set_progress(jid, n, total)
            jobs.log(jid, msg)
        res = asyncio.run(analytics.check_many(
            accounts, store, progress_cb=cb,
            cancel_cb=lambda: jobs.is_cancelled(jid)))
        if jobs.is_cancelled(jid):
            jobs.log(jid, "⛔ Остановлено пользователем")
        jobs.log(jid, f"Готово: живых {res.get('ok', 0)}, ❄ заморожено {res.get('frozen', 0)}, мёртвых {res.get('dead', 0)}")
        jobs.finish(jid, result=res)
    jid = jobs.run_bg("Проверка аккаунтов", task, len(accounts))
    return redirect(f"/job/{jid}/view")


@app.route("/export.csv")
def export_csv():
    import csv
    import io
    ids = _ids_from(request.args.get("ids", ""))
    accounts = store.list_accounts()
    if ids:
        accounts = [a for a in accounts if a.id in ids]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "label", "username", "tg_user_id", "age_est", "group", "status", "proxy", "last_error"])
    for a in accounts:
        age = analytics.estimate_age(a.tg_user_id) if a.tg_user_id else ""
        proxy = f"{a.proxy['scheme']}://{a.proxy['hostname']}:{a.proxy['port']}" if a.proxy else ""
        w.writerow([a.id, a.label, a.username or "", a.tg_user_id or "", age,
                    a.group_label, a.status, proxy, (a.last_error or "")])
    from flask import Response
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=accounts.csv"})


@app.route("/accounts/add", methods=["POST"])
def accounts_add():
    f = request.form
    try:
        proxy = analytics.parse_proxy(f.get("proxy", ""))
        api_id, api_hash = resolve_api(f)
    except Exception as e:  # noqa: BLE001
        return redir("/", err=str(e))
    ss = f["session_string"].strip()
    try:
        who = run_async(analytics.whoami(api_id, api_hash, ss, proxy))
    except Exception as e:  # noqa: BLE001
        return redir("/", err=f"Сессия не ожила: {e}")
    store.add_account(f["label"], api_id, api_hash, ss, who["id"], who["username"],
                      proxy=proxy, group_label=f.get("group_label", "").strip())
    return redir("/", msg=f"Добавлен @{who['username']} (id {who['id']})")


@app.route("/accounts/convert", methods=["POST"])
def accounts_convert():
    f = request.form
    try:
        proxy = analytics.parse_proxy(f.get("proxy", ""))
        api_id, api_hash = resolve_api(f)
    except Exception as e:  # noqa: BLE001
        return redir("/", err=str(e))
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "in.session"
        path.write_bytes(request.files["file"].read())
        try:
            ss = converter.telethon_to_pyrogram(path, api_id)
        except Exception as e:  # noqa: BLE001
            return redir("/", err=f"Не смог конвертировать: {e}")
    try:
        who = run_async(analytics.whoami(api_id, api_hash, ss, proxy))
    except Exception as e:  # noqa: BLE001
        return redir("/", err=f"Сконвертировал, но сессия не ожила: {e}")
    store.add_account(f["label"], api_id, api_hash, ss, who["id"], who["username"],
                      proxy=proxy, group_label=f.get("group_label", "").strip())
    return redir("/", msg=f"Сконвертирован и добавлен @{who['username']}")


@app.route("/login", methods=["GET"])
def login_form():
    return render_template("login.html", stage="start")


@app.route("/login/start", methods=["POST"])
def login_start():
    f = request.form
    try:
        proxy = analytics.parse_proxy(f.get("proxy", ""))
        api_id, api_hash = resolve_api(f)
        phone = f["phone"].strip()
        if not phone:
            raise ValueError("Укажи номер телефона")
        ss, pch = run_async(analytics.send_login_code(api_id, api_hash, phone, proxy))
    except Exception as e:  # noqa: BLE001
        return render_template("login.html", stage="start", err=err_detail(e), form=f)
    lid = uuid.uuid4().hex
    _pending[lid] = {
        "api_id": api_id, "api_hash": api_hash, "phone": phone,
        "session_string": ss, "phone_code_hash": pch, "proxy": proxy,
        "label": (f.get("label", "").strip() or phone),
        "group": f.get("group_label", "").strip(),
    }
    return render_template("login.html", stage="code", login_id=lid, phone=phone)


@app.route("/login/code", methods=["POST"])
def login_code():
    f = request.form; lid = f["login_id"]; p = _pending.get(lid)
    if not p:
        return redir("/", err="Сессия входа истекла, начни заново")
    code = f["code"].strip().replace(" ", "")
    try:
        res = run_async(analytics.login_submit_code(
            p["api_id"], p["api_hash"], p["session_string"],
            p["phone"], p["phone_code_hash"], code, p["proxy"]))
    except Exception as e:  # noqa: BLE001
        return render_template("login.html", stage="code", login_id=lid,
                               phone=p["phone"], err=err_detail(e))
    if res.get("need_password"):
        p["session_string"] = res["session_string"]
        return render_template("login.html", stage="password", login_id=lid, phone=p["phone"])
    _store_logged_in(p, res); _pending.pop(lid, None)
    return redir("/", msg=f"Добавлен @{res['username']} ({p['phone']})")


@app.route("/login/password", methods=["POST"])
def login_password():
    f = request.form; lid = f["login_id"]; p = _pending.get(lid)
    if not p:
        return redir("/", err="Сессия входа истекла, начни заново")
    try:
        res = run_async(analytics.login_submit_password(
            p["api_id"], p["api_hash"], p["session_string"], f["password"], p["proxy"]))
    except Exception as e:  # noqa: BLE001
        return render_template("login.html", stage="password", login_id=lid,
                               phone=p["phone"], err=err_detail(e))
    _store_logged_in(p, res); _pending.pop(lid, None)
    return redir("/", msg=f"Добавлен @{res['username']} ({p['phone']})")


def _store_logged_in(p: dict, res: dict) -> None:
    store.add_account(
        p["label"], p["api_id"], p["api_hash"], res["session_string"],
        res["id"], res["username"], proxy=p["proxy"], group_label=p["group"],
    )


@app.route("/accounts/check_all", methods=["POST"])
def accounts_check_all():
    group = request.form.get("group", "")
    accounts = store.list_accounts(group or None)
    if not accounts:
        return redir("/", err="Нет аккаунтов для проверки")
    return _start_check_job(accounts)


@app.route("/accounts/proxy", methods=["POST"])
def accounts_proxy():
    try:
        store.set_proxy(int(request.form["account_id"]),
                        analytics.parse_proxy(request.form.get("proxy", "")))
    except Exception as e:  # noqa: BLE001
        return redir("/", err=f"Прокси: {e}")
    return redir("/", msg="Прокси обновлён")


# ---------- раздел «Прокси» ----------
@app.route("/proxy")
def proxy_page():
    accounts = store.list_accounts()
    rows = []
    with_own = 0
    for a in accounts:
        own = _proxy_to_str(a.proxy)
        if own:
            with_own += 1
        rows.append({"a": a, "own": own})
    return render_template("proxy.html", active="proxy", rows=rows,
                           shared=shared_proxy_str_value(),
                           total=len(accounts), with_own=with_own,
                           msg=request.args.get("msg", ""),
                           err=request.args.get("err", ""))


def shared_proxy_str_value() -> str:
    import json as _json
    sp = store.get_setting("shared_proxy")
    if not sp:
        return ""
    try:
        return _proxy_to_str(_json.loads(sp))
    except Exception:  # noqa: BLE001
        return ""


@app.route("/proxy/shared", methods=["POST"])
def proxy_shared():
    import json as _json
    raw = (request.form.get("shared_proxy") or "").strip()
    if not raw:
        store.set_setting("shared_proxy", "")
        return redir("/proxy", msg="Общий прокси очищен")
    try:
        proxy = analytics.parse_proxy(raw)
    except Exception as e:  # noqa: BLE001
        return redir("/proxy", err=f"Прокси: {e}")
    store.set_setting("shared_proxy", _json.dumps(proxy))
    msg = "Общий прокси сохранён — применяется ко всем, у кого нет своего"
    if request.form.get("force_all"):
        for a in store.list_accounts():
            store.set_proxy(a.id, None)
        msg = "Общий прокси включён для ВСЕХ (индивидуальные очищены)"
    return redir("/proxy", msg=msg)


@app.route("/proxy/one", methods=["POST"])
def proxy_one():
    aid = _to_int(request.form.get("account_id"))
    raw = (request.form.get("proxy") or "").strip()
    if not aid:
        return redir("/proxy", err="Нет аккаунта")
    if not raw:
        store.set_proxy(aid, None)
        return redir("/proxy", msg="Свой прокси убран (аккаунт пойдёт через общий)")
    try:
        store.set_proxy(aid, analytics.parse_proxy(raw))
    except Exception as e:  # noqa: BLE001
        return redir("/proxy", err=f"Прокси: {e}")
    return redir("/proxy", msg="Прокси аккаунта сохранён")


@app.route("/proxy/bulk", methods=["POST"])
def proxy_bulk():
    """Список прокси (по одному в строке) раздаётся аккаунтам по порядку: строка i → аккаунт i."""
    lines = [x.strip() for x in (request.form.get("proxies") or "").splitlines() if x.strip()]
    if not lines:
        return redir("/proxy", err="Список прокси пуст")
    accounts = store.list_accounts()
    set_n = 0
    bad = []
    for a, line in zip(accounts, lines):
        try:
            store.set_proxy(a.id, analytics.parse_proxy(line))
            set_n += 1
        except Exception as e:  # noqa: BLE001
            bad.append(f"{a.label}: {e}")
    msg = f"Роздано прокси по аккаунтам: {set_n}"
    if len(lines) > len(accounts):
        msg += f" (лишних строк: {len(lines) - len(accounts)} — аккаунтов меньше)"
    elif len(lines) < len(accounts):
        msg += f" (аккаунтов без прокси осталось: {len(accounts) - len(lines)})"
    if bad:
        return redir("/proxy", err="Ошибки: " + "; ".join(bad[:3]))
    return redir("/proxy", msg=msg)


@app.route("/proxy/clear_all", methods=["POST"])
def proxy_clear_all():
    for a in store.list_accounts():
        store.set_proxy(a.id, None)
    return redir("/proxy", msg="Индивидуальные прокси очищены у всех (останется общий, если задан)")


@app.route("/accounts/group", methods=["POST"])
def accounts_group():
    store.set_group(int(request.form["account_id"]), request.form.get("group_label", "").strip())
    return redir("/", msg="Группа обновлена")


@app.route("/accounts/delete", methods=["POST"])
def accounts_delete():
    store.delete_account(int(request.form["account_id"]))
    return redir("/", msg="Аккаунт удалён")


# ---------- анализ ----------
@app.route("/analyze", methods=["GET"])
def analyze_form():
    return render_template("analyze.html", accounts=store.list_accounts(), stats=None)


def _cpm_verdict(cpm):
    """Грубая оценка выгодности CPM (цена за 1000 просмотров), ориентир по рынку TG."""
    if cpm is None:
        return None
    if cpm <= 150:
        return ("дёшево — брать", "ok")
    if cpm <= 400:
        return ("норма", "new")
    if cpm <= 800:
        return ("дороговато", "warn")
    return ("дорого", "bad")


@app.route("/analyze", methods=["POST"])
def analyze_run():
    f = request.form
    account_id = f.get("account_id", "auto"); chat = (f.get("chat") or "").strip()
    limit = max(10, min(2000, _to_int(f.get("limit"), 300) or 300))
    tz = _to_int(f.get("tz_offset_hours"), 0) or 0
    price = _to_float(f.get("price"))

    if account_id == "auto":
        acc = store.pick_account(); acc_id = acc.id if acc else None
    else:
        acc_id = _to_int(account_id)

    stats, err, buy = None, "", None
    conn = store.get_connection(acc_id) if acc_id else None
    if not conn:
        err = "Нет доступного живого аккаунта"
    else:
        api_id, api_hash, ss, proxy = conn
        try:
            s = run_async(analytics.analyze_chat(api_id, api_hash, ss, chat,
                                                 limit=limit, tz_offset_hours=tz, proxy=proxy))
            stats = s.to_dict(); store.mark_used(acc_id)
            if price and stats.get("avg_views"):
                cpv = round(price / stats["avg_views"], 4)
                cpm = round(price / stats["avg_views"] * 1000, 2)
                verdict, cls = _cpm_verdict(cpm)
                buy = {"price": price, "cpv": cpv, "cpm": cpm,
                       "verdict": verdict, "cls": cls}
        except Exception as e:  # noqa: BLE001
            err = str(e)
    return render_template("analyze.html", accounts=store.list_accounts(),
                           stats=stats, err=err, chat=chat, buy=buy,
                           price=price or "")


@app.route("/dialogs/<int:account_id>")
def dialogs(account_id: int):
    conn = store.get_connection(account_id)
    rows, err = [], ""
    if not conn:
        err = "Аккаунт не найден"
    else:
        api_id, api_hash, ss, proxy = conn
        try:
            rows = run_async(analytics.list_dialogs(api_id, api_hash, ss, proxy=proxy))
            store.mark_used(account_id)
        except Exception as e:  # noqa: BLE001
            err = str(e)
    return render_template("dialogs.html", rows=rows, err=err)


# ---------- закупка рекламы + монетизация (ROI) ----------
def _deal_metrics(d):
    """CPV, CPM, CPA (цена за подписчика), выручка, прибыль, ROI% для одной сделки."""
    m = {"cpv": None, "cpm": None, "cpa": None, "profit": None, "roi": None}
    if d.price and d.avg_views:
        m["cpv"] = round(d.price / d.avg_views, 4)
        m["cpm"] = round(d.price / d.avg_views * 1000, 2)
    if d.price and d.signups:
        m["cpa"] = round(d.price / d.signups, 2)
    if d.price is not None:
        m["profit"] = round((d.revenue or 0) - d.price, 2)
        if d.price > 0:
            m["roi"] = round(((d.revenue or 0) - d.price) / d.price * 100, 1)
    return m


@app.route("/deals")
def deals():
    items = store.list_deals()
    rows = []
    spent = revenue = signups = 0.0
    paid_spent = 0.0  # потрачено только по оплаченным/вышедшим
    for d in items:
        m = _deal_metrics(d)
        signal = None
        roi = m.get("roi")
        if roi is not None and d.status in ("оплачено", "вышло"):
            if roi >= 50:
                signal = ("🔁 масштабируй / повтори", "ok")
            elif roi >= 0:
                signal = ("ок, в плюсе", "new")
            else:
                signal = ("🚫 больше не брать", "bad")
        rows.append({"d": d, "m": m, "signal": signal})
        signups += d.signups or 0
        revenue += d.revenue or 0
        if d.price:
            spent += d.price
            if d.status in ("оплачено", "вышло"):
                paid_spent += d.price
    net = revenue - paid_spent
    roi_total = round(net / paid_spent * 100, 1) if paid_spent else None
    cpa_total = round(paid_spent / signups, 2) if signups else None
    # лучшая площадка по ROI среди тех, где есть и расход, и выручка
    best = None
    for r in rows:
        d = r["d"]
        if d.price and (d.revenue or 0) > 0:
            roi = r["m"]["roi"]
            if roi is not None and (best is None or roi > best["roi"]):
                best = {"channel": d.channel, "roi": roi}
    kpi = {
        "spent": round(spent, 2), "paid_spent": round(paid_spent, 2),
        "revenue": round(revenue, 2), "net": round(net, 2),
        "signups": int(signups), "roi_total": roi_total,
        "cpa_total": cpa_total, "best": best, "count": len(items),
    }
    return render_template("deals.html", active="deals", rows=rows, kpi=kpi,
                           bot_username=_sales_bot(),
                           reminders=store.due_reminders(),
                           msg=request.args.get("msg", ""),
                           err=request.args.get("err", ""))


_AD_TEMPLATES = {
    "YouTube / Instagram (доступ)": [
        "📺 YouTube тормозит и не грузит? Врубай быстрый VPN — смотри без лагов и рекламы.\nЗаходи → @{bot}",
        "📸 Instagram и любимые сервисы снова работают. Быстро, без ограничений.\nПодключайся → @{bot}",
    ],
    "Крипта / трейдинг": [
        "💸 Биржи и кошельки открываются отовсюду. Стабильный VPN для трейдинга без сбоев.\n@{bot}",
        "🔐 Торгуй спокойно: доступ к биржам + приватность. Проверь скорость сам.\n@{bot}",
    ],
    "Игры": [
        "🎮 Пинг скачет, регион блокирует? VPN для игр — низкий пинг и доступ куда угодно.\n@{bot}",
        "🕹 Зайди в любой регион и играй без тормозов. Быстрый VPN.\n@{bot}",
    ],
    "Общий / свобода": [
        "🌍 Интернет без границ и тормозов. Один клик — и доступ ко всему.\n@{bot}",
        "⚡️ Быстрый VPN без ограничений. Попробуй — первый доступ за секунды.\n@{bot}",
    ],
}


@app.route("/creatives", methods=["GET", "POST"])
def creatives_page():
    bot = _sales_bot()
    templates = {cat: [t.format(bot=bot) for t in arr] for cat, arr in _AD_TEMPLATES.items()}
    generated, gen_err = [], ""
    audience = ""
    if request.method == "POST":
        audience = (request.form.get("audience") or "").strip()
        if not ai.available(store):
            gen_err = "Для генерации подключи ключ Claude в разделе «Агент-разведчик»."
        elif not audience:
            gen_err = "Опиши аудиторию/боль."
        else:
            try:
                generated = ai.draft_ad(store, audience, bot)
            except Exception as e:  # noqa: BLE001
                gen_err = f"ИИ не сгенерировал: {str(e)[:100]}"
    return render_template("creatives.html", active="creatives", templates=templates,
                           generated=generated, gen_err=gen_err, audience=audience,
                           ai_on=ai.available(store), bot=bot)


@app.route("/money")
def money_page():
    items = store.list_deals()
    paid_spent = revenue = signups = 0.0
    ranked = []
    for d in items:
        m = _deal_metrics(d)
        if d.price and d.status in ("оплачено", "вышло"):
            paid_spent += d.price
        revenue += d.revenue or 0
        signups += d.signups or 0
        if d.price and (d.revenue or 0) > 0 and m.get("roi") is not None:
            ranked.append({"channel": d.channel, "roi": m["roi"],
                           "spent": d.price, "revenue": d.revenue,
                           "cpa": m.get("cpa")})
    net = revenue - paid_spent
    cpa = round(paid_spent / signups, 2) if signups else None
    rev_per = round(revenue / signups, 2) if signups else None
    roi_total = round(net / paid_spent * 100, 1) if paid_spent else None
    ranked.sort(key=lambda x: x["roi"], reverse=True)
    top = ranked[:5]
    worst = [r for r in ranked if r["roi"] < 0][-5:]

    # калькулятор: бюджет -> подписки/выручка по текущему CPA
    budget = _to_float(request.args.get("budget"))
    calc = None
    if budget and cpa:
        est_clients = int(budget / cpa)
        est_revenue = round(est_clients * rev_per, 0) if rev_per else None
        est_profit = round((est_revenue or 0) - budget, 0) if est_revenue is not None else None
        calc = {"budget": budget, "clients": est_clients, "revenue": est_revenue,
                "profit": est_profit,
                "alloc": top[:3]}  # куда разложить — топ по ROI
    kpi = {"paid_spent": round(paid_spent, 2), "revenue": round(revenue, 2),
           "net": round(net, 2), "signups": int(signups), "cpa": cpa,
           "rev_per": rev_per, "roi_total": roi_total}
    return render_template("money.html", active="money", kpi=kpi, top=top,
                           worst=worst, calc=calc, has_cpa=bool(cpa),
                           budget=request.args.get("budget", ""))


@app.route("/deals/add", methods=["POST"])
def deals_add():
    f = request.form
    channel = (f.get("channel") or "").strip()
    if not channel:
        return redir("/deals", err="Укажи канал")
    store.add_deal(
        channel=channel,
        subscribers=_to_int(f.get("subscribers")),
        avg_views=_to_int(f.get("avg_views")),
        price=_to_float(f.get("price")),
        note=(f.get("note") or "").strip(),
        ref_code=_make_ref_code(channel),
    )
    return redir("/deals", msg="Площадка добавлена — у неё теперь своя реф-ссылка для подсчёта подписок")


@app.route("/deals/status", methods=["POST"])
def deals_status():
    store.update_deal_status(_to_int(request.form.get("deal_id")), request.form.get("status", ""))
    return redir("/deals", msg="Статус обновлён")


@app.route("/deals/update", methods=["POST"])
def deals_update():
    f = request.form
    did = _to_int(f.get("deal_id"))
    if not did:
        return redir("/deals", err="Нет сделки")
    fields = {}
    if "price" in f:
        fields["price"] = _to_float(f.get("price"))
    if "signups" in f:
        fields["signups"] = _to_int(f.get("signups"), 0) or 0
    if "revenue" in f:
        fields["revenue"] = _to_float(f.get("revenue"), 0) or 0
    if "subscribers" in f:
        fields["subscribers"] = _to_int(f.get("subscribers"))
    if "avg_views" in f:
        fields["avg_views"] = _to_int(f.get("avg_views"))
    if (f.get("note") or "").strip():
        fields["note"] = f.get("note").strip()
    store.update_deal(did, **fields)
    return redir("/deals", msg="Сохранено")


@app.route("/deals/delete", methods=["POST"])
def deals_delete():
    store.delete_deal(_to_int(request.form.get("deal_id")))
    return redir("/deals", msg="Удалено")


@app.route("/deals/remind", methods=["POST"])
def deals_remind():
    rem = store.due_reminders()
    if not rem:
        return redir("/deals", msg="Напоминаний нет — все сделки в порядке")
    text = "🔔 Напоминания по закупке:\n\n" + "\n".join(rem)
    ok, err = _bot_notify(text)
    if ok:
        return redir("/deals", msg=f"Отправил {len(rem)} напоминаний в бот")
    return redir("/deals", err=f"Бот не отправил ({err}). Напоминаний: {len(rem)}")


@app.route("/settings/sales_bot", methods=["POST"])
def settings_sales_bot():
    u = (request.form.get("sales_bot_username") or "").strip().lstrip("@")
    store.set_setting("sales_bot_username", u or "prowg_bot")
    return redir("/deals", msg="Бот продаж сохранён")


@app.route("/api/signup")
def api_signup():
    """Засчитать подписку/оплату по реф-коду. Дёргается ботом продаж:
    http://127.0.0.1:8000/api/signup?code=<ref>&n=1  (можно &revenue=299)
    """
    from flask import jsonify
    code = (request.args.get("code") or "").strip()
    n = _to_int(request.args.get("n"), 1) or 1
    rev = _to_float(request.args.get("revenue"))
    if not code:
        return jsonify({"ok": False, "error": "нет code"}), 400
    ok = store.inc_signup(code, n)
    if ok and rev:
        d = store.deal_by_ref(code)
        if d:
            store.update_deal(d.id, revenue=(d.revenue or 0) + rev * n)
    return jsonify({"ok": ok})


def main():
    port = int(os.environ.get("APP_PORT", "8000"))
    app.run(host="127.0.0.1", port=port, threaded=True)


if __name__ == "__main__":
    main()
