from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "ipfs-coursework-it"

PORT_ENV = {
    "NODE1_PORT": "18081",
    "NODE2_PORT": "18082",
    "UPLOADER_PORT": "18083",
    "NODE3_PORT": "18084",
}
NODE1 = "http://127.0.0.1:18081"
NODE2 = "http://127.0.0.1:18082"
UPLOADER = "http://127.0.0.1:18083"
NODE3 = "http://127.0.0.1:18084"

pytestmark = pytest.mark.integration

def _docker_available() -> bool:
    try:
        result = subprocess.run(["docker", "info"], capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0

def _compose(*args: str, timeout: int = 600, check: bool = True) -> subprocess.CompletedProcess:
    command = [
        "docker", "compose", "-p", PROJECT, "-f", str(ROOT / "docker-compose.yml"), *args,
    ]
    env = os.environ.copy()
    env.update(PORT_ENV)
    return subprocess.run(
        command, cwd=ROOT, capture_output=True, text=True, timeout=timeout, check=check, env=env
    )

def _wait_http(url: str, timeout: float = 240.0) -> httpx.Response:
    deadline = time.monotonic() + timeout
    last = "no response"
    while time.monotonic() < deadline:
        try:
            response = httpx.get(url, timeout=2.0)
            if response.status_code == 200:
                return response
            last = f"HTTP {response.status_code}"
        except httpx.HTTPError as exc:
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(0.5)
    pytest.fail(f"{url} did not become ready in {timeout:.0f}s (last: {last})")

def _wait_status(url: str, timeout: float = 30.0) -> httpx.Response:
    deadline = time.monotonic() + timeout
    last = "no response"
    while time.monotonic() < deadline:
        try:
            response = httpx.get(url, timeout=5.0)
            if response.status_code == 200:
                return response
            last = f"HTTP {response.status_code}"
        except httpx.HTTPError as exc:
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(0.5)
    pytest.fail(f"{url} did not return 200 in {timeout:.0f}s (last: {last})")

def _wait_until(predicate, timeout: float, message: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    pytest.fail(message)

@pytest.fixture(scope="module")
def stack():
    if not _docker_available():
        pytest.skip("Docker is not available — start Docker Desktop to run the integration test")

    _compose("--profile", "extra", "down", "-v", "--remove-orphans", timeout=180, check=False)
    try:
        _compose("up", "-d", "--build", timeout=900)
        _wait_http(f"{NODE1}/health")
        _wait_http(f"{NODE2}/health")
        _wait_http(f"{UPLOADER}/health")
        yield
    finally:
        _compose("--profile", "extra", "down", "-v", "--remove-orphans", timeout=180, check=False)

def test_uploader_generates_png_and_uploads_it(stack):
    response = httpx.post(f"{UPLOADER}/generate", params={"seed": 42}, timeout=30.0)
    assert response.status_code == 201, response.text
    payload = response.json()
    cid = payload["cid"]
    assert payload["filename"].endswith(".png")
    assert payload["size"] > 100
    assert len(cid) == 64

    first = _wait_status(f"{NODE1}/files/{cid}")
    assert first.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(first.content) == payload["size"]
    second = _wait_status(f"{NODE2}/files/{cid}")
    assert second.content == first.content

    manifest = httpx.get(f"{NODE1}/manifests/{cid}", timeout=10.0)
    assert manifest.status_code == 200
    assert manifest.json()["size"] == payload["size"]

def test_replication_survives_node1_stop_and_node2_restart(stack):
    original = os.urandom(300_000) + b"tail-marker"

    response = httpx.put(
        f"{NODE1}/files",
        files={"file": ("integration.bin", original, "application/octet-stream")},
        timeout=60.0,
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    cid = payload["cid"]
    assert payload["size"] == len(original)
    assert payload["chunks"] == 2

    manifest_response = _wait_status(f"{NODE2}/manifests/{cid}")
    manifest = manifest_response.json()
    assert manifest["size"] == len(original)
    assert len(manifest["chunks"]) == 2

    _compose("stop", "node1", timeout=120)

    downloaded = httpx.get(f"{NODE2}/files/{cid}", timeout=60.0)
    assert downloaded.status_code == 200
    assert downloaded.content == original

    _compose("restart", "node2", timeout=120)
    _wait_http(f"{NODE2}/health")
    after_restart = httpx.get(f"{NODE2}/files/{cid}", timeout=60.0)
    assert after_restart.status_code == 200
    assert after_restart.content == original

    _compose("start", "node1", timeout=120)
    _wait_http(f"{NODE1}/health")

def test_new_replica_is_discovered_and_receives_existing_data(stack):
    original = (b"automatic-discovery " * 3000) + b"end"
    response = httpx.put(
        f"{NODE1}/files",
        files={"file": ("discovery.bin", original, "application/octet-stream")},
        timeout=60.0,
    )
    assert response.status_code == 201, response.text
    cid = response.json()["cid"]

    peers_before = httpx.get(f"{NODE1}/peers", timeout=10.0).json()["peers"]
    assert "http://node3:8080" not in peers_before

    _compose("--profile", "extra", "up", "-d", "node3", timeout=300)
    _wait_http(f"{NODE3}/health")

    _wait_until(
        lambda: "http://node3:8080" in httpx.get(f"{NODE1}/peers", timeout=10.0).json()["peers"],
        timeout=30.0,
        message="node1 did not discover node3 in time",
    )
    node3_peers = httpx.get(f"{NODE3}/peers", timeout=10.0).json()["peers"]
    assert "http://node1:8080" in node3_peers
    assert "http://node2:8080" in node3_peers

    got = _wait_status(f"{NODE3}/files/{cid}", timeout=30.0)
    assert got.content == original

    fresh = os.urandom(20_000) + b"after-discovery"
    response = httpx.put(
        f"{NODE1}/files",
        files={"file": ("fresh.bin", fresh, "application/octet-stream")},
        timeout=60.0,
    )
    assert response.status_code == 201, response.text
    fresh_cid = response.json()["cid"]
    fresh_got = _wait_status(f"{NODE3}/files/{fresh_cid}", timeout=30.0)
    assert fresh_got.content == fresh
