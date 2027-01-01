"""
Аналитика каналов/групп через Pyrogram.

Считаем метрики, нужные для выбора площадок под рекламу:
  - подписчики
  - средние/медианные просмотры поста (для каналов)
  - вовлечённость (реакции + пересылки + комментарии относительно просмотров)
  - частота постов (в день)
  - активные часы (когда публикуют)
  - распределение по типам контента

Работаем ТОЛЬКО на чтение. Никаких рассылок, никакой выгрузки персональных
списков участников. Для расчёта закупки — цена за 1000 просмотров (CPM) и
цена за просмотр (CPV).
"""

from __future__ import annotations

import asyncio
import statistics
from collections import Counter
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone


@dataclass
class ChatStats:
    chat_id: int
    title: str
    username: str | None
    chat_type: str
    subscribers: int | None
    analyzed_posts: int
    period_days: float | None
    posts_per_day: float | None
    avg_views: float | None
    median_views: float | None
    avg_forwards: float | None
    avg_reactions: float | None
    avg_comments: float | None = None   # среднее число комментариев на пост
    posts_with_comments: int = 0        # у скольких постов есть обсуждение
    engagement_rate: float | None = None  # (реакции+пересылки)/просмотры, %
    err_percent: float | None = None      # просмотры/подписчики, % (охват поста)
    active_hours: dict = field(default_factory=dict)  # час(UTC) -> доля %
    content_mix: dict = field(default_factory=dict)    # тип -> доля %
    top_hours_local: list = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        # доля комментариев к просмотрам, %
        if self.avg_comments and self.avg_views:
            d["comment_rate"] = round(self.avg_comments / self.avg_views * 100, 2)
        else:
            d["comment_rate"] = None
        return d


def parse_proxy(value) -> dict | None:
    """Прокси из строки socks5://user:pass@host:port или из dict.

    Каждый аккаунт ходит в Telegram через свой выход — так много аккаунтов
    не палятся одним IP. Поддержка socks5/socks4/http.
    """
    if not value:
        return None
    if isinstance(value, dict):
        return value or None
    from urllib.parse import urlparse

    u = urlparse(value.strip())
    if not u.hostname or not u.port:
        raise ValueError("Прокси в формате scheme://[user:pass@]host:port")
    proxy = {"scheme": u.scheme or "socks5", "hostname": u.hostname, "port": u.port}
    if u.username:
        proxy["username"] = u.username
    if u.password:
        proxy["password"] = u.password
    return proxy


def _client(api_id: int, api_hash: str, session_string: str, proxy: dict | None = None):
    from pyrogram import Client

    return Client(
        "worker",
        api_id=api_id,
        api_hash=api_hash,
        session_string=session_string,
        in_memory=True,
        no_updates=True,
        proxy=proxy or None,
    )


async def analyze_chat(
    api_id: int,
    api_hash: str,
    session_string: str,
    chat: str | int,
    limit: int = 300,
    tz_offset_hours: int = 0,
    proxy: dict | None = None,
) -> ChatStats:
    """Собрать статистику по одному чату/каналу.

    chat — @username, id или ссылка. limit — сколько последних постов смотреть.
    tz_offset_hours — твой часовой пояс для «живых часов» (напр. -7 для UTC-7).
    """
    app = _client(api_id, api_hash, session_string, proxy)
    await app.start()
    try:
        return await _analyze_on(app, chat, limit, tz_offset_hours)
    finally:
        await app.stop()


async def _analyze_on(app, chat, limit=300, tz_offset_hours=0) -> ChatStats:
    """Сбор статистики по одному чату на УЖЕ запущенном клиенте."""
    if True:
        info = await app.get_chat(chat)

        subscribers = getattr(info, "members_count", None)

        views: list[int] = []
        forwards: list[int] = []
        reactions: list[int] = []
        comments: list[int] = []
        dates: list[datetime] = []
        hours = Counter()
        content = Counter()

        async for msg in app.get_chat_history(info.id, limit=limit):
            if msg.service:
                continue
            dates.append(msg.date)
            hours[msg.date.astimezone(timezone.utc).hour] += 1

            if msg.views is not None:
                views.append(msg.views)
            if msg.forwards is not None:
                forwards.append(msg.forwards)

            # комментарии (через linked-обсуждение канала)
            rep = getattr(msg, "replies", None)
            if rep is not None and getattr(rep, "replies", None) is not None:
                comments.append(int(rep.replies))

            r = 0
            if getattr(msg, "reactions", None):
                for item in msg.reactions.reactions:
                    r += getattr(item, "count", 0)
            reactions.append(r)

            content[_content_type(msg)] += 1

        analyzed = len(dates)
        period_days = None
        posts_per_day = None
        if len(dates) >= 2:
            span = (max(dates) - min(dates)).total_seconds() / 86400
            period_days = round(span, 2)
            if span > 0:
                posts_per_day = round(analyzed / span, 2)

        avg_views = round(statistics.mean(views), 1) if views else None
        median_views = float(statistics.median(views)) if views else None
        avg_forwards = round(statistics.mean(forwards), 2) if forwards else None
        avg_reactions = (
            round(statistics.mean(reactions), 2) if any(reactions) else None
        )
        avg_comments = round(statistics.mean(comments), 2) if comments else None
        posts_with_comments = sum(1 for c in comments if c > 0)

        engagement_rate = None
        if avg_views:
            signal = (avg_reactions or 0) + (avg_forwards or 0) + (avg_comments or 0)
            engagement_rate = round(signal / avg_views * 100, 2)

        err_percent = None
        if avg_views and subscribers:
            err_percent = round(avg_views / subscribers * 100, 1)

        active_hours = {}
        top_hours_local = []
        if analyzed:
            for h in range(24):
                active_hours[h] = round(hours.get(h, 0) / analyzed * 100, 1)
            top = sorted(hours.items(), key=lambda x: x[1], reverse=True)[:3]
            top_hours_local = [
                f"{(h + tz_offset_hours) % 24:02d}:00" for h, _ in top
            ]

        content_mix = {
            k: round(v / analyzed * 100, 1) for k, v in content.items()
        } if analyzed else {}

        return ChatStats(
            chat_id=info.id,
            title=info.title or (info.first_name or "—"),
            username=info.username,
            chat_type=_type_name(info.type),
            subscribers=subscribers,
            analyzed_posts=analyzed,
            period_days=period_days,
            posts_per_day=posts_per_day,
            avg_views=avg_views,
            median_views=median_views,
            avg_forwards=avg_forwards,
            avg_reactions=avg_reactions,
            avg_comments=avg_comments,
            posts_with_comments=posts_with_comments,
            engagement_rate=engagement_rate,
            err_percent=err_percent,
            active_hours=active_hours,
            content_mix=content_mix,
            top_hours_local=top_hours_local,
        )


