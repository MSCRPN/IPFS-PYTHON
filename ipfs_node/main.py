from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote, unquote

import httpx
from fastapi import Body, FastAPI, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse

from .core import (
    DEFAULT_CHUNK_SIZE,
    assemble_bytes,
    chunk_bytes,
    cid_for,
    is_cid,
    make_manifest,
    manifest_cid,
    validate_manifest,
)
from .storage import Storage

logger = logging.getLogger("ipfs_node")
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

HTTP_TIMEOUT = httpx.Timeout(30.0, connect=2.0)
HEARTBEAT_INTERVAL = float(os.getenv("HEARTBEAT_INTERVAL", "2"))
PEER_TTL = float(os.getenv("PEER_TTL", "10"))

def _manifest_headers(row: dict[str, Any]) -> dict[str, str]:
    return {
        "X-Filename": quote(row.get("filename") or "", safe=""),
        "X-Content-Type": quote(row.get("content_type") or "application/octet-stream", safe=""),
    }

class Node:

    def __init__(
        self,
        storage: Storage,
        node_id: str,
        node_url: str,
        static_peers: list[str],
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> None:
        self.storage = storage
        self.node_id = node_id
        self.node_url = node_url.rstrip("/")
        self.static_peers = [peer.rstrip("/") for peer in static_peers if peer.strip()]
        self.chunk_size = chunk_size
        self._synced: set[str] = set()
        self._lock = threading.Lock()

    def peers(self) -> list[str]:
        result: list[str] = []
        discovered = self.storage.alive_peer_urls(PEER_TTL)
        for url in [*self.static_peers, *discovered]:
            url = url.rstrip("/")
            if url and url != self.node_url and url not in result:
                result.append(url)
        return result

    def get_block(self, cid: str) -> bytes | None:
        local = self.storage.get_block(cid)
        if local is not None:
            return local
        for peer in self.peers():
            try:
                response = httpx.get(f"{peer}/blocks/{cid}", timeout=HTTP_TIMEOUT)
            except httpx.HTTPError as exc:
                logger.info("peer %s is unavailable while fetching block %s: %s", peer, cid, exc)
                continue
            if response.status_code != 200:
                continue
            data = response.content
            if cid_for(data) != cid:
                logger.warning("peer %s returned a block with wrong CID %s", peer, cid)
                continue
            self.storage.put_block(cid, data)
            logger.info("block %s replicated from %s", cid, peer)
            return data
        return None

    def get_manifest(self, cid: str) -> dict[str, Any] | None:
        local = self.storage.get_manifest(cid)
        if local is not None:
            return local
        for peer in self.peers():
            try:
                response = httpx.get(f"{peer}/manifests/{cid}", timeout=HTTP_TIMEOUT)
            except httpx.HTTPError as exc:
                logger.info("peer %s is unavailable while fetching manifest %s: %s", peer, cid, exc)
                continue
            if response.status_code != 200:
                continue
            try:
                manifest = validate_manifest(response.json())
                if manifest_cid(manifest) != cid:
                    logger.warning("peer %s returned a manifest with wrong CID %s", peer, cid)
                    continue
            except ValueError as exc:
                logger.warning("peer %s returned an invalid manifest: %s", peer, exc)
                continue
            filename = unquote(response.headers.get("X-Filename", "")) or f"{cid}.bin"
            content_type = (
                unquote(response.headers.get("X-Content-Type", "")) or "application/octet-stream"
            )
            self.storage.put_manifest(cid, manifest, filename, content_type)
            logger.info("manifest %s replicated from %s", cid, peer)
            return self.storage.get_manifest(cid)
        return None

    def _push_block(self, peer: str, cid: str, data: bytes) -> bool:
        try:
            response = httpx.put(f"{peer}/blocks/{cid}", content=data, timeout=HTTP_TIMEOUT)
        except httpx.HTTPError as exc:
            logger.info("could not push block %s to %s: %s", cid, peer, exc)
            return False
        return response.status_code in (200, 201, 204)

    def push_manifest(self, peer: str, row: dict[str, Any]) -> bool:
        cid = row["cid"]
        manifest = row["body"]
        for chunk_cid in manifest.get("chunks", []):
            data = self.storage.get_block(chunk_cid)
            if data is None:
                logger.warning("cannot replicate %s to %s: missing block %s", cid, peer, chunk_cid)
                return False
            if not self._push_block(peer, chunk_cid, data):
                return False
        try:
            response = httpx.put(
                f"{peer}/manifests/{cid}",
                json=manifest,
                params={
                    "filename": row.get("filename") or "",
                    "content_type": row.get("content_type") or "application/octet-stream",
                },
                timeout=HTTP_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            logger.info("could not push manifest %s to %s: %s", cid, peer, exc)
            return False
        return response.status_code in (200, 201)

    def push_all_to(self, peer: str) -> bool:
        ok = True
        for row in self.storage.list_manifests():
            if not self.push_manifest(peer, row):
                ok = False
        return ok

    def push_manifest_to_peers(self, cid: str) -> dict[str, bool]:
        row = self.storage.get_manifest(cid)
        if row is None:
            return {}
        results: dict[str, bool] = {}
        for peer in self.peers():
            results[peer] = self.push_manifest(peer, row)
        return results

def heartbeat_loop(node: Node, stop: threading.Event) -> None:
    logger.info("heartbeat loop started for %s (%s)", node.node_id, node.node_url)
    while not stop.is_set():
        try:
            node.storage.heartbeat()
            current = set(node.peers())
            with node._lock:
                node._synced.intersection_update(current)
                to_sync = [peer for peer in current if peer not in node._synced]
            for peer in to_sync:
                logger.info("new peer %s — sending our manifests", peer)
                if node.push_all_to(peer):
                    with node._lock:
                        node._synced.add(peer)
        except Exception:
            logger.exception("heartbeat iteration failed")
        stop.wait(HEARTBEAT_INTERVAL)

def create_app() -> FastAPI:
    database_url = os.getenv("DATABASE_URL", "postgresql://ipfs:ipfs@localhost:5432/ipfs")
    node_id = os.getenv("NODE_ID", "node1")
    node_url = os.getenv("NODE_URL", "http://localhost:8080").rstrip("/")
    static_peers = [p.strip() for p in os.getenv("IPFS_PEER", "").split(",") if p.strip()]
    chunk_size = int(os.getenv("CHUNK_SIZE", str(DEFAULT_CHUNK_SIZE)))

    storage = Storage(database_url, node_id, node_url)
    node = Node(storage, node_id, node_url, static_peers, chunk_size)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        stop = threading.Event()
        thread = threading.Thread(
            target=heartbeat_loop, args=(node, stop), daemon=True, name="heartbeat"
        )
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=2)

    app = FastAPI(
        title="mini-IPFS node",
        version="0.1.0",
        description=(
            "Упрощённый IPFS-узел: файлы адресуются по содержимому (SHA-256), "
            "чанки и манифесты хранятся в PostgreSQL, репликация — по HTTP. "
            "Доп. задания: PostgreSQL + автоматическое обнаружение реплик."
        ),
        lifespan=lifespan,
    )
    app.state.node = node

    @app.get("/", tags=["meta"], summary="Информация о сервисе")
    def root() -> dict[str, Any]:
        return {"service": "ipfs-node", "node_id": node.node_id, "docs": "/docs"}

    @app.get("/health", tags=["meta"], summary="Состояние узла, соседи и счётчики")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "node_id": node.node_id,
            "peers": node.peers(),
            "stats": storage.stats(),
        }

    @app.get("/peers", tags=["meta"], summary="Известные живые соседи")
    def list_peers() -> dict[str, Any]:
        return {"node_id": node.node_id, "peers": node.peers()}

    @app.put(
        "/files",
        status_code=201,
        tags=["files"],
        summary="Загрузить файл: нарезать на чанки, сохранить и разослать репликам",
    )
    def upload_file(file: UploadFile = File(..., description="Файл для загрузки")) -> dict[str, Any]:
        data = file.file.read()
        manifest = make_manifest(data, node.chunk_size)
        cid = manifest_cid(manifest)
        filename = file.filename or f"{cid}.bin"
        content_type = file.content_type or "application/octet-stream"

        for chunk in chunk_bytes(data, node.chunk_size):
            storage.put_block(cid_for(chunk), chunk)
        storage.put_manifest(cid, manifest, filename, content_type)

        replication = node.push_manifest_to_peers(cid)

        return {
            "cid": cid,
            "filename": filename,
            "size": len(data),
            "chunks": len(manifest["chunks"]),
            "chunk_size": node.chunk_size,
            "replication": replication,
        }

    @app.get(
        "/files/{cid}",
        tags=["files"],
        summary="Скачать файл по CID манифеста",
        response_class=Response,
        responses={200: {"content": {"application/octet-stream": {}}}},
    )
    def download_file(cid: str) -> Response:
        if not is_cid(cid):
            raise HTTPException(status_code=400, detail="invalid CID")
        row = node.get_manifest(cid)
        if row is None:
            raise HTTPException(status_code=404, detail="file not found")
        try:
            manifest = validate_manifest(row["body"])
        except ValueError as exc:
            raise HTTPException(status_code=500, detail=f"stored manifest is invalid: {exc}")

        chunks: list[bytes] = []
        for chunk_cid in manifest["chunks"]:
            chunk = node.get_block(chunk_cid)
            if chunk is None:
                raise HTTPException(
                    status_code=404, detail=f"chunk {chunk_cid} is unavailable on this node"
                )
            chunks.append(chunk)
        try:
            data = assemble_bytes(chunks, manifest)
        except ValueError as exc:
            raise HTTPException(status_code=500, detail=f"stored data is corrupted: {exc}")

        filename = row.get("filename") or f"{cid}.bin"
        headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}"}
        return Response(
            content=data,
            media_type=row.get("content_type") or "application/octet-stream",
            headers=headers,
        )

    @app.get("/manifests/{cid}", tags=["manifests"], summary="Получить манифест по CID")
    def get_manifest(cid: str) -> JSONResponse:
        if not is_cid(cid):
            raise HTTPException(status_code=400, detail="invalid CID")
        row = node.get_manifest(cid)
        if row is None:
            raise HTTPException(status_code=404, detail="manifest not found")
        return JSONResponse(content=row["body"], headers=_manifest_headers(row))

    @app.put(
        "/manifests/{cid}",
        tags=["manifests", "replication"],
        summary="Принять манифест от другой ноды (репликация)",
    )
    def put_manifest(
        cid: str,
        manifest: dict[str, Any] = Body(..., description="JSON-манифест"),
        filename: str = Query("", description="Имя файла (метаданные, не входят в CID)"),
        content_type: str = Query("application/octet-stream"),
    ) -> dict[str, Any]:
        if not is_cid(cid):
            raise HTTPException(status_code=400, detail="invalid CID")
        try:
            obj = validate_manifest(manifest)
            if manifest_cid(obj) != cid:
                raise HTTPException(status_code=422, detail="manifest CID mismatch")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        storage.put_manifest(
            cid, obj, filename or f"{cid}.bin", content_type or "application/octet-stream"
        )
        return {"cid": cid, "stored": True}

    @app.get(
        "/blocks/{cid}",
        tags=["blocks"],
        summary="Получить один блок (чанк) по CID",
        response_class=Response,
        responses={200: {"content": {"application/octet-stream": {}}}},
    )
    def get_block(cid: str) -> Response:
        if not is_cid(cid):
            raise HTTPException(status_code=400, detail="invalid CID")
        data = node.get_block(cid)
        if data is None:
            raise HTTPException(status_code=404, detail="block not found")
        return Response(content=data, media_type="application/octet-stream")

    @app.put(
        "/blocks/{cid}",
        tags=["blocks", "replication"],
        summary="Принять блок от другой ноды (репликация)",
    )
    async def put_block(cid: str, request: Request) -> dict[str, Any]:
        if not is_cid(cid):
            raise HTTPException(status_code=400, detail="invalid CID")
        data = await request.body()
        if not data:
            raise HTTPException(status_code=422, detail="empty block")
        if cid_for(data) != cid:
            raise HTTPException(status_code=422, detail="block CID mismatch")
        storage.put_block(cid, data)
        return {"cid": cid, "size": len(data), "stored": True}

    return app

app = create_app()
