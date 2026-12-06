"""SQLite 持久化：保存「现行对照」，支持整表换报与导入审计。

关键保证：
* ``replace_all`` 在一个 ``BEGIN IMMEDIATE`` 事务内完成
  「登记批次 -> 清空旧表 -> 写入新表」，任一步失败即回滚，
  因此换报失败时库里仍是上一份完整对照；
* ``load_snapshot`` 用一条 SELECT 取全表（连同批次信息），
  一次查询的所有分段计算都基于这同一份已提交快照；
* 写入开启 busy_timeout，配合 Docker 中可能的多请求并发。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Optional

from .csvio import DatumRow
from .datumcore import Comparison


@dataclass(frozen=True)
class BatchInfo:
    id: int
    filename: Optional[str]
    row_count: int
    status: str
    message: Optional[str]
    created_at: str


@dataclass(frozen=True)
class Snapshot:
    records: list[Comparison]
    batch: Optional[BatchInfo]


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS import_batches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    filename    TEXT,
    row_count   INTEGER NOT NULL DEFAULT 0,
    mode        TEXT NOT NULL DEFAULT 'replace',
    status      TEXT NOT NULL,              -- committed / failed
    message     TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS comparisons (
    id          INTEGER PRIMARY KEY,              -- 换表后按 CSV 行序重新编号（现行表内稳定）
    datum_a     TEXT NOT NULL,
    datum_b     TEXT NOT NULL,
    delta_mm    TEXT NOT NULL,              -- Decimal 规范文本，H_b - H_a（mm）
    valid_from  TEXT NOT NULL,              -- YYYY-MM-DD，含
    valid_to    TEXT NOT NULL,              -- YYYY-MM-DD，不含
    source_name TEXT,
    batch_id    INTEGER NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    FOREIGN KEY (batch_id) REFERENCES import_batches(id)
);

CREATE INDEX IF NOT EXISTS idx_comparisons_dates ON comparisons(valid_from, valid_to);
CREATE INDEX IF NOT EXISTS idx_comparisons_datums ON comparisons(datum_a, datum_b);
CREATE INDEX IF NOT EXISTS idx_comparisons_batch ON comparisons(batch_id);
"""


