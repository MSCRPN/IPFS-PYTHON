from __future__ import annotations

import logging
import time
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

logger = logging.getLogger(__name__)

_SCHEMA_LOCK_ID = 424242

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS blocks (
        node_id TEXT NOT NULL,
        cid TEXT NOT NULL,
        data BYTEA NOT NULL,
        PRIMARY KEY (node_id, cid)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS manifests (
        node_id TEXT NOT NULL,
        cid TEXT NOT NULL,
        body JSONB NOT NULL,
        filename TEXT NOT NULL DEFAULT '',
        content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
        PRIMARY KEY (node_id, cid)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS nodes (
        node_id TEXT PRIMARY KEY,
        url TEXT NOT NULL,
        last_seen TIMESTAMPTZ NOT NULL
    )
    """,
)

class Storage:

    def __init__(self, database_url: str, node_id: str, node_url: str) -> None:
        self.database_url = database_url
        self.node_id = node_id
        self.node_url = node_url.rstrip("/")
        self._init_schema()

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(self.database_url, row_factory=dict_row)

    def _init_schema(self) -> None:
        last_error: Exception | None = None
        for attempt in range(1, 31):
            try:
                with self._connect() as conn:
                    conn.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_ID,))
                    for statement in _SCHEMA:
                        conn.execute(statement)
                return
            except psycopg.OperationalError as exc:
                last_error = exc
                logger.warning("PostgreSQL is not ready (attempt %s/30): %s", attempt, exc)
                time.sleep(1)
        raise RuntimeError("could not initialize the schema") from last_error

    def put_block(self, cid: str, data: bytes) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO blocks (node_id, cid, data) VALUES (%s, %s, %s) "
                "ON CONFLICT (node_id, cid) DO NOTHING",
                (self.node_id, cid, data),
            )

    def get_block(self, cid: str) -> bytes | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT data FROM blocks WHERE node_id = %s AND cid = %s",
                (self.node_id, cid),
            ).fetchone()
        if row is None:
            return None
        return bytes(row["data"])

    def list_block_cids(self) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT cid FROM blocks WHERE node_id = %s ORDER BY cid",
                (self.node_id,),
            ).fetchall()
        return [row["cid"] for row in rows]

    def put_manifest(
        self,
        cid: str,
        manifest: dict[str, Any],
        filename: str = "",
        content_type: str = "application/octet-stream",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO manifests (node_id, cid, body, filename, content_type) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (node_id, cid) DO UPDATE SET "
                "body = EXCLUDED.body, filename = EXCLUDED.filename, "
                "content_type = EXCLUDED.content_type",
                (
                    self.node_id,
                    cid,
                    Jsonb(manifest),
                    filename or "",
                    content_type or "application/octet-stream",
                ),
            )

    def get_manifest(self, cid: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT cid, body, filename, content_type FROM manifests "
                "WHERE node_id = %s AND cid = %s",
                (self.node_id, cid),
            ).fetchone()
        if row is None:
            return None
        return {
            "cid": row["cid"],
            "body": row["body"],
            "filename": row["filename"],
            "content_type": row["content_type"],
        }

    def list_manifests(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT cid, body, filename, content_type FROM manifests "
                "WHERE node_id = %s ORDER BY cid",
                (self.node_id,),
            ).fetchall()
        return [
            {
                "cid": row["cid"],
                "body": row["body"],
                "filename": row["filename"],
                "content_type": row["content_type"],
            }
            for row in rows
        ]

    def delete_manifest(self, cid: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM manifests WHERE node_id = %s AND cid = %s",
                (self.node_id, cid),
            )

    def heartbeat(self) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO nodes (node_id, url, last_seen) VALUES (%s, %s, now()) "
                "ON CONFLICT (node_id) DO UPDATE SET url = EXCLUDED.url, last_seen = now()",
                (self.node_id, self.node_url),
            )

    def alive_peer_urls(self, ttl_seconds: float) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT url FROM nodes WHERE node_id <> %s "
                "AND last_seen > now() - (%s * interval '1 second') ORDER BY node_id",
                (self.node_id, ttl_seconds),
            ).fetchall()
        return [row["url"].rstrip("/") for row in rows]

    def stats(self) -> dict[str, int]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT "
                "(SELECT count(*) FROM blocks WHERE node_id = %s) AS blocks, "
                "(SELECT count(*) FROM manifests WHERE node_id = %s) AS manifests",
                (self.node_id, self.node_id),
            ).fetchone()
        return {"blocks": int(row["blocks"]), "manifests": int(row["manifests"])}
