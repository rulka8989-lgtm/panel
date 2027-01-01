"""
Умный режим агента через Claude API (ключ пользователя).

Две задачи:
  expand_keywords(brief) — из свободного ТЗ сделать хорошие поисковые запросы;
  score_channels(brief, channels) — оценить найденные каналы (0–100 + заметка).

Ключ и модель берутся из настроек панели. Если ключа нет — функции кидают
AIUnavailable, и агент работает в обычном (не-ИИ) режиме.
"""

from __future__ import annotations

import json
import re

import requests

API_URL = "https://api.anthropic.com/v1/messages"
DEFAULT_MODEL = "claude-haiku-5-5"


class AIUnavailable(Exception):
    pass


def available(store) -> bool:
    return bool((store.get_setting("claude_api_key") or "").strip())


def _model(store) -> str:
    return (store.get_setting("claude_model") or "").strip() or DEFAULT_MODEL


def _call(store, prompt: str, max_tokens: int = 1024) -> str:
    key = (store.get_setting("claude_api_key") or "").strip()
    if not key:
        raise AIUnavailable("Не задан ключ Claude API")
    headers = {
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    body = {
        "model": _model(store),
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    r = requests.post(API_URL, headers=headers, json=body, timeout=60)
    if r.status_code != 200:
        # пробрасываем понятный текст ошибки (неверный ключ/модель и т.п.)
        detail = ""
        try:
            detail = r.json().get("error", {}).get("message", "")
        except Exception:  # noqa: BLE001
            detail = r.text[:200]
        raise AIUnavailable(f"Claude API {r.status_code}: {detail[:200]}")
    data = r.json()
    parts = data.get("content", [])
    return "".join(p.get("text", "") for p in parts if p.get("type") == "text").strip()


def _extract_json(text: str):
    """Достать JSON из ответа модели (даже если обёрнут в ```json ... ```)."""
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    raw = m.group(1) if m else text
    m2 = re.search(r"(\[.*\]|\{.*\})", raw, re.S)
    raw = m2.group(1) if m2 else raw
    return json.loads(raw)


def expand_keywords(store, brief: str, n: int = 12) -> list:
    """Из свободного ТЗ — список коротких поисковых запросов для Telegram."""
    prompt = (
        "Ты помогаешь искать Telegram-каналы под задачу рекламы. "
        f"Задача пользователя:\n«{brief}»\n\n"
        f"Дай до {n} КОРОТКИХ поисковых запросов (1–3 слова каждый) на русском, "
        "по которым в поиске Telegram находятся подходящие каналы/группы. "
        "Только сами запросы, без пояснений. Ответь строго JSON-массивом строк, "
        'например: ["vpn","обход блокировок","прокси"]'
    )
    text = _call(store, prompt, max_tokens=500)
    data = _extract_json(text)
    out = []
    for x in data:
        s = str(x).strip()
        if s and len(s) <= 40:
            out.append(s)
    return out[:n]


def draft_outreach(store, channel: dict, about: str = "") -> str:
    """Черновик сообщения админу канала по рекламе (персональный, вежливый)."""
    name = channel.get("username") or channel.get("title") or "канал"
    subs = channel.get("subscribers")
    topic = about or "VPN-сервис (быстрый доступ без ограничений)"
    prompt = (
        "Напиши короткое вежливое сообщение админу Telegram-канала с запросом о "
        "покупке рекламы. От лица рекламодателя, который продвигает: " + topic + ". "
        f"Канал: @{str(name).lstrip('@')}"
        + (f", ~{subs} подписчиков" if subs else "") + ". "
        "Спроси стоимость рекламного поста, форматы и свободные даты. 2–4 предложения, "
        "по-русски, без воды и без смайлов-переспама. Верни только текст сообщения."
    )
    return _call(store, prompt, max_tokens=400).strip()


def draft_ad(store, audience: str, bot_username: str = "prowg_bot", n: int = 3) -> list:
    """Сгенерировать рекламные креативы под аудиторию. Возвращает список текстов."""
    prompt = (
        f"Напиши {n} коротких рекламных поста для Telegram, продвигающих VPN-сервис. "
        f"Аудитория/боль: {audience}. "
        f"Призыв к действию — перейти в бота @{bot_username.lstrip('@')}. "
        "Каждый пост: 2–4 строки, живой цепляющий текст, 1–2 эмодзи, без спама капсом. "
        "Верни строго JSON-массив строк (каждая строка — отдельный пост)."
    )
    text = _call(store, prompt, max_tokens=900)
    data = _extract_json(text)
    return [str(x).strip() for x in data if str(x).strip()][:n]


def score_channels(store, brief: str, channels: list) -> dict:
    """Оценить каналы под задачу. channels: [{username,title,subscribers,description}].

    Возвращает {username: {"score": int, "note": str, "relevant": bool}}.
    """
    if not channels:
        return {}
    compact = [{
        "username": c.get("username"),
        "title": (c.get("title") or "")[:80],
        "subscribers": c.get("subscribers"),
        "desc": (c.get("description") or c.get("ad_contact") or "")[:160],
    } for c in channels[:60]]
    prompt = (
        "Оцени Telegram-каналы как площадки под эту рекламную задачу:\n"
        f"«{brief}»\n\n"
        "Каналы (JSON):\n" + json.dumps(compact, ensure_ascii=False) + "\n\n"
        "Для каждого канала верни оценку пригодности 0–100 (выше = лучше подходит "
        "по теме и аудитории) и короткую заметку (до 12 слов, по-русски). "
        "Ответь строго JSON-массивом объектов вида "
        '[{"username":"...","score":0,"note":"..."}] без лишнего текста.'
    )
    text = _call(store, prompt, max_tokens=2000)
    data = _extract_json(text)
    out = {}
    for item in data:
        u = str(item.get("username", "")).lstrip("@")
        if not u:
            continue
        try:
            score = int(item.get("score"))
        except (TypeError, ValueError):
            score = None
        out[u] = {"score": score, "note": str(item.get("note", ""))[:200],
                  "relevant": (score or 0) >= 50}
    return out
