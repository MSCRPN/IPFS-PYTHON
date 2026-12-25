from __future__ import annotations

import io
import os
import random
import time
from urllib.parse import quote

import httpx
from fastapi import FastAPI, HTTPException, Query
from PIL import Image, ImageDraw

NODE_URL = (
    os.getenv("NODE_URL") or os.getenv("IPFS_NODE_URL") or "http://localhost:8081"
).rstrip("/")
NODE_PUBLIC_URL = os.getenv("NODE_PUBLIC_URL", NODE_URL).rstrip("/")

UPLOAD_TIMEOUT = httpx.Timeout(30.0, connect=5.0)

app = FastAPI(
    title="uploader",
    version="0.1.0",
    description=(
        "Сервис-загрузчик: сам генерирует PNG-картинку и отправляет её на ipfs-node. "
        "Файл создаётся кодом (Pillow), детерминированно по seed."
    ),
)

def generate_png(seed: int, width: int = 256, height: int = 256) -> bytes:
    rng = random.Random(seed)

    start = tuple(rng.randrange(20, 130) for _ in range(3))
    end = tuple(rng.randrange(130, 256) for _ in range(3))
    image = Image.new("RGB", (width, height))
    pixels = image.load()
    for y in range(height):
        t = y / max(height - 1, 1)
        color = tuple(round(start[i] + (end[i] - start[i]) * t) for i in range(3))
        for x in range(width):
            pixels[x, y] = color

    draw = ImageDraw.Draw(image)
    for _ in range(60):
        shape = rng.choice(("rect", "ellipse", "line"))
        x0 = rng.randrange(width)
        y0 = rng.randrange(height)
        x1 = min(width - 1, x0 + rng.randrange(8, max(16, width // 2)))
        y1 = min(height - 1, y0 + rng.randrange(8, max(16, height // 2)))
        color = tuple(rng.randrange(256) for _ in range(3))
        if shape == "rect":
            draw.rectangle((x0, y0, x1, y1), fill=color)
        elif shape == "ellipse":
            draw.ellipse((x0, y0, x1, y1), fill=color)
        else:
            draw.line((x0, y0, x1, y1), fill=color, width=rng.randrange(1, 5))

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()

@app.get("/", tags=["meta"], summary="Информация о сервисе")
def root() -> dict[str, str]:
    return {
        "service": "uploader",
        "node": NODE_URL,
        "docs": "/docs",
        "usage": "POST /generate — создать PNG и загрузить его в ipfs-node",
    }

@app.get("/health", tags=["meta"], summary="Проверка сервиса")
def health() -> dict[str, str]:
    return {"status": "ok", "node": NODE_URL}

@app.post(
    "/generate",
    tags=["upload"],
    status_code=201,
    summary="Сгенерировать PNG и загрузить его на ipfs-node",
)
def generate_and_upload(
    seed: int | None = Query(
        None, ge=0, le=2**31 - 1, description="Seed генератора; если не задан — случайный"
    ),
    width: int = Query(256, ge=16, le=2048),
    height: int = Query(256, ge=16, le=2048),
) -> dict[str, object]:
    actual_seed = seed if seed is not None else random.SystemRandom().randrange(2**31)
    png = generate_png(actual_seed, width, height)
    filename = f"generated-{int(time.time())}-{actual_seed}.png"

    try:
        response = httpx.put(
            f"{NODE_URL}/files",
            files={"file": (filename, png, "image/png")},
            timeout=UPLOAD_TIMEOUT,
        )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"ipfs-node is unavailable: {exc}")

    if response.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail=f"ipfs-node rejected the upload ({response.status_code}): {response.text[:300]}",
        )

    payload = response.json()
    cid = payload["cid"]
    return {
        "cid": cid,
        "filename": filename,
        "size": len(png),
        "seed": actual_seed,
        "width": width,
        "height": height,
        "node": NODE_URL,
        "replication": payload.get("replication", {}),
        "download_url": f"{NODE_PUBLIC_URL}/files/{cid}",
        "manifest_url": f"{NODE_PUBLIC_URL}/manifests/{cid}",
        "docs_url": "http://localhost:8083/docs",
        "curl_download": f"curl -o {quote(filename)} \"{NODE_PUBLIC_URL}/files/{cid}\"",
    }