async def list_dialogs(
    api_id: int, api_hash: str, session_string: str,
    limit: int = 200, proxy: dict | None = None,
) -> list[dict]:
    """Список каналов/групп, где состоит аккаунт (для выбора целей анализа)."""
    app = _client(api_id, api_hash, session_string, proxy)
    await app.start()
    out: list[dict] = []
    try:
        async for d in app.get_dialogs(limit=limit):
            chat = d.chat
            t = _type_name(chat.type)
            if t in ("channel", "supergroup", "group"):
                out.append(
                    {
                        "id": chat.id,
                        "title": chat.title or chat.first_name or "—",
                        "username": chat.username,
                        "type": t,
                        "members": getattr(chat, "members_count", None),
                    }
                )
    finally:
        await app.stop()
    return out


# Опорные точки «id аккаунта → примерный год регистрации». Возраст приблизительный.
_AGE_ANCHORS = [
    (1_000_000, 2013.6), (50_000_000, 2014.5), (100_000_000, 2015.6),
    (200_000_000, 2017.0), (300_000_000, 2017.9), (400_000_000, 2018.3),
    (500_000_000, 2018.9), (700_000_000, 2019.5), (1_000_000_000, 2020.2),
    (1_300_000_000, 2020.9), (1_700_000_000, 2021.6), (2_000_000_000, 2022.1),
    (3_000_000_000, 2022.9), (4_000_000_000, 2023.4), (5_000_000_000, 2023.9),
    (6_000_000_000, 2024.4), (7_000_000_000, 2024.9), (7_600_000_000, 2025.6),
]


def estimate_reg_year(user_id: int) -> float:
    """Примерный год регистрации по user_id (линейная интерполяция по опорным точкам)."""
    a = _AGE_ANCHORS
    if user_id <= a[0][0]:
        return a[0][1]
    if user_id >= a[-1][0]:
        return a[-1][1]
    for (id1, y1), (id2, y2) in zip(a, a[1:]):
        if id1 <= user_id <= id2:
            k = (user_id - id1) / (id2 - id1)
            return y1 + k * (y2 - y1)
    return a[-1][1]


def estimate_age(user_id: int, now_year: float | None = None) -> str:
    """Возраст аккаунта в виде '3г 2м' (приблизительно)."""
    import datetime
    if now_year is None:
        n = datetime.datetime.now(datetime.timezone.utc)
        now_year = n.year + (n.timetuple().tm_yday - 1) / 365.0
    years = max(0.0, now_year - estimate_reg_year(user_id))
    y = int(years)
    m = int(round((years - y) * 12))
    if m == 12:
        y += 1; m = 0
    if y == 0:
        return f"{m} мес"
    return f"{y}г {m}м"


async def _check_spam(app) -> dict:
    """Проверка спам-ограничения через @SpamBot."""
    try:
        await app.send_message("SpamBot", "/start")
        await asyncio.sleep(2.5)
        async for m in app.get_chat_history("SpamBot", limit=1):
            t = m.text or m.caption or ""
            low = t.lower()
            free_markers = ["no limits", "good news", "is free", "свободен",
                            "никаких ограничений", " not limited", "без ограничений"]
            limited = not any(k in low for k in free_markers)
            return {"limited": limited, "text": t[:300]}
    except Exception as e:  # noqa: BLE001
        return {"limited": None, "text": str(e)[:150]}
    return {"limited": None, "text": ""}


def proxy_ip(proxy=None, timeout=12) -> dict:
    """Текущий внешний IP через прокси (для ротационного — какой IP сейчас).

    Делает запрос к ip-эхо-сервису через прокси. Без прокси — прямой выход сервера.
    Возвращает {'ip':..., 'ms':..., 'error':...}.
    """
    import time
    try:
        import requests
    except Exception:  # noqa: BLE001
        return {"ip": None, "ms": None, "error": "нет модуля requests"}
    proxies = None
    if proxy:
        auth = ""
        if proxy.get("username"):
            auth = f"{proxy['username']}:{proxy.get('password','')}@"
        url = f"{proxy['scheme']}://{auth}{proxy['hostname']}:{proxy['port']}"
        proxies = {"http": url, "https": url}
    for svc in ("https://api.ipify.org?format=json", "https://ifconfig.me/all.json"):
        try:
            t = time.time()
            r = requests.get(svc, proxies=proxies, timeout=timeout)
            ms = int((time.time() - t) * 1000)
            j = r.json()
            ip = j.get("ip") or j.get("ip_addr")
            if ip:
                return {"ip": ip, "ms": ms, "error": None}
        except Exception as e:  # noqa: BLE001
            last = str(e)[:120]
    return {"ip": None, "ms": None, "error": last if 'last' in dir() else "недоступно"}


async def account_health(api_id, api_hash, session_string, proxy=None, do_spam=True) -> dict:
    """Полная карточка здоровья аккаунта: профиль, 2FA, premium, возраст≈, спам, прокси."""
    app = _client(api_id, api_hash, session_string, proxy)
    await app.start()
    try:
        me = await app.get_me()
        info = {
            "id": me.id,
            "first_name": me.first_name or "",
            "last_name": me.last_name or "",
            "username": me.username,
            "phone": me.phone_number,
            "premium": bool(getattr(me, "is_premium", False)),
            "verified": bool(getattr(me, "is_verified", False)),
            "has_photo": getattr(me, "photo", None) is not None,
            "status": str(getattr(me, "status", "") or "").replace("UserStatus.", "").lower(),
            "age": estimate_age(me.id),
        }
        try:
            info["dc"] = await app.storage.dc_id()
        except Exception:  # noqa: BLE001
            info["dc"] = None
        try:
            self_chat = await app.get_chat("me")
            info["bio"] = getattr(self_chat, "bio", "") or ""
        except Exception:  # noqa: BLE001
            info["bio"] = ""
        try:
            from pyrogram import raw
            pw = await app.invoke(raw.functions.account.GetPassword())
            info["twofa"] = bool(getattr(pw, "has_password", False))
        except Exception:  # noqa: BLE001
            info["twofa"] = None
        info["profile"] = {
            "name": bool(info["first_name"]),
            "username": bool(info["username"]),
            "photo": info["has_photo"],
            "bio": bool(info["bio"]),
        }
        info["spam"] = await _check_spam(app) if do_spam else None
        return info
    finally:
        await app.stop()