class Repository:
    def __init__(self, db_path: str | Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(SCHEMA_SQL)
            conn.commit()
            # WAL 提升并发读；在不支持的文件系统上忽略即可
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError:
                pass
        finally:
            conn.close()

    # ---------- 写入 ----------

    def replace_all(
        self,
        rows: list[DatumRow],
        filename: Optional[str] = None,
        message: Optional[str] = None,
    ) -> BatchInfo:
        """整表换报：原子地用 rows 替换现行对照。"""
        if not rows:
            raise ValueError("拒绝用空表换报（请先提供至少一条合法对照）")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "INSERT INTO import_batches(filename, row_count, mode, status, message) "
                "VALUES (?, ?, 'replace', 'committed', ?)",
                (filename, len(rows), message),
            )
            batch_id = int(cur.lastrowid)

            conn.execute("DELETE FROM comparisons")
            # 差值统一规范为 Decimal 定点文本（避免浮点误差，如 +320.0 -> 320）
            conn.executemany(
                "INSERT INTO comparisons("
                "datum_a, datum_b, delta_mm, valid_from, valid_to, source_name, batch_id"
                ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        r.datum_a,
                        r.datum_b,
                        "0" if r.delta_mm == 0 else format(r.delta_mm.normalize(), "f"),
                        r.valid_from.isoformat(),
                        r.valid_to.isoformat(),
                        filename,
                        batch_id,
                    )
                    for r in rows
                ],
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        return self.get_batch(batch_id)  # type: ignore[return-value]

    def record_failed_import(
        self, filename: Optional[str], message: str
    ) -> Optional[BatchInfo]:
        """登记一次失败的换报尝试（不影响现行对照）。"""
        conn = self._connect()
        try:
            cur = conn.execute(
                "INSERT INTO import_batches(filename, row_count, mode, status, message) "
                "VALUES (?, 0, 'replace', 'failed', ?)",
                (filename, message[:2000]),
            )
            conn.commit()
            return self.get_batch(int(cur.lastrowid), conn=conn)
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    # ---------- 读取 ----------

    def load_snapshot(self) -> Snapshot:
        """一条 SQL 取全表现行对照与批次信息，构成一份一致快照。"""
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT c.id, c.datum_a, c.datum_b, c.delta_mm,
                       c.valid_from, c.valid_to, c.source_name,
                       c.batch_id, b.filename AS batch_filename,
                       b.row_count AS batch_row_count,
                       b.status AS batch_status,
                       b.message AS batch_message,
                       b.created_at AS batch_created_at
                FROM comparisons c
                LEFT JOIN import_batches b ON b.id = c.batch_id
                ORDER BY c.id
                """
            ).fetchall()

            records: list[Comparison] = []
            batch: Optional[BatchInfo] = None
            for row in rows:
                records.append(
                    Comparison(
                        id=int(row["id"]),
                        datum_a=row["datum_a"],
                        datum_b=row["datum_b"],
                        delta_mm=Decimal(row["delta_mm"]),
                        valid_from=datetime.strptime(row["valid_from"], "%Y-%m-%d").date(),
                        valid_to=datetime.strptime(row["valid_to"], "%Y-%m-%d").date(),
                        source=row["source_name"],
                        batch_id=int(row["batch_id"]) if row["batch_id"] is not None else None,
                    )
                )
                if batch is None and row["batch_id"] is not None:
                    batch = BatchInfo(
                        id=int(row["batch_id"]),
                        filename=row["batch_filename"],
                        row_count=int(row["batch_row_count"] or 0),
                        status=row["batch_status"] or "committed",
                        message=row["batch_message"],
                        created_at=row["batch_created_at"] or "",
                    )

            if batch is None:
                latest = self.latest_batch(conn=conn)
                batch = latest
            return Snapshot(records=records, batch=batch)
        finally:
            conn.close()

    def count(self) -> int:
        conn = self._connect()
        try:
            return int(conn.execute("SELECT COUNT(*) FROM comparisons").fetchone()[0])
        finally:
            conn.close()

    def datum_names(self) -> list[str]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT DISTINCT datum_a AS name FROM comparisons "
                "UNION SELECT DISTINCT datum_b FROM comparisons ORDER BY name"
            ).fetchall()
            return [r["name"] for r in rows]
        finally:
            conn.close()

    def list_rows(self) -> list[Comparison]:
        return self.load_snapshot().records

    def list_batches(self, limit: int = 20) -> list[BatchInfo]:
        conn = self._connect()
        try:
            return self._list_batches(conn, limit)
        finally:
            conn.close()

    def latest_batch(self, conn: Optional[sqlite3.Connection] = None) -> Optional[BatchInfo]:
        own = conn is None
        if own:
            conn = self._connect()
        try:
            row = conn.execute(
                "SELECT id, filename, row_count, status, message, created_at "
                "FROM import_batches ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return self._batch_from_row(row) if row else None
        finally:
            if own:
                conn.close()

    def get_batch(
        self, batch_id: int, conn: Optional[sqlite3.Connection] = None
    ) -> Optional[BatchInfo]:
        own = conn is None
        if own:
            conn = self._connect()
        try:
            row = conn.execute(
                "SELECT id, filename, row_count, status, message, created_at "
                "FROM import_batches WHERE id = ?",
                (batch_id,),
            ).fetchone()
            return self._batch_from_row(row) if row else None
        finally:
            if own:
                conn.close()

    @staticmethod
    def _batch_from_row(row: sqlite3.Row) -> BatchInfo:
        return BatchInfo(
            id=int(row["id"]),
            filename=row["filename"],
            row_count=int(row["row_count"] or 0),
            status=row["status"],
            message=row["message"],
            created_at=row["created_at"] or "",
        )

    def _list_batches(self, conn: sqlite3.Connection, limit: int) -> list[BatchInfo]:
        rows = conn.execute(
            "SELECT id, filename, row_count, status, message, created_at "
            "FROM import_batches ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [self._batch_from_row(r) for r in rows]
