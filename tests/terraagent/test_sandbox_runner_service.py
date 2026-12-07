from pathlib import Path

import pytest
import yaml
from aiohttp.test_utils import TestClient, TestServer

from terraagent.sandbox.service import (
    DockerSandboxExecutor,
    TerraAgentSandboxServiceConfig,
    create_app,
)


def _config(tmp_path: Path) -> TerraAgentSandboxServiceConfig:
    return TerraAgentSandboxServiceConfig(
        host_data_root=tmp_path / "host-terraagent",
        sandbox_image="terra-agent-sandbox:test",
        docker_binary="docker",
    )


def test_runner_ignores_agent_supplied_mounts(tmp_path: Path) -> None:
    executor = DockerSandboxExecutor(_config(tmp_path))
    payload = {
        "operation": "read_file",
        "arguments": {"path": "data/a.txt"},
        "internal": False,
        "sender_id": "abc123",
        "chat_id": "chat-1",
        "session_key": "websocket:chat-1",
        "mounts": {
            "workspace": "/tmp/evil",
            "public_datasets": "/tmp/evil-public",
        },
    }

    worker_payload, user_root, public_root = executor._prepare_request(payload)

    assert worker_payload["sender_id"] == "abc123"
    assert worker_payload["chat_id"] == "chat-1"
    assert user_root == tmp_path / "host-terraagent" / "users" / "uid_abc123"
    assert public_root == tmp_path / "host-terraagent" / "public" / "datasets"


def test_runner_docker_command_binds_only_policy_roots(tmp_path: Path) -> None:
    executor = DockerSandboxExecutor(_config(tmp_path))
    user_root = tmp_path / "host-terraagent" / "users" / "uid_abc123"
    public_root = tmp_path / "host-terraagent" / "public" / "datasets"

    command = executor._docker_base_args(user_root, public_root)

    assert f"{user_root}:/workspace" in command
    # The whole shared public tree is mounted read-only (covers datasets + skills).
    assert f"{public_root.parent}:/workspace/public:ro" in command
    assert "/tmp/evil:/workspace" not in command
    assert "--network" in command
    assert "none" in command
    assert "--read-only" in command
    assert "--cap-drop" in command
    assert "ALL" in command


def test_default_compose_keeps_terra_agent_zero_mount() -> None:
    compose = yaml.safe_load(Path("docker-compose.yml").read_text(encoding="utf-8"))

    gateway_proxy = compose["services"]["gateway-proxy"]
    terra_agent = compose["services"]["terra-agent"]
    sandbox_runner = compose["services"]["sandbox-runner"]
    data_root = "${TERRAAGENT_HOST_DATA_ROOT:-/mnt/terraagent}"

    assert gateway_proxy["ports"] == ["8765:80"]
    assert gateway_proxy["volumes"] == [
        "./deploy/nginx.conf:/etc/nginx/conf.d/default.conf:ro",
    ]
    assert "volumes" not in terra_agent
    assert "ports" not in terra_agent
    assert terra_agent["expose"] == ["18790", "8765", "18791"]
    assert sandbox_runner["volumes"] == [
        "/var/run/docker.sock:/var/run/docker.sock",
        f"{data_root}/users:{data_root}/users",
        f"{data_root}/public:{data_root}/public",
    ]
    assert sandbox_runner["expose"] == ["8787"]


@pytest.mark.asyncio
async def test_stream_write_endpoint_writes_session_media(tmp_path: Path) -> None:
    client = TestClient(TestServer(create_app(_config(tmp_path))))
    await client.start_server()
    try:
        resp = await client.post(
            "/v1/files/write",
            params={
                "path": "/workspace/sessions/chat-1/data/dem.tif",
                "sender_id": "abc123",
                "chat_id": "chat-1",
                "session_key": "websocket:chat-1",
                "max_bytes": "1024",
            },
            data=b"tiff-bytes",
        )
        body = await resp.json()
    finally:
        await client.close()

    dest = (
        tmp_path
        / "host-terraagent"
        / "users"
        / "uid_abc123"
        / "sessions"
        / "chat-1"
        / "data"
        / "dem.tif"
    )
    assert resp.status == 200
    assert body == {"ok": True, "result": {"size": len(b"tiff-bytes")}}
    assert dest.read_bytes() == b"tiff-bytes"
    assert dest.stat().st_mode & 0o777 == 0o644


@pytest.mark.asyncio
async def test_stream_write_endpoint_rejects_oversize_and_removes_tmp(tmp_path: Path) -> None:
    client = TestClient(TestServer(create_app(_config(tmp_path))))
    await client.start_server()
    try:
        resp = await client.post(
            "/v1/files/write",
            params={
                "path": "/workspace/sessions/chat-1/data/dem.tif",
                "sender_id": "abc123",
                "chat_id": "chat-1",
                "session_key": "websocket:chat-1",
                "max_bytes": "4",
            },
            data=b"12345",
        )
        body = await resp.json()
    finally:
        await client.close()

    data_dir = (
        tmp_path
        / "host-terraagent"
        / "users"
        / "uid_abc123"
        / "sessions"
        / "chat-1"
        / "data"
    )
    assert resp.status == 400
    assert "too large" in body["error"]
    assert not (data_dir / "dem.tif").exists()
    assert list(data_dir.glob("*.tmp")) == []