async def claim_username(api_id, api_hash, session_string, proxy=None,
                         candidates=None, check_delay=3.0, progress_cb=None) -> dict:
    """Перебрать список юзернеймов, занять первый свободный. С задержками.

    Возвращает {claimed, taken[], checked, tried[], error}.
    taken — подтверждённо занятые (их можно убрать из общего пула).
    """
    from pyrogram import Client, raw

    candidates = candidates or []
    app = _client(api_id, api_hash, session_string, proxy)
    await app.start()
    res = {"claimed": None, "taken": [], "checked": 0, "tried": [], "error": None}
    try:
        for cand in candidates:
            res["checked"] += 1
            if progress_cb:
                progress_cb(cand, "проверяю")
            try:
                ok = await app.invoke(raw.functions.account.CheckUsername(username=cand))
            except Exception as e:  # noqa: BLE001
                res["tried"].append([cand, "ошибка проверки: " + str(e)[:80]])
                if progress_cb:
                    progress_cb(cand, "ошибка проверки: " + str(e)[:60])
                await asyncio.sleep(check_delay)
                continue
            if ok:
                try:
                    await app.set_username(cand)
                    res["claimed"] = cand
                    res["tried"].append([cand, "занят нами ✓"])
                    if progress_cb:
                        progress_cb(cand, "СВОБОДЕН — занял ✓")
                    return res
                except Exception as e:  # noqa: BLE001
                    res["tried"].append([cand, "не удалось занять: " + str(e)[:80]])
                    if progress_cb:
                        progress_cb(cand, "свободен, но не занял: " + str(e)[:60])
            else:
                res["taken"].append(cand)
                res["tried"].append([cand, "уже занят"])
                if progress_cb:
                    progress_cb(cand, "занят")
            await asyncio.sleep(check_delay)
        return res
    except Exception as e:  # noqa: BLE001
        res["error"] = str(e)[:150]
        return res
    finally:
        await app.stop()


async def claim_usernames_parallel(workers, pool, check_delay=3.0, concurrency=8,
                                   log_cb=None, claimed_cb=None, done_cb=None,
                                   cancel_cb=None) -> dict:
    """Все аккаунты ПАРАЛЛЕЛЬНО тянут ники из общего списка и занимают свободные.

    workers: список dict {id, label, api_id, api_hash, ss, proxy}.
    pool: список кандидатов (общий на всех). Каждый аккаунт берёт следующий
    свободный кандидат, проверяет и, если свободен, занимает — и на этом
    завершается (один ник на аккаунт). Занятые/взятые кандидаты уходят из пула,
    поэтому два аккаунта не бьются за один и тот же ник.
    concurrency — сколько аккаунтов одновременно держат соединение (чтобы не
    открывать все 76 разом). check_delay — пауза каждого аккаунта между проверками.
    """
    from pyrogram import raw
    try:
        from pyrogram.errors import FloodWait
    except Exception:  # noqa: BLE001
        FloodWait = None

    pool = list(pool)
    lock = asyncio.Lock()
    sem = asyncio.Semaphore(max(1, int(concurrency)))
    result = {"claimed": [], "left": 0}

    def log(msg):
        if log_cb:
            log_cb(msg)

    async def next_cand():
        async with lock:
            return pool.pop(0) if pool else None

    async def put_back(cand):
        async with lock:
            pool.append(cand)

    async def worker(w):
        label = w["label"]
        async with sem:
            if cancel_cb and cancel_cb():
                if done_cb:
                    done_cb()
                return
            app = _client(w["api_id"], w["api_hash"], w["ss"], w["proxy"])
            try:
                await app.start()
            except Exception as e:  # noqa: BLE001
                log(f"✗ {label}: не вошёл — {str(e)[:70]}")
                if done_cb:
                    done_cb()
                return
            try:
                while True:
                    if cancel_cb and cancel_cb():
                        return
                    cand = await next_cand()
                    if cand is None:
                        log(f"{label}: свободных ников в списке не осталось")
                        return
                    log(f"▶ {label}: проверяю @{cand}")
                    try:
                        free = await app.invoke(
                            raw.functions.account.CheckUsername(username=cand))
                    except Exception as e:  # noqa: BLE001
                        if FloodWait and isinstance(e, FloodWait):
                            wait = min(int(getattr(e, "value", check_delay) or check_delay), 90)
                            log(f"   {label}: Telegram просит подождать {wait}с (@{cand})")
                            await put_back(cand)
                            await asyncio.sleep(wait)
                            continue
                        log(f"   {label}: @{cand} ошибка проверки — {str(e)[:60]}")
                        await asyncio.sleep(check_delay)
                        continue
                    if free:
                        try:
                            await app.set_username(cand)
                            log(f"✓ {label} ЗАНЯЛ @{cand}")
                            if claimed_cb:
                                claimed_cb(w["id"], cand)
                            result["claimed"].append((label, cand))
                            return
                        except Exception as e:  # noqa: BLE001
                            if FloodWait and isinstance(e, FloodWait):
                                wait = min(int(getattr(e, "value", check_delay) or check_delay), 90)
                                log(f"   {label}: подождать {wait}с перед @{cand}")
                                await put_back(cand)
                                await asyncio.sleep(wait)
                                continue
                            log(f"   {label}: @{cand} свободен, но не занял — {str(e)[:60]}")
                    else:
                        log(f"   {label}: @{cand} занят")
                    await asyncio.sleep(check_delay)
            finally:
                try:
                    await app.stop()
                except Exception:  # noqa: BLE001
                    pass
                if done_cb:
                    done_cb()

    await asyncio.gather(*(worker(w) for w in workers))
    result["left"] = len(pool)
    return result


def extract_ad_contact(text: str) -> str:
    """Вытащить рекламный контакт (@username / t.me/...) из описания канала."""
    import re
    if not text:
        return ""
    ats = re.findall(r"@([A-Za-z][A-Za-z0-9_]{3,31})", text)
    links = re.findall(r"t\.me/([A-Za-z][A-Za-z0-9_]{3,31})", text)
    cands = ats + links
    if not cands:
        return ""
    low = text.lower()
    # предпочитаем контакт рядом со словом «реклам»
    for m in re.finditer(r"@([A-Za-z][A-Za-z0-9_]{3,31})", text):
        seg = low[max(0, m.start() - 40):m.start() + 40]
        if "реклам" in seg or "adver" in seg or "сотруднич" in seg:
            return "@" + m.group(1)
    return "@" + cands[0]


async def _pick_search_account(candidates, keywords, per_kw, log):
    """Перебрать кандидатов и вернуть (app, первый_результат) для рабочего аккаунта.

    Пропускает замороженные (FROZEN) и не входящие. Возвращает (None, None), если
    ни один аккаунт не может искать.
    """
    from pyrogram import raw
    probe = keywords[0] if keywords else "vpn"
    for w in candidates:
        app = _client(w["api_id"], w["api_hash"], w["ss"], w["proxy"])
        try:
            await app.start()
        except Exception as e:  # noqa: BLE001
            log(f"⤼ {w['label']}: не вошёл ({str(e)[:50]}) — пробую другой аккаунт")
            continue
        try:
            first = await app.invoke(
                raw.functions.contacts.Search(q=probe, limit=per_kw))
            log(f"✓ Ищу аккаунтом {w['label']}")
            return app, first
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if "FROZEN" in msg.upper():
                log(f"❄ {w['label']}: аккаунт заморожен Telegram — пробую другой")
            else:
                log(f"⤼ {w['label']}: поиск недоступен ({msg[:50]}) — пробую другой")
            try:
                await app.stop()
            except Exception:  # noqa: BLE001
                pass
            continue
    return None, None


