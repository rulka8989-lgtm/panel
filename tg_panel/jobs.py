"""
Простая система фоновых задач с живым прогрессом.

Долгие операции (проверка аккаунтов, занятие юзернеймов, оформление)
запускаются в отдельном потоке и обновляют статус, который интерфейс
опрашивает (polling) и показывает в реальном времени.
"""

from __future__ import annotations

import threading
import time
import uuid

_jobs: dict = {}
_lock = threading.Lock()
_MAX_LOG = 400


def new_job(title: str, total: int = 0) -> str:
    jid = uuid.uuid4().hex
    with _lock:
        _jobs[jid] = {
            "id": jid, "title": title, "status": "running",
            "progress": 0, "total": total, "log": [],
            "result": None, "error": None, "done": False,
            "cancelled": False,
            "started": time.time(), "updated": time.time(),
        }
    # лёгкая чистка старых задач
    _gc()
    return jid


def _gc():
    now = time.time()
    old = [k for k, v in _jobs.items() if v["done"] and now - v["updated"] > 3600]
    for k in old:
        _jobs.pop(k, None)


def log(jid: str, msg: str):
    with _lock:
        j = _jobs.get(jid)
        if j:
            j["log"].append(time.strftime("%H:%M:%S") + "  " + str(msg))
            if len(j["log"]) > _MAX_LOG:
                j["log"] = j["log"][-_MAX_LOG:]
            j["updated"] = time.time()


def set_progress(jid: str, progress: int = None, total: int = None):
    with _lock:
        j = _jobs.get(jid)
        if j:
            if progress is not None:
                j["progress"] = progress
            if total is not None:
                j["total"] = total
            j["updated"] = time.time()


def finish(jid: str, result=None, error: str = None):
    with _lock:
        j = _jobs.get(jid)
        if j:
            j["done"] = True
            j["status"] = "error" if error else "done"
            j["result"] = result
            j["error"] = error
            j["updated"] = time.time()


def cancel(jid: str):
    with _lock:
        j = _jobs.get(jid)
        if j and not j["done"]:
            j["cancelled"] = True
            j["log"].append(time.strftime("%H:%M:%S") +
                            "  ⛔ запрос на остановку — завершаю после текущего аккаунта…")
            j["updated"] = time.time()


def is_cancelled(jid: str) -> bool:
    with _lock:
        j = _jobs.get(jid)
        return bool(j and j.get("cancelled"))


def get(jid: str):
    with _lock:
        j = _jobs.get(jid)
        return dict(j) if j else None


def list_active() -> list:
    """Задачи, которые сейчас идут (не завершены) — для сквозного индикатора."""
    with _lock:
        out = []
        for j in _jobs.values():
            if not j["done"]:
                out.append({
                    "id": j["id"], "title": j["title"],
                    "progress": j["progress"], "total": j["total"],
                    "cancelled": j.get("cancelled", False),
                })
        return out


def list_recent_done(limit: int = 5) -> list:
    """Недавно завершённые задачи (для короткого уведомления после возврата)."""
    with _lock:
        done = [j for j in _jobs.values() if j["done"]]
    done.sort(key=lambda x: x["updated"], reverse=True)
    return [{"id": j["id"], "title": j["title"], "status": j["status"],
             "result": j["result"]} for j in done[:limit]]


def run_bg(title: str, target, total: int = 0) -> str:
    """Запустить target(jid) в фоне. target сам пишет прогресс через log/set_progress/finish."""
    jid = new_job(title, total)

    def wrap():
        try:
            target(jid)
            jcur = get(jid)
            if jcur and not jcur["done"]:
                finish(jid)
        except Exception as e:  # noqa: BLE001
            log(jid, "ОШИБКА: " + str(e))
            finish(jid, error=str(e))

    threading.Thread(target=wrap, daemon=True).start()
    return jid
