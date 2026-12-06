"""Durable module records; a write transaction holds its snapshot through validation."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3

from app.seed import SEED_ROWS


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS ledger ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "kind TEXT NOT NULL,"
                "key TEXT,"
                "record TEXT NOT NULL,"
                "created_at TEXT NOT NULL,"
                "UNIQUE(kind, key))"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def reset(self):
        """清空全部模块记录与事务核对记录，并重新写入示例数据（主要供测试使用）。"""
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM modules")
            db.execute("DELETE FROM ledger")
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, module):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = self.read(db, module)
            # 只有主模块与显式登记的联动模块会在提交时持久化，
            # 普通跨模块只读访问沿用旧口径、不会被意外写回。
            touched: dict[str, list] = {module: records}
            token = self.active.set((db, module, records, touched))
            try:
                yield
                for name, rows in touched.items():
                    db.execute(
                        "UPDATE modules SET records=? WHERE name=?",
                        (json.dumps(rows, ensure_ascii=False), name),
                    )
            finally:
                self.active.reset(token)

    def persist_with(self, module, rows):
        """登记一个联动模块，使它随当前事务一并提交（签名登记的额度扣减使用）。"""
        active = self.active.get()
        if active:
            active[3][module] = rows

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        active = self.active.get()
        if active:
            db, current, records, touched = active
            if module == current:
                return records
            if module in touched:
                return touched[module]
            # 普通跨模块读取沿用旧口径：只读、不随事务写回。
            return self.read(db, module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}

    def append_ledger(self, kind, key, record):
        """追加一条事务核对记录；同一 (kind, key) 重复追加返回既有记录，保证重放幂等。"""
        encoded = json.dumps(record, ensure_ascii=False)
        active = self.active.get()
        if active:
            db = active[0]
            try:
                db.execute(
                    "INSERT INTO ledger (kind, key, record, created_at) VALUES (?,?,?,?)",
                    (kind, key, encoded, _now_text()),
                )
            except sqlite3.IntegrityError:
                row = db.execute(
                    "SELECT record FROM ledger WHERE kind=? AND key=?", (kind, key)
                ).fetchone()
                return json.loads(row[0])
            return record
        with closing(self.connect()) as db, db:
            try:
                db.execute(
                    "INSERT INTO ledger (kind, key, record, created_at) VALUES (?,?,?,?)",
                    (kind, key, encoded, _now_text()),
                )
            except sqlite3.IntegrityError:
                row = db.execute(
                    "SELECT record FROM ledger WHERE kind=? AND key=?", (kind, key)
                ).fetchone()
                return json.loads(row[0])
        return record

    def upsert_ledger(self, kind, key, record):
        """写入或更新事务核对记录；终态登记仍走 append_ledger 保持只追加、不可改写。"""
        encoded = json.dumps(record, ensure_ascii=False)
        active = self.active.get()
        if active:
            db = active[0]
        else:
            db = self.connect()
        try:
            db.execute(
                "INSERT INTO ledger (kind, key, record, created_at) VALUES (?,?,?,?)"
                " ON CONFLICT(kind, key) DO UPDATE SET record=excluded.record,"
                " created_at=excluded.created_at",
                (kind, key, encoded, _now_text()),
            )
            if not active:
                db.commit()
        finally:
            if not active:
                db.close()
        return record

    def ledger_by_key(self, kind, key):
        active = self.active.get()
        db = active[0] if active else self.connect()
        try:
            row = db.execute(
                "SELECT record FROM ledger WHERE kind=? AND key=?", (kind, key)
            ).fetchone()
            return json.loads(row[0]) if row else None
        finally:
            if not active:
                db.close()

    def ledger_rows(self, kind, prefix=None):
        active = self.active.get()
        db = active[0] if active else self.connect()
        try:
            if prefix is None:
                cursor = db.execute(
                    "SELECT record FROM ledger WHERE kind=? ORDER BY id", (kind,)
                )
            else:
                cursor = db.execute(
                    "SELECT record FROM ledger WHERE kind=? AND key LIKE ? ORDER BY id",
                    (kind, prefix + "%"),
                )
            return [json.loads(row[0]) for row in cursor]
        finally:
            if not active:
                db.close()


def _now_text():
    from datetime import datetime
    return datetime.now().isoformat(timespec="seconds")


store = Store()