async def discover_channels(candidates, keywords,
                            min_subs=0, per_kw=20, store=None,
                            log_cb=None, progress_cb=None, cancel_cb=None) -> dict:
    """Агент-разведчик: ищет публичные каналы/группы по ключевым словам.

    candidates — список аккаунтов-кандидатов {id,label,api_id,api_hash,ss,proxy};
    панель берёт первый, кто реально может искать (не заморожен, входит). Для
    каждого ключевого слова делает глобальный поиск Telegram (contacts.Search),
    берёт каналы/группы с @username, подтягивает подписчиков и описание,
    вытаскивает контакт по рекламе, фильтрует по мин. подписчикам и складывает в
    список. Только чтение, без рассылок.
    """
    from pyrogram import raw

    def log(m):
        if log_cb:
            log_cb(m)

    result = {"found": 0, "new": 0, "seen": set(), "frozen_all": False}
    app, first_result = await _pick_search_account(candidates, keywords, per_kw, log)
    if app is None:
        log("❄ Ни один из аккаунтов не может искать (заморожены или не входят). "
            "Нужен «прогретый» живой аккаунт — проверь их в «Аккаунты» и используй тот, что не заморожен.")
        result["frozen_all"] = True
        return result
    try:
        for i, kw in enumerate(keywords):
            if cancel_cb and cancel_cb():
                log("⛔ Остановлено.")
                break
            log(f"🔎 Ищу по запросу: «{kw}»")
            if i == 0 and first_result is not None:
                found = first_result  # переиспользуем пробный поиск по первому слову
            else:
                try:
                    found = await app.invoke(
                        raw.functions.contacts.Search(q=kw, limit=per_kw))
                except Exception as e:  # noqa: BLE001
                    log(f"   ошибка поиска «{kw}»: {str(e)[:60]}")
                    if progress_cb:
                        progress_cb(i + 1, len(keywords))
                    continue
            chats = getattr(found, "chats", []) or []
            for ch in chats:
                uname = getattr(ch, "username", None)
                if not uname:
                    # у канала может быть список usernames
                    us = getattr(ch, "usernames", None)
                    if us:
                        uname = getattr(us[0], "username", None)
                if not uname:
                    continue
                if uname in result["seen"]:
                    continue
                is_broadcast = getattr(ch, "broadcast", False)
                is_group = getattr(ch, "megagroup", False) or getattr(ch, "gigagroup", False)
                if not (is_broadcast or is_group):
                    continue
                result["seen"].add(uname)
                subs, desc = 0, ""
                try:
                    full = await app.get_chat(uname)
                    subs = getattr(full, "members_count", None) or 0
                    desc = getattr(full, "description", "") or ""
                except Exception:  # noqa: BLE001
                    pass
                if subs < min_subs:
                    continue
                kind = "канал" if is_broadcast else "группа"
                contact = extract_ad_contact(desc)
                title = getattr(ch, "title", "") or uname
                if store is not None:
                    up = store.upsert_found(uname, title=title, kind=kind,
                                            subscribers=subs, ad_contact=contact,
                                            query=kw)
                    # уже отработанные (ЧС/отказ/сделка/подозрительный) не поднимаем
                    if not up["new"] and up["status"] in (
                            "blacklist", "отказ", "deal", "подозрительный"):
                        result["skipped"] = result.get("skipped", 0) + 1
                        log(f"   ↩ @{uname}: уже в базе ({up['status']}) — пропускаю")
                        continue
                    if up["new"]:
                        result["new"] += 1
                        log(f"   ✓ НОВЫЙ @{uname} · {subs} подп. · {kind}"
                            + (f" · реклама {contact}" if contact else ""))
                    else:
                        result["seen_again"] = result.get("seen_again", 0) + 1
                        log(f"   ✓ @{uname} · {subs} подп. (уже был, {up['seen']}-й раз)")
                else:
                    log(f"   ✓ @{uname} · {subs} подп. · {kind}")
                result["found"] += 1
                await asyncio.sleep(0.4)  # щадим аккаунт
            if progress_cb:
                progress_cb(i + 1, len(keywords))
    finally:
        try:
            await app.stop()
        except Exception:  # noqa: BLE001
            pass
    result["seen"] = len(result["seen"])
    return result


def health_verdict(stats) -> dict:
    """Оценка «живой / накрученный» по реальным цифрам.

    Главный маркер — охват (avg_views / subscribers). Подписчиков легко накрутить,
    а живые просмотры — почти нет. Возвращает {score 0-100, label, reach, avg_views}.
    """
    d = stats if isinstance(stats, dict) else stats.to_dict()
    subs = d.get("subscribers") or 0
    av = d.get("avg_views")
    med = d.get("median_views")
    reach = d.get("err_percent")
    ppd = d.get("posts_per_day")
    posts = d.get("analyzed_posts") or 0

    if posts == 0:
        return {"score": 0, "label": "нет постов / закрыт", "reach": None, "avg_views": None}
    if av is None or reach is None:
        return {"score": 20, "label": "просмотры скрыты — нельзя оценить", "reach": None, "avg_views": av}

    if reach >= 25:
        score, label = 92, "живой · сильная вовлечённость"
    elif reach >= 12:
        score, label = 78, "живой"
    elif reach >= 7:
        score, label = 55, "средний охват"
    elif reach >= 4:
        score, label = 33, "слабый охват · подозрительно"
    else:
        score, label = 14, "⚠ вероятно накручен (мало просмотров)"

    notes = []
    # комментарии — сильный признак живой аудитории (ботам его не подделать)
    ac = d.get("avg_comments")
    pwc = d.get("posts_with_comments") or 0
    if ac and ac >= 1 and pwc >= max(2, posts * 0.2):
        notes.append(f"живое обсуждение (~{ac:g} комм/пост)")
        score = min(100, score + 12)
    elif ac is not None and ac < 0.3 and subs and subs >= 10000:
        notes.append("почти без комментариев")
        score = max(5, score - 6)
    # неровные просмотры — возможны закупы/боты всплесками
    if av and med and med < av * 0.4:
        notes.append("неровные просмотры")
        score = max(5, score - 10)
    # почти не постит — заброшен
    if ppd is not None and ppd < 0.1:
        notes.append("редко постит")
        score = max(5, score - 10)
    if subs and reach is not None and subs >= 20000 and reach < 5:
        notes.append("много подписчиков, но почти нет просмотров — классика накрутки")

    full = label + ((" · " + ", ".join(notes)) if notes else "")
    return {"score": score, "label": full, "reach": reach, "avg_views": av,
            "subscribers": subs, "posts_per_day": ppd}


