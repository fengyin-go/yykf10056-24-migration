"""切换期领域仓库：车次秤单、核对联、迁移批次与审计留痕。

与 :mod:`app.store` 共用同一个 SQLite 文件，但切换域使用自己的表，
并可在同一个 ``BEGIN IMMEDIATE`` 事务里改写 ``modules`` 表中的
storage / harvest / cropyield / weighing JSON，保证「对账 → 台账 → 回写」
原子提交。
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import sqlite3
from typing import Any, Iterator

from app.store import store


def now_iso() -> str:
    from datetime import datetime, timezone, timedelta

    tz = timezone(timedelta(hours=8))
    return datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S%z")


class CutoverRepository:
    def __init__(self, path: str | None = None):
        self.path = path or str(store.path)
        self._init_tables()

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=15000")
        return db

    def _init_tables(self) -> None:
        with closing(self.connect()) as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS co_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS co_tickets (
                    ticket_no TEXT PRIMARY KEY,
                    trip_key TEXT UNIQUE,
                    vehicle TEXT NOT NULL,
                    plot_id TEXT,
                    status TEXT NOT NULL,
                    unit_state TEXT NOT NULL,
                    net_kg REAL,
                    payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS co_sheets (
                    sheet_no TEXT PRIMARY KEY,
                    run_id TEXT,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS co_runs (
                    run_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS co_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    at TEXT NOT NULL,
                    actor TEXT,
                    action TEXT NOT NULL,
                    ticket_no TEXT,
                    sheet_no TEXT,
                    detail TEXT
                );
                CREATE TABLE IF NOT EXISTS co_backups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    module TEXT NOT NULL,
                    snapshot TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            db.commit()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """写事务：立即拿写锁，提交或回滚。"""
        db = self.connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    # ---------- meta ----------
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with closing(self.connect()) as db:
            row = db.execute("SELECT value FROM co_meta WHERE key=?", (key,)).fetchone()
            return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self.tx() as db:
            db.execute(
                "INSERT INTO co_meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    # ---------- audit ----------
    def audit(
        self,
        db: sqlite3.Connection | None = None,
        *,
        action: str,
        actor: str = "system",
        ticket_no: str | None = None,
        sheet_no: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        sql = (
            "INSERT INTO co_audit(at,actor,action,ticket_no,sheet_no,detail) "
            "VALUES(?,?,?,?,?,?)"
        )
        params = (now_iso(), actor, action, ticket_no, sheet_no,
                  json.dumps(detail or {}, ensure_ascii=False))
        if db is not None:
            db.execute(sql, params)
        else:
            with self.tx() as conn:
                conn.execute(sql, params)

    def list_audit(self, ticket_no: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            if ticket_no:
                rows = db.execute(
                    "SELECT * FROM co_audit WHERE ticket_no=? ORDER BY id DESC LIMIT ?",
                    (ticket_no, limit),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM co_audit ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        return [dict(r, detail=json.loads(r["detail"] or "{}")) for r in rows]

    # ---------- tickets ----------
    @staticmethod
    def _ticket_columns(t: dict[str, Any]) -> tuple[Any, ...]:
        conv = t.get("conversion") or {}
        net = conv.get("net_kg")
        return (
            t["ticket_no"],
            t.get("trip_key") or f'{t.get("plot_id","")}|{t.get("vehicle","")}|{t["ticket_no"]}',
            t.get("vehicle", ""),
            t.get("plot_id", ""),
            t.get("status", ""),
            t.get("unit_state", "missing"),
            net,
            json.dumps(t, ensure_ascii=False),
            t.get("updated_at") or now_iso(),
        )

    def upsert_ticket(self, db: sqlite3.Connection, ticket: dict[str, Any]) -> None:
        ticket["updated_at"] = now_iso()
        db.execute(
            "INSERT INTO co_tickets(ticket_no,trip_key,vehicle,plot_id,status,unit_state,"
            "net_kg,payload,updated_at) VALUES(?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(ticket_no) DO UPDATE SET trip_key=excluded.trip_key,"
            "vehicle=excluded.vehicle, plot_id=excluded.plot_id, status=excluded.status,"
            "unit_state=excluded.unit_state, net_kg=excluded.net_kg, payload=excluded.payload,"
            "updated_at=excluded.updated_at",
            self._ticket_columns(ticket),
        )

    def insert_ticket_if_absent(self, db: sqlite3.Connection, ticket: dict[str, Any]) -> bool:
        """仅当原编号不存在时插入；返回是否新插入（保护历史原值不被重提覆盖）。"""
        exists = db.execute(
            "SELECT 1 FROM co_tickets WHERE ticket_no=?", (ticket["ticket_no"],)
        ).fetchone()
        if exists:
            return False
        ticket.setdefault("created_at", now_iso())
        ticket["updated_at"] = now_iso()
        db.execute(
            "INSERT INTO co_tickets(ticket_no,trip_key,vehicle,plot_id,status,unit_state,"
            "net_kg,payload,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            self._ticket_columns(ticket),
        )
        return True

    def get_ticket(self, ticket_no: str) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT payload FROM co_tickets WHERE ticket_no=?", (ticket_no,)
            ).fetchone()
        return json.loads(row["payload"]) if row else None

    def list_tickets(
        self,
        *,
        vehicle: str | None = None,
        plot_id: str | None = None,
        status: str | None = None,
        unit_state: str | None = None,
        keyword: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT payload FROM co_tickets WHERE 1=1"
        params: list[Any] = []
        for col, val in [
            ("vehicle", vehicle), ("plot_id", plot_id),
            ("status", status), ("unit_state", unit_state),
        ]:
            if val:
                sql += f" AND {col}=?"
                params.append(val)
        if keyword:
            sql += " AND (ticket_no LIKE ? OR vehicle LIKE ? OR payload LIKE ?)"
            like = f"%{keyword}%"
            params.extend([like, like, like])
        sql += " ORDER BY rowid"
        with closing(self.connect()) as db:
            rows = db.execute(sql, params).fetchall()
        return [json.loads(r["payload"]) for r in rows]

    def all_tickets_snapshot(self, db: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = db.execute("SELECT payload FROM co_tickets ORDER BY rowid").fetchall()
        return [json.loads(r["payload"]) for r in rows]

    def restore_tickets(self, db: sqlite3.Connection, tickets: list[dict[str, Any]]) -> None:
        db.execute("DELETE FROM co_tickets")
        for ticket in tickets:
            self.upsert_ticket(db, ticket)

    # ---------- sheets ----------
    def save_sheet(self, db: sqlite3.Connection, sheet: dict[str, Any]) -> None:
        sheet["updated_at"] = now_iso()
        db.execute(
            "INSERT INTO co_sheets(sheet_no,run_id,status,created_at,payload) VALUES(?,?,?,?,?) "
            "ON CONFLICT(sheet_no) DO UPDATE SET run_id=excluded.run_id,"
            "status=excluded.status,payload=excluded.payload",
            (
                sheet["sheet_no"], sheet.get("run_id"), sheet.get("status", "已出具"),
                sheet.get("created_at") or now_iso(),
                json.dumps(sheet, ensure_ascii=False),
            ),
        )

    def get_sheet(self, sheet_no: str) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT payload FROM co_sheets WHERE sheet_no=?", (sheet_no,)
            ).fetchone()
        return json.loads(row["payload"]) if row else None

    def latest_sheet(self) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT payload FROM co_sheets ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        return json.loads(row["payload"]) if row else None

    def list_sheets(self) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            rows = db.execute("SELECT payload FROM co_sheets ORDER BY rowid DESC").fetchall()
        return [json.loads(r["payload"]) for r in rows]

    # ---------- runs ----------
    def save_run(self, db: sqlite3.Connection, run: dict[str, Any]) -> None:
        run["updated_at"] = now_iso()
        db.execute(
            "INSERT INTO co_runs(run_id,status,created_at,updated_at,payload) VALUES(?,?,?,?,?) "
            "ON CONFLICT(run_id) DO UPDATE SET status=excluded.status,"
            "updated_at=excluded.updated_at,payload=excluded.payload",
            (run["run_id"], run["status"], run.get("created_at") or now_iso(),
             run["updated_at"], json.dumps(run, ensure_ascii=False)),
        )

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT payload FROM co_runs WHERE run_id=?", (run_id,)
            ).fetchone()
        return json.loads(row["payload"]) if row else None

    def list_runs(self) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            rows = db.execute("SELECT payload FROM co_runs ORDER BY rowid DESC").fetchall()
        return [json.loads(r["payload"]) for r in rows]

    def add_backup(
        self, db: sqlite3.Connection, run_id: str, module: str, rows: list[dict[str, Any]]
    ) -> None:
        db.execute(
            "INSERT INTO co_backups(run_id,module,snapshot,created_at) VALUES(?,?,?,?)",
            (run_id, module, json.dumps(rows, ensure_ascii=False), now_iso()),
        )

    def backup_module(self, run_id: str, module: str) -> list[dict[str, Any]] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT snapshot FROM co_backups WHERE run_id=? AND module=? "
                "ORDER BY id DESC LIMIT 1",
                (run_id, module),
            ).fetchone()
        return json.loads(row["snapshot"]) if row else None

    def backup_tickets(self, run_id: str, tickets: list[dict[str, Any]]) -> None:
        with self.tx() as db:
            self.add_backup(db, run_id, "__co_tickets__", tickets)

    def restore_backup_modules(self, db: sqlite3.Connection, run_id: str) -> list[str]:
        """把某批次备份过的 modules JSON 全部还原，返回还原的模块名。"""
        rows = db.execute(
            "SELECT module, snapshot FROM co_backups WHERE run_id=? AND module != '__co_tickets__'",
            (run_id,),
        ).fetchall()
        restored = []
        for row in rows:
            module = row["module"]
            records = json.loads(row["snapshot"])
            db.execute(
                "UPDATE modules SET records=? WHERE name=?",
                (json.dumps(records, ensure_ascii=False), module),
            )
            restored.append(module)
        return restored

    # ---------- modules JSON（与 app.store 同表） ----------
    @staticmethod
    def read_module(db: sqlite3.Connection, module: str) -> list[dict[str, Any]]:
        row = db.execute("SELECT records FROM modules WHERE name=?", (module,)).fetchone()
        return json.loads(row["records"]) if row else []

    @staticmethod
    def write_module(db: sqlite3.Connection, module: str, rows: list[dict[str, Any]]) -> None:
        db.execute(
            "INSERT INTO modules(name,records) VALUES(?,?) "
            "ON CONFLICT(name) DO UPDATE SET records=excluded.records",
            (module, json.dumps(rows, ensure_ascii=False)),
        )


@contextmanager
def closing(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    try:
        yield conn
    finally:
        conn.close()


repo = CutoverRepository()
