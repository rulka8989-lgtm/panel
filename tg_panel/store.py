"""
Хранилище аккаунтов и трекер закупки рекламы (SQLite).

Панель рассчитана на МНОГО своих аккаунтов: у каждого свой прокси/VPN-выход,
метка, группа и статус живости. Session string'и и прокси — чувствительные
данные, держи файл БД в безопасном месте и не коммить его.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "panel.db"


@dataclass
class Account:
    id: int
    label: str
    group_label: str
    api_id: int
    session_string: str
    tg_user_id: int | None
    username: str | None
    status: str          # new / ready / dead
    proxy: dict | None
    last_checked: float | None
    last_error: str | None
    last_used: float | None
    added_at: float


@dataclass
class AdDeal:
    id: int
    channel: str
    subscribers: int | None
    avg_views: int | None
    price: float | None
    currency: str
    status: str
    note: str
    created_at: float
    ref_code: str | None = None
    signups: int = 0
    revenue: float = 0.0
    placed_at: float | None = None


# Колонки, которые могли появиться позже — для мягкой миграции старой БД.
_MIGRATIONS = {
    "accounts": {
        "group_label": "TEXT NOT NULL DEFAULT ''",
        "proxy": "TEXT",
        "last_checked": "REAL",
        "last_error": "TEXT",
        "last_used": "REAL",
    },
    "ad_deals": {
        "ref_code": "TEXT",
        "signups": "INTEGER NOT NULL DEFAULT 0",
        "revenue": "REAL NOT NULL DEFAULT 0",
        "placed_at": "REAL",
    },
}


class Store:
    def __init__(self, db_path: str | Path = DEFAULT_DB):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init(self) -> None:
        with self._conn() as c:
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    label TEXT NOT NULL,
                    group_label TEXT NOT NULL DEFAULT '',
                    api_id INTEGER NOT NULL,
                    api_hash TEXT NOT NULL,
                    session_string TEXT NOT NULL,
                    tg_user_id INTEGER,
                    username TEXT,
                    status TEXT NOT NULL DEFAULT 'new',
                    proxy TEXT,
                    last_checked REAL,
                    last_error TEXT,
                    last_used REAL,
                    added_at REAL NOT NULL
                )
                """
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
                """
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS ad_deals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel TEXT NOT NULL,
                    subscribers INTEGER,
                    avg_views INTEGER,
                    price REAL,
                    currency TEXT NOT NULL DEFAULT 'RUB',
                    status TEXT NOT NULL DEFAULT 'idea',
                    note TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                )
                """
            )
            self._migrate(c)

    def _migrate(self, c: sqlite3.Connection) -> None:
        for table, cols in _MIGRATIONS.items():
            existing = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            for name, decl in cols.items():
                if name not in existing:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")

    # ---- accounts ----
    def add_account(
        self,
        label: str,
        api_id: int,
        api_hash: str,
        session_string: str,
        tg_user_id: int | None = None,
        username: str | None = None,
        proxy: dict | None = None,
        group_label: str = "",
    ) -> int:
        with self._conn() as c:
            cur = c.execute(
                """
                INSERT INTO accounts
                    (label, group_label, api_id, api_hash, session_string,
                     tg_user_id, username, status, proxy, added_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'ready', ?, ?)
                """,
                (
                    label,
                    group_label,
                    api_id,
                    api_hash,
                    session_string,
                    tg_user_id,
                    username,
                    json.dumps(proxy) if proxy else None,
                    time.time(),
                ),
            )
            return int(cur.lastrowid)

    def list_accounts(self, group: str | None = None) -> list[Account]:
        q = "SELECT * FROM accounts"
        args: tuple = ()
        if group:
            q += " WHERE group_label = ?"
            args = (group,)
        q += " ORDER BY group_label, added_at DESC"
        with self._conn() as c:
            rows = c.execute(q, args).fetchall()
        return [self._row_to_account(r) for r in rows]

    def groups(self) -> list[str]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT DISTINCT group_label FROM accounts WHERE group_label<>'' ORDER BY 1"
            ).fetchall()
        return [r["group_label"] for r in rows]

    def get_account(self, account_id: int) -> Account | None:
        with self._conn() as c:
            r = c.execute(
                "SELECT * FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
        return self._row_to_account(r) if r else None

    def get_connection(self, account_id: int):
        """(api_id, api_hash, session_string, proxy_dict|None) для коннекта.

        Если у аккаунта нет своего прокси — подставляем общий (shared_proxy),
        удобно для ротационного прокси: один адрес на все аккаунты.
        """
        with self._conn() as c:
            r = c.execute(
                "SELECT api_id, api_hash, session_string, proxy FROM accounts WHERE id = ?",
                (account_id,),
            ).fetchone()
        if not r:
            return None
        proxy = json.loads(r["proxy"]) if r["proxy"] else None
        if proxy is None:
            sp = self.get_setting("shared_proxy")
            if sp:
                try:
                    proxy = json.loads(sp)
                except Exception:  # noqa: BLE001
                    proxy = None
        return (r["api_id"], r["api_hash"], r["session_string"], proxy)

    def set_health(
        self,
        account_id: int,
        status: str,
        tg_user_id: int | None = None,
        username: str | None = None,
        error: str | None = None,
    ) -> None:
        with self._conn() as c:
            if tg_user_id is not None or username is not None:
                c.execute(
                    """UPDATE accounts
                       SET status=?, tg_user_id=?, username=?,
                           last_checked=?, last_error=? WHERE id=?""",
                    (status, tg_user_id, username, time.time(), error, account_id),
                )
            else:
                c.execute(
                    "UPDATE accounts SET status=?, last_checked=?, last_error=? WHERE id=?",
                    (status, time.time(), error, account_id),
                )

    def mark_used(self, account_id: int) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE accounts SET last_used=? WHERE id=?",
                (time.time(), account_id),
            )

    def set_proxy(self, account_id: int, proxy: dict | None) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE accounts SET proxy=? WHERE id=?",
                (json.dumps(proxy) if proxy else None, account_id),
            )

    def set_group(self, account_id: int, group_label: str) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE accounts SET group_label=? WHERE id=?",
                (group_label, account_id),
            )

    def pick_account(self, group: str | None = None) -> Account | None:
        """Выбрать живой наименее недавно использованный аккаунт.

        Нужен для распределения нагрузки, чтобы не долбить Telegram одним
        аккаунтом (меньше флуд-ограничений и банов).
        """
        candidates = [
            a for a in self.list_accounts(group) if a.status == "ready"
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda a: (a.last_used or 0))
        return candidates[0]

    def delete_account(self, account_id: int) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM accounts WHERE id = ?", (account_id,))

    @staticmethod
    def _row_to_account(r: sqlite3.Row) -> Account:
        return Account(
            id=r["id"],
            label=r["label"],
            group_label=r["group_label"] or "",
            api_id=r["api_id"],
            session_string=r["session_string"],
            tg_user_id=r["tg_user_id"],
            username=r["username"],
            status=r["status"],
            proxy=json.loads(r["proxy"]) if r["proxy"] else None,
            last_checked=r["last_checked"],
            last_error=r["last_error"],
            last_used=r["last_used"],
            added_at=r["added_at"],
        )

    # ---- settings (общие api_id/api_hash и прочее) ----
    def get_setting(self, key: str, default=None):
        with self._conn() as c:
            r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default

    def set_setting(self, key: str, value: str) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    # ---- ad deals ----
    def add_deal(
        self,
        channel: str,
        subscribers: int | None = None,
        avg_views: int | None = None,
        price: float | None = None,
        currency: str = "RUB",
        status: str = "idea",
        note: str = "",
        ref_code: str | None = None,
    ) -> int:
        with self._conn() as c:
            cur = c.execute(
                """
                INSERT INTO ad_deals
                    (channel, subscribers, avg_views, price, currency,
                     status, note, created_at, ref_code, signups, revenue)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0)
                """,
                (channel, subscribers, avg_views, price, currency,
                 status, note, time.time(), ref_code),
            )
            return int(cur.lastrowid)

    def _row_to_deal(self, r) -> AdDeal:
        keys = r.keys()
        return AdDeal(
            id=r["id"], channel=r["channel"], subscribers=r["subscribers"],
            avg_views=r["avg_views"], price=r["price"], currency=r["currency"],
            status=r["status"], note=r["note"], created_at=r["created_at"],
            ref_code=(r["ref_code"] if "ref_code" in keys else None),
            signups=(r["signups"] if "signups" in keys and r["signups"] is not None else 0),
            revenue=(r["revenue"] if "revenue" in keys and r["revenue"] is not None else 0.0),
            placed_at=(r["placed_at"] if "placed_at" in keys else None),
        )

    def list_deals(self) -> list[AdDeal]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM ad_deals ORDER BY created_at DESC"
            ).fetchall()
        return [self._row_to_deal(r) for r in rows]

    def get_deal(self, deal_id: int) -> AdDeal | None:
        with self._conn() as c:
            r = c.execute("SELECT * FROM ad_deals WHERE id=?", (deal_id,)).fetchone()
        return self._row_to_deal(r) if r else None

    def deal_by_ref(self, ref_code: str) -> AdDeal | None:
        with self._conn() as c:
            r = c.execute("SELECT * FROM ad_deals WHERE ref_code=?", (ref_code,)).fetchone()
        return self._row_to_deal(r) if r else None

    def update_deal_status(self, deal_id: int, status: str) -> None:
        with self._conn() as c:
            if status in ("оплачено", "вышло"):
                c.execute(
                    "UPDATE ad_deals SET status=?, placed_at=COALESCE(placed_at,?) WHERE id=?",
                    (status, time.time(), deal_id))
            else:
                c.execute("UPDATE ad_deals SET status=? WHERE id=?", (status, deal_id))

    _DEAL_FIELDS = {"channel", "subscribers", "avg_views", "price", "currency",
                    "status", "note", "ref_code", "signups", "revenue"}

    def update_deal(self, deal_id: int, **fields) -> None:
        fields = {k: v for k, v in fields.items() if k in self._DEAL_FIELDS}
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        with self._conn() as c:
            c.execute(f"UPDATE ad_deals SET {cols} WHERE id=?",
                      (*fields.values(), deal_id))

    def inc_signup(self, ref_code: str, n: int = 1) -> bool:
        with self._conn() as c:
            cur = c.execute(
                "UPDATE ad_deals SET signups = COALESCE(signups,0)+? WHERE ref_code=?",
                (n, ref_code))
            return cur.rowcount > 0

    def delete_deal(self, deal_id: int) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM ad_deals WHERE id = ?", (deal_id,))