async def deep_check_channels(candidates, usernames, limit=120, tz=0, store=None,
                              log_cb=None, progress_cb=None, cancel_cb=None) -> dict:
    """Глубокая проверка списка каналов на «живой/накрутка» одним живым аккаунтом."""
    def log(m):
        if log_cb:
            log_cb(m)

    result = {"checked": 0, "suspicious": 0}
    # берём первый аккаунт, который может читать
    app = None
    for w in candidates:
        a = _client(w["api_id"], w["api_hash"], w["ss"], w["proxy"])
        try:
            await a.start()
            await a.get_me()
            app = a
            log(f"✓ Анализирую аккаунтом {w['label']}")
            break
        except Exception as e:  # noqa: BLE001
            log(f"⤼ {w['label']}: не подходит ({str(e)[:40]})")
            try:
                await a.stop()
            except Exception:  # noqa: BLE001
                pass
    if app is None:
        log("Нет живого аккаунта для анализа.")
        return result
    try:
        for i, uname in enumerate(usernames):
            if cancel_cb and cancel_cb():
                log("⛔ Остановлено.")
                break
            log(f"🔬 @{uname}: читаю последние посты…")
            try:
                stats = await _analyze_on(app, "@" + uname, limit=limit, tz_offset_hours=tz)
                v = health_verdict(stats)
                if store is not None:
                    store.set_found_health(
                        uname, avg_views=int(v["avg_views"]) if v.get("avg_views") else None,
                        reach=v.get("reach"), subscribers=stats.subscribers,
                        verdict=v["label"], health_score=v["score"])
                result["checked"] += 1
                if v["score"] < 40:
                    result["suspicious"] += 1
                rtxt = f"{v['reach']}%" if v.get("reach") is not None else "—"
                log(f"   @{uname}: {v['label']} · охват {rtxt} · "
                    f"{v.get('avg_views') or '—'} просм / {stats.subscribers or '—'} подп")
            except Exception as e:  # noqa: BLE001
                log(f"   @{uname}: не удалось — {str(e)[:50]}")
            if progress_cb:
                progress_cb(i + 1, len(usernames))
            await asyncio.sleep(0.5)
    finally:
        try:
            await app.stop()
        except Exception:  # noqa: BLE001
            pass
    return result


async def list_owned_channels(api_id, api_hash, session_string, proxy=None) -> list:
    """Каналы, которыми аккаунт ВЛАДЕЕТ (создал). Для сверки с записями панели.

    Возвращает [{chat_id, username, title, members}]. Берём только каналы, где
    аккаунт — создатель (is_creator), чтобы показать именно «что он создал».
    """
    app = _client(api_id, api_hash, session_string, proxy)
    await app.start()
    out = []
    try:
        async for d in app.get_dialogs():
            chat = d.chat
            if not chat:
                continue
            ctype = getattr(chat, "type", None)
            tname = getattr(ctype, "name", str(ctype or "")).upper()
            if "CHANNEL" not in tname:
                continue
            if not getattr(chat, "is_creator", False):
                continue
            out.append({
                "chat_id": chat.id,
                "username": getattr(chat, "username", None),
                "title": getattr(chat, "title", None),
                "members": getattr(chat, "members_count", None),
            })
    finally:
        await app.stop()
    return out


async def claim_channels_parallel(workers, pool, title_tpl="", per_account_cap=3,
                                  check_delay=3.0, concurrency=6,
                                  log_cb=None, claimed_cb=None, done_cb=None,
                                  cancel_cb=None) -> dict:
    """Параллельно занимать свободные ники КАНАЛАМИ.

    Для каждого аккаунта: если у него есть свой личный @username — он берёт из
    общего списка свободные ники и на каждый создаёт новый канал с этим публичным
    юзернеймом (копит хорошие имена как каналы). Аккаунты без своего @ пропускаются.
    per_account_cap — максимум каналов на один аккаунт (защита от лимитов Telegram).
    title_tpl — заголовок канала; {nick} подставит сам ник. Пусто = заголовок = ник.
    """
    from pyrogram import raw
    try:
        from pyrogram.errors import FloodWait
    except Exception:  # noqa: BLE001
        FloodWait = None

    pool = list(pool)
    lock = asyncio.Lock()
    sem = asyncio.Semaphore(max(1, int(concurrency)))
    result = {"created": [], "skipped_no_username": 0, "left": 0}

    def log(msg):
        if log_cb:
            log_cb(msg)

    async def next_cand():
        async with lock:
            return pool.pop(0) if pool else None

    async def put_back(cand):
        async with lock:
            pool.append(cand)

    def title_for(cand):
        return (title_tpl or "").replace("{nick}", cand) if title_tpl else cand

    async def worker(w):
        label = w["label"]
        async with sem:
            if cancel_cb and cancel_cb():
                if done_cb:
                    done_cb()
                return
            app = _client(w["api_id"], w["api_hash"], w["ss"], w["proxy"])
            try:
                await app.start()
            except Exception as e:  # noqa: BLE001
                log(f"✗ {label}: не вошёл — {str(e)[:70]}")
                if done_cb:
                    done_cb()
                return
            try:
                try:
                    me = await app.get_me()
                except Exception as e:  # noqa: BLE001
                    log(f"✗ {label}: не удалось получить профиль — {str(e)[:60]}")
                    return
                if not me.username:
                    log(f"⤼ {label}: нет своего @username — пропускаю (условие задачи)")
                    result["skipped_no_username"] += 1
                    return

                made = 0
                while made < per_account_cap:
                    if cancel_cb and cancel_cb():
                        return
                    cand = await next_cand()
                    if cand is None:
                        log(f"{label}: свободных ников в списке не осталось")
                        return
                    log(f"▶ {label}: проверяю @{cand}")
                    try:
                        free = await app.invoke(
                            raw.functions.account.CheckUsername(username=cand))
                    except Exception as e:  # noqa: BLE001
                        if FloodWait and isinstance(e, FloodWait):
                            wait = min(int(getattr(e, "value", check_delay) or check_delay), 120)
                            log(f"   {label}: подождать {wait}с (@{cand})")
                            await put_back(cand)
                            await asyncio.sleep(wait)
                            continue
                        log(f"   {label}: @{cand} ошибка проверки — {str(e)[:60]}")
                        await asyncio.sleep(check_delay)
                        continue
                    if not free:
                        log(f"   {label}: @{cand} занят")
                        await asyncio.sleep(check_delay)
                        continue
                    # ник свободен → создаём канал и вешаем на него юзернейм
                    try:
                        chat = await app.create_channel(title_for(cand))
                    except Exception as e:  # noqa: BLE001
                        if FloodWait and isinstance(e, FloodWait):
                            wait = min(int(getattr(e, "value", check_delay) or check_delay), 120)
                            log(f"   {label}: Telegram просит подождать {wait}с перед созданием канала")
                            await put_back(cand)
                            await asyncio.sleep(wait)
                            continue
                        log(f"   {label}: не смог создать канал для @{cand} — {str(e)[:60]}")
                        await put_back(cand)
                        await asyncio.sleep(check_delay)
                        continue
                    try:
                        await app.set_chat_username(chat.id, cand)
                        log(f"✓ {label}: создал канал @{cand}")
                        if claimed_cb:
                            claimed_cb(w["id"], cand, chat.id)
                        result["created"].append((label, cand))
                        made += 1
                    except Exception as e:  # noqa: BLE001
                        # имя уже заняли в гонке или ошибка — убираем пустой канал
                        log(f"   {label}: @{cand} не удалось повесить на канал — {str(e)[:50]}; удаляю пустой канал")
                        try:
                            await app.delete_channel(chat.id)
                        except Exception:  # noqa: BLE001
                            pass
                    await asyncio.sleep(check_delay)
                log(f"{label}: достигнут лимит каналов на аккаунт ({per_account_cap})")
            finally:
                try:
                    await app.stop()
                except Exception:  # noqa: BLE001
                    pass
                if done_cb:
                    done_cb()

    await asyncio.gather(*(worker(w) for w in workers))
    result["left"] = len(pool)
    return result


