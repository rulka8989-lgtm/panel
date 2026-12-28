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

from . import analytics, converter, jobs
from .store import Store

app = Flask(__name__)
store = Store()

PANEL_VERSION = "28"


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


@app.route("/profile", methods=["GET"])
def profile_form():
    ids = _ids_from(request.args.get("ids", ""))
    allacc = store.list_accounts()
    selected = [a for a in allacc if a.id in ids] if ids else allacc
    return render_template("profile.html", active="profile", selected=selected,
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
    try:
        check_delay = max(1.0, float(f.get("check_delay") or 3))
    except ValueError:
        check_delay = 3.0
    try:
        acc_pause = max(0.0, float(f.get("acc_pause") or 6))
    except ValueError:
        acc_pause = 6.0

    def task(jid):
        local_pool = list(pool)
        jobs.set_progress(jid, 0, len(accounts))
        jobs.log(jid, f"Список: {len(local_pool)} юзернеймов. Аккаунтов: {len(accounts)}.")
        claimed = []
        for i, a in enumerate(accounts):
            if jobs.is_cancelled(jid):
                jobs.log(jid, "⛔ Остановлено. Занято до остановки: " + (", ".join(claimed) or "ничего"))
                break
            if not local_pool:
                jobs.log(jid, "Свободных кандидатов не осталось — стоп.")
                break
            jobs.log(jid, f"▶ {a.label}: ищу свободный из {len(local_pool)}...")
            conn = store.get_connection(a.id)
            if not conn:
                continue
            api_id, api_hash, ss, proxy = conn

            def cb(u, st, _lbl=a.label):
                jobs.log(jid, f"   {_lbl}: @{u} — {st}")
            try:
                r = asyncio.run(analytics.claim_username(
                    api_id, api_hash, ss, proxy,
                    candidates=list(local_pool), check_delay=check_delay, progress_cb=cb))
            except Exception as e:  # noqa: BLE001
                r = {"claimed": None, "taken": [], "error": str(e)[:120]}
                jobs.log(jid, f"   {a.label}: ошибка — {e}")
            for t in r.get("taken", []):
                if t in local_pool:
                    local_pool.remove(t)
            if r.get("claimed"):
                if r["claimed"] in local_pool:
                    local_pool.remove(r["claimed"])
                store.set_health(a.id, "ready", a.tg_user_id, r["claimed"])
                claimed.append(f"{a.label} → @{r['claimed']}")
                jobs.log(jid, f"✓ {a.label} занял @{r['claimed']}")
            else:
                jobs.log(jid, f"✗ {a.label}: ничего свободного не нашёл")
            jobs.set_progress(jid, i + 1, len(accounts))
            if i < len(accounts) - 1 and local_pool and acc_pause:
                jobs.log(jid, f"   пауза {acc_pause:g} сек...")
                time.sleep(acc_pause)
        jobs.finish(jid, result={"claimed": claimed, "left": len(local_pool)})

    jid = jobs.run_bg("Занятие юзернеймов", task, len(accounts))
    return redirect(f"/job/{jid}/view")


@app.route("/account/<int:account_id>")
def account_detail(account_id: int):
    acc = store.get_account(account_id)
    conn = store.get_connection(account_id)
    if not acc or not conn:
        return render_template("account.html", acc=acc, err="Аккаунт не найден", proxy=None)
    # Страница открывается мгновенно; данные подтянет JS через /account/<id>/health
    return render_template("account.html", acc=acc, err="", proxy=conn[3])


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


@app.route("/accounts/check_selected", methods=["POST"])
def accounts_check_selected():
    ids = _ids_from(request.form.get("ids", ""))
    accounts = [a for a in store.list_accounts() if a.id in ids]
    if not accounts:
        return redir("/", err="Не выбраны аккаунты")
    return _start_check_job(accounts)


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
        jobs.log(jid, f"Готово: живых {res['ok']}, мёртвых {res['dead']}")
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
        rows.append({"d": d, "m": m})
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
                           msg=request.args.get("msg", ""),
                           err=request.args.get("err", ""))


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