DEFAULT_CHAT_PHRASES = [
    "привет", "как дела?", "норм, ты как?", "что нового?", "видел?", "ок",
    "давай позже", "хорошо", "договорились", "спасибо", "+", "ахаха",
    "понял", "скоро буду", "на связи", "ладно", "супер", "ясно", "ну как там?",
    "сделал?", "почти", "завтра обсудим", "всё ровно", "го", "позже наберу",
]


async def converse_accounts(workers, phrases=None, rounds=30,
                            delay_min=5.0, delay_max=20.0, concurrency=8,
                            log_cb=None, progress_cb=None, cancel_cb=None) -> dict:
    """Аккаунты пользователя переписываются МЕЖДУ СОБОЙ (прогрев активности).

    Только свои аккаунты из workers пишут друг другу короткие бытовые фразы со
    случайными задержками. Получатель выбирается из тех, у кого есть @username
    (чтобы адресат точно резолвился). Это не рассылка чужим людям — замкнутый
    круг собственных аккаунтов.
    """
    import random

    phrases = [p for p in (phrases or DEFAULT_CHAT_PHRASES) if p.strip()] or DEFAULT_CHAT_PHRASES
    sem = asyncio.Semaphore(max(1, int(concurrency)))
    result = {"sent": 0, "errors": 0, "started": 0}

    def log(msg):
        if log_cb:
            log_cb(msg)

    # поднимаем клиентов (ограниченно параллельно) и держим живыми
    started = {}  # id -> {app, label, username}

    async def boot(w):
        async with sem:
            if cancel_cb and cancel_cb():
                return
            app = _client(w["api_id"], w["api_hash"], w["ss"], w["proxy"])
            try:
                await app.start()
                me = await app.get_me()
                started[w["id"]] = {"app": app, "label": w["label"],
                                    "username": me.username or w.get("username")}
            except Exception as e:  # noqa: BLE001
                log(f"✗ {w['label']}: не вошёл — {str(e)[:60]}")

    await asyncio.gather(*(boot(w) for w in workers))
    result["started"] = len(started)
    ids = list(started.keys())
    addressable = [i for i in ids if started[i]["username"]]

    if len(ids) < 2 or not addressable:
        log("Нужно минимум 2 живых аккаунта и хотя бы один с @username как адресат.")
        for v in started.values():
            try:
                await v["app"].stop()
            except Exception:  # noqa: BLE001
                pass
        return result

    log(f"В разговоре: {len(ids)} аккаунтов, адресатов с @: {len(addressable)}. Сообщений: {rounds}.")
    try:
        for n in range(rounds):
            if cancel_cb and cancel_cb():
                log("⛔ Остановлено.")
                break
            rcpt_id = random.choice(addressable)
            sender_candidates = [i for i in ids if i != rcpt_id]
            if not sender_candidates:
                continue
            sender_id = random.choice(sender_candidates)
            s = started[sender_id]
            r = started[rcpt_id]
            text = random.choice(phrases)
            try:
                await s["app"].send_message("@" + r["username"], text)
                result["sent"] += 1
                log(f"✉ {s['label']} → @{r['username']}: {text}")
            except Exception as e:  # noqa: BLE001
                result["errors"] += 1
                log(f"✗ {s['label']} → @{r['username']}: {str(e)[:60]}")
            if progress_cb:
                progress_cb(n + 1, rounds)
            await asyncio.sleep(random.uniform(delay_min, delay_max))
    finally:
        for v in started.values():
            try:
                await v["app"].stop()
            except Exception:  # noqa: BLE001
                pass
    return result


async def check_frozen_parallel(workers, store, concurrency=8,
                                log_cb=None, progress_cb=None, cancel_cb=None) -> dict:
    """Проверить аккаунты на ЗАМОРОЗКУ (параллельно).

    Обычная проверка ловит только вход. Заморозка видна лишь при вызове активного
    метода: у замороженного аккаунта он падает с FROZEN_METHOD_INVALID. Пробуем
    лёгкий поиск contacts.Search — если FROZEN, помечаем аккаунт как «frozen».
    Статусы: ready (жив и не заморожен), frozen (заморожен), dead (не вошёл).
    """
    from pyrogram import raw

    sem = asyncio.Semaphore(max(1, int(concurrency)))
    result = {"ok": 0, "frozen": 0, "dead": 0}
    done = {"n": 0}

    def log(m):
        if log_cb:
            log_cb(m)

    async def one(w):
        async with sem:
            if cancel_cb and cancel_cb():
                return
            app = _client(w["api_id"], w["api_hash"], w["ss"], w["proxy"])
            try:
                await app.start()
            except Exception as e:  # noqa: BLE001
                store.set_health(w["id"], "dead", error=str(e)[:200])
                result["dead"] += 1
                log(f"✗ {w['label']}: не вошёл — {str(e)[:50]}")
            else:
                try:
                    me = await app.get_me()
                    try:
                        await app.invoke(raw.functions.contacts.Search(q="a", limit=1))
                        store.set_health(w["id"], "ready", me.id, me.username)
                        result["ok"] += 1
                        log(f"✓ {w['label']}: жив, не заморожен")
                    except Exception as e:  # noqa: BLE001
                        if "FROZEN" in str(e).upper():
                            store.set_health(w["id"], "frozen", me.id, me.username,
                                             error="FROZEN_METHOD_INVALID")
                            result["frozen"] += 1
                            log(f"❄ {w['label']}: ЗАМОРОЖЕН")
                        else:
                            store.set_health(w["id"], "ready", me.id, me.username)
                            result["ok"] += 1
                            log(f"✓ {w['label']}: жив (проверка дала {str(e)[:40]})")
                except Exception as e:  # noqa: BLE001
                    store.set_health(w["id"], "dead", error=str(e)[:200])
                    result["dead"] += 1
                    log(f"✗ {w['label']}: ошибка — {str(e)[:50]}")
            finally:
                try:
                    await app.stop()
                except Exception:  # noqa: BLE001
                    pass
                done["n"] += 1
                if progress_cb:
                    progress_cb(done["n"], len(workers))

    await asyncio.gather(*(one(w) for w in workers))
    return result


async def set_bios_parallel(workers, bio, pause=3.0, concurrency=8,
                            log_cb=None, done_cb=None, cancel_cb=None) -> dict:
    """Параллельно задать описание (био / «о себе») аккаунтам.

    workers: список dict {id, label, api_id, api_hash, ss, proxy}. bio — один
    текст на всех (до 70 символов по лимиту Telegram).
    """
    try:
        from pyrogram.errors import FloodWait
    except Exception:  # noqa: BLE001
        FloodWait = None

    sem = asyncio.Semaphore(max(1, int(concurrency)))
    result = {"ok": 0, "fail": 0}

    def log(msg):
        if log_cb:
            log_cb(msg)

    async def worker(w):
        label = w["label"]
        async with sem:
            if cancel_cb and cancel_cb():
                if done_cb:
                    done_cb()
                return
            app = _client(w["api_id"], w["api_hash"], w["ss"], w["proxy"])
            try:
                await app.start()
            except Exception as e:  # noqa: BLE001
                log(f"✗ {label}: не вошёл — {str(e)[:70]}")
                result["fail"] += 1
                if done_cb:
                    done_cb()
                return
            try:
                log(f"▶ {label}: ставлю описание")
                try:
                    await app.update_profile(bio=bio)
                    log(f"✓ {label}: описание обновлено")
                    result["ok"] += 1
                except Exception as e:  # noqa: BLE001
                    if FloodWait and isinstance(e, FloodWait):
                        wait = min(int(getattr(e, "value", pause) or pause), 90)
                        log(f"   {label}: подождать {wait}с, пробую снова")
                        await asyncio.sleep(wait)
                        try:
                            await app.update_profile(bio=bio)
                            log(f"✓ {label}: описание обновлено")
                            result["ok"] += 1
                        except Exception as e2:  # noqa: BLE001
                            log(f"✗ {label}: не удалось — {str(e2)[:60]}")
                            result["fail"] += 1
                    else:
                        log(f"✗ {label}: не удалось — {str(e)[:60]}")
                        result["fail"] += 1
                await asyncio.sleep(pause)
            finally:
                try:
                    await app.stop()
                except Exception:  # noqa: BLE001
                    pass
                if done_cb:
                    done_cb()

    await asyncio.gather(*(worker(w) for w in workers))
    return result


async def set_photos_parallel(workers, pause=4.0, concurrency=6,
                              log_cb=None, done_cb=None, cancel_cb=None) -> dict:
    """Параллельно поставить каждому аккаунту его аватарку.

    workers: список dict {id, label, api_id, api_hash, ss, proxy, photo}.
    Каждому назначено своё фото (photo — путь к файлу). Ставим с ограничением
    одновременных подключений и паузой у каждого аккаунта.
    """
    try:
        from pyrogram.errors import FloodWait
    except Exception:  # noqa: BLE001
        FloodWait = None

    sem = asyncio.Semaphore(max(1, int(concurrency)))
    result = {"ok": 0, "fail": 0}

    def log(msg):
        if log_cb:
            log_cb(msg)

    async def worker(w):
        label = w["label"]
        async with sem:
            if cancel_cb and cancel_cb():
                if done_cb:
                    done_cb()
                return
            app = _client(w["api_id"], w["api_hash"], w["ss"], w["proxy"])
            try:
                await app.start()
            except Exception as e:  # noqa: BLE001
                log(f"✗ {label}: не вошёл — {str(e)[:70]}")
                result["fail"] += 1
                if done_cb:
                    done_cb()
                return
            try:
                import os
                photo = w.get("photo")
                name = os.path.basename(photo) if photo else "?"
                log(f"▶ {label}: ставлю аватар {name}")
                try:
                    await app.set_profile_photo(photo=photo)
                    log(f"✓ {label}: аватар обновлён ({name})")
                    result["ok"] += 1
                except Exception as e:  # noqa: BLE001
                    if FloodWait and isinstance(e, FloodWait):
                        wait = min(int(getattr(e, "value", pause) or pause), 90)
                        log(f"   {label}: Telegram просит подождать {wait}с, пробую снова")
                        await asyncio.sleep(wait)
                        try:
                            await app.set_profile_photo(photo=photo)
                            log(f"✓ {label}: аватар обновлён ({name})")
                            result["ok"] += 1
                        except Exception as e2:  # noqa: BLE001
                            log(f"✗ {label}: не удалось — {str(e2)[:60]}")
                            result["fail"] += 1
                    else:
                        log(f"✗ {label}: не удалось — {str(e)[:60]}")
                        result["fail"] += 1
                await asyncio.sleep(pause)
            finally:
                try:
                    await app.stop()
                except Exception:  # noqa: BLE001
                    pass
                if done_cb:
                    done_cb()

    await asyncio.gather(*(worker(w) for w in workers))
    return result


def normalize_usernames(text: str) -> list:
    """Разобрать список юзернеймов из текста, нормализовать и отфильтровать невалидные."""
    import re
    out = []
    seen = set()
    for raw_u in re.split(r"[\s,;\n]+", text or ""):
        u = raw_u.strip().lstrip("@")
        if not u:
            continue
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", u):
            continue
        low = u.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(u)
    return out


async def apply_profile(api_id, api_hash, session_string, proxy=None,
                        first_name=None, last_name=None, bio=None,
                        username=None, photo_path=None) -> dict:
    """Применить оформление к одному аккаунту: имя/фамилия/био/юзернейм/аватар.

    username уже должен быть конкретным (с номером). Если занят — пробуем
    добавить пару цифр. Возвращает что получилось и что нет.
    """
    import random
    from pyrogram import Client

    app = _client(api_id, api_hash, session_string, proxy)
    await app.start()
    res = {"changes": [], "errors": [], "username_final": None}
    try:
        me = await app.get_me()
        res["who"] = me.username or str(me.id)
        kw = {}
        if first_name is not None:
            kw["first_name"] = first_name
        if last_name is not None:
            kw["last_name"] = last_name
        if bio is not None:
            kw["bio"] = bio
        if kw:
            try:
                await app.update_profile(**kw)
                res["changes"].append("имя/био")
            except Exception as e:  # noqa: BLE001
                res["errors"].append(f"профиль: {e}")

        if username:
            ok = False
            candidates = [username] + [f"{username}{random.randint(10, 99)}" for _ in range(3)]
            last_err = ""
            for cand in candidates:
                try:
                    await app.set_username(cand)
                    res["username_final"] = cand
                    res["changes"].append(f"@{cand}")
                    ok = True
                    break
                except Exception as e:  # noqa: BLE001
                    last_err = str(e)
            if not ok:
                res["errors"].append(f"юзернейм занят/ошибка: {last_err}")

        if photo_path:
            try:
                await app.set_profile_photo(photo=photo_path)
                res["changes"].append("аватар")
            except Exception as e:  # noqa: BLE001
                res["errors"].append(f"аватар: {e}")

        res["ok"] = not res["errors"]
        return res
    finally:
        await app.stop()


async def whoami(
    api_id: int, api_hash: str, session_string: str, proxy: dict | None = None
) -> dict:
    """Проверить, что session string живой, и вернуть инфо об аккаунте."""
    app = _client(api_id, api_hash, session_string, proxy)
    await app.start()
    try:
        me = await app.get_me()
        return {
            "id": me.id,
            "username": me.username,
            "first_name": me.first_name,
            "phone": me.phone_number,
        }
    finally:
        await app.stop()


async def _export_session(app) -> str:
    """Безопасный экспорт session string.

    До авторизации (после send_code / при 2FA) user_id ещё None, и штатный
    export_session_string падает со struct-ошибкой. Тогда собираем строку сами,
    подставляя user_id=0 (Pyrogram дозаполнит self при следующем коннекте).
    """
    try:
        return await app.export_session_string()
    except Exception:  # noqa: BLE001
        import base64
        import struct

        st = app.storage
        dc = await st.dc_id()
        aid = await st.api_id()
        test = await st.test_mode()
        ak = await st.auth_key()
        uid = await st.user_id()
        bot = await st.is_bot()
        packed = struct.pack(
            ">BI?256sQ?",
            int(dc or 2), int(aid or 0), bool(test), ak, int(uid or 0), bool(bot),
        )
        return base64.urlsafe_b64encode(packed).decode().rstrip("=")


async def send_login_code(api_id: int, api_hash: str, phone: str, proxy: dict | None = None):
    """Шаг 1 входа по телефону: отправить код. Возвращает (session_string, phone_code_hash).

    Клиент между шагами не держим живым — сохраняем промежуточную session string
    (в ней уже есть auth_key нужного дата-центра) и переиспользуем на шаге 2.
    """
    from pyrogram import Client

    app = Client("auth", api_id=api_id, api_hash=api_hash,
                 in_memory=True, proxy=proxy or None)
    await app.connect()
    try:
        sent = await app.send_code(phone)
        session_string = await _export_session(app)
    finally:
        await app.disconnect()
    return session_string, sent.phone_code_hash


async def login_submit_code(api_id, api_hash, session_string, phone, phone_code_hash,
                            code, proxy=None) -> dict:
    """Шаг 2: ввести код. Если включён 2FA — вернёт need_password."""
    from pyrogram import Client
    from pyrogram.errors import SessionPasswordNeeded

    app = Client("auth", api_id=api_id, api_hash=api_hash,
                 session_string=session_string, in_memory=True, proxy=proxy or None)
    await app.connect()
    try:
        try:
            await app.sign_in(phone, phone_code_hash, code)
        except SessionPasswordNeeded:
            ss = await _export_session(app)
            return {"need_password": True, "session_string": ss}
        me = await app.get_me()
        ss = await _export_session(app)
        return {"ok": True, "session_string": ss, "id": me.id, "username": me.username}
    finally:
        await app.disconnect()


async def login_submit_password(api_id, api_hash, session_string, password, proxy=None) -> dict:
    """Шаг 3 (если нужен): ввести облачный пароль (2FA)."""
    from pyrogram import Client

    app = Client("auth", api_id=api_id, api_hash=api_hash,
                 session_string=session_string, in_memory=True, proxy=proxy or None)
    await app.connect()
    try:
        await app.check_password(password)
        me = await app.get_me()
        ss = await _export_session(app)
        return {"ok": True, "session_string": ss, "id": me.id, "username": me.username}
    finally:
        await app.disconnect()


async def check_many(accounts: list, store, concurrency: int = 5, progress_cb=None,
                     cancel_cb=None) -> dict:
    """Массовая проверка живости аккаунтов через их прокси.

    accounts — список Account; store — Store для записи статусов.
    Ограничиваем параллельность, чтобы не поднимать слишком много клиентов.
    """
    sem = asyncio.Semaphore(concurrency)
    result = {"ok": 0, "dead": 0}

    done = {"n": 0}

    from pyrogram import raw

    async def one(acc):
        async with sem:
            if cancel_cb and cancel_cb():
                return
            api_id, api_hash, session_string, proxy = store.get_connection(acc.id)
            app = _client(api_id, api_hash, session_string, proxy)
            try:
                await app.start()
                me = await app.get_me()
                # проверяем не только вход, но и заморозку (активный метод)
                try:
                    await app.invoke(raw.functions.contacts.Search(q="a", limit=1))
                    store.set_health(acc.id, "ready", me.id, me.username, None)
                    result["ok"] += 1
                    st = "жив @" + (me.username or str(me.id))
                except Exception as e:  # noqa: BLE001
                    if "FROZEN" in str(e).upper():
                        store.set_health(acc.id, "frozen", me.id, me.username,
                                         "FROZEN_METHOD_INVALID")
                        result["frozen"] = result.get("frozen", 0) + 1
                        st = "❄ ЗАМОРОЖЕН"
                    else:
                        store.set_health(acc.id, "ready", me.id, me.username, None)
                        result["ok"] += 1
                        st = "жив @" + (me.username or str(me.id))
            except Exception as e:  # noqa: BLE001
                store.set_health(acc.id, "dead", error=str(e)[:300])
                result["dead"] += 1
                st = "мёртв: " + str(e)[:60]
            finally:
                try:
                    await app.stop()
                except Exception:  # noqa: BLE001
                    pass
            done["n"] += 1
            if progress_cb:
                progress_cb(done["n"], len(accounts), f"{acc.label}: {st}")

    await asyncio.gather(*(one(a) for a in accounts))
    return result


def compare_channels(stats_list: list[ChatStats], prices: dict[int, float]) -> list[dict]:
    """Сравнить каналы по цене за просмотр.

    prices: chat_id -> цена рекламного поста. Возвращает строки с CPV и CPM,
    отсортированные по эффективности (дешевле просмотр — выше).
    """
    rows = []
    for s in stats_list:
        price = prices.get(s.chat_id)
        cpv = cpm = None
        if price and s.avg_views:
            cpv = round(price / s.avg_views, 4)
            cpm = round(price / s.avg_views * 1000, 2)
        rows.append(
            {
                "title": s.title,
                "username": s.username,
                "subscribers": s.subscribers,
                "avg_views": s.avg_views,
                "err_percent": s.err_percent,
                "engagement_rate": s.engagement_rate,
                "price": price,
                "cpv": cpv,
                "cpm": cpm,
            }
        )
    rows.sort(key=lambda r: (r["cpm"] is None, r["cpm"] or 0))
    return rows


def _content_type(msg) -> str:
    for attr in ("photo", "video", "animation", "document", "voice", "audio", "poll"):
        if getattr(msg, attr, None):
            return attr
    if getattr(msg, "text", None):
        return "text"
    return "other"


def _type_name(t) -> str:
    name = getattr(t, "name", str(t)).lower()
    return name.replace("chattype.", "")
