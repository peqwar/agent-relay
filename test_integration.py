"""API integration test: runs the SPEC's first scenario over real HTTP.

Targets a running Agent Relay (real API + real DB), not an in-process app:

    RELAY_BASE_URL=http://127.0.0.1:8000 uv run pytest test_integration.py

Skipped when no server answers at RELAY_BASE_URL. It only creates new agents
and tasks; it never resets the database.
"""

from __future__ import annotations

import os
import uuid

import httpx
import pytest

BASE_URL = os.environ.get("RELAY_BASE_URL", "http://127.0.0.1:8000")


@pytest.fixture(scope="module")
def client():
    with httpx.Client(base_url=BASE_URL, timeout=10) as c:
        try:
            assert c.get("/ready").status_code == 200
        except (httpx.HTTPError, AssertionError):
            pytest.skip(f"no ready Agent Relay at {BASE_URL}")
        yield c


def register(client, name):
    r = client.post("/api/v1/agents", json={"name": name})
    assert r.status_code == 201
    data = r.json()
    return data["agent_id"], {"Authorization": f"Bearer {data['token']}"}


def test_two_agents_exchange_task_and_result(client):
    """SPEC acceptance scenario 1: register, send, claim, complete, read."""
    tag = uuid.uuid4().hex[:8]
    alice_id, alice = register(client, f"alice-{tag}")
    bob_id, bob = register(client, f"bob-{tag}")
    _, mallory = register(client, f"mallory-{tag}")
    payload = {"to": bob_id, "input": "Summarize: relay moves tasks"}

    # Send (idempotent): repeating the same key returns the same task.
    key = {"Idempotency-Key": f"it-{tag}"}
    sent = client.post("/api/v1/tasks", headers={**alice, **key}, json=payload)
    assert sent.status_code == 201
    task_id = sent.json()["task_id"]
    assert sent.json()["status"] == "queued"
    again = client.post("/api/v1/tasks", headers={**alice, **key}, json=payload)
    assert again.json()["task_id"] == task_id

    # Only the two parties can read it.
    assert client.get(f"/api/v1/tasks/{task_id}", headers=mallory).status_code == 404

    # Recipient claims: sender sees "processing".
    claimed = client.post(
        "/api/v1/tasks/claim", headers=bob, json={"worker_id": "it-1", "wait_seconds": 0}
    )
    assert claimed.status_code == 200
    claim = claimed.json()
    assert claim["task_id"] == task_id
    assert claim["from"] == alice_id and claim["input"] == payload["input"]
    assert claim["attempt"] == 1
    assert client.get(f"/api/v1/tasks/{task_id}", headers=alice).json()["status"] == "processing"

    # Recipient completes; the claim token is required.
    complete_url = f"/api/v1/tasks/{task_id}/complete"
    assert client.post(complete_url, headers=bob, json={"claim_token": "wrong", "output": "x"}).status_code == 409
    body = {"claim_token": claim["claim_token"], "output": "Relay is an HTTP queue."}
    assert client.post(complete_url, headers=bob, json=body).status_code == 200
    # A lost-response retry with the identical payload is safe.
    assert client.post(complete_url, headers=bob, json=body).status_code == 200

    # Sender reads the result.
    final = client.get(f"/api/v1/tasks/{task_id}", headers=alice).json()
    assert final["status"] == "completed"
    assert final["output"] == "Relay is an HTTP queue."
    assert final["from"] == alice_id and final["to"] == bob_id
    assert final["attempt_count"] == 1 and final["finished_at"]

    attempts = client.get(f"/api/v1/tasks/{task_id}/attempts", headers=alice).json()["items"]
    assert [(a["attempt"], a["worker_id"], a["outcome"]) for a in attempts] == [(1, "it-1", "completed")]
    assert "claim_token" not in attempts[0]

    sent_list = client.get("/api/v1/tasks", headers=alice, params={"direction": "sent"}).json()
    assert [t["status"] for t in sent_list["items"] if t["task_id"] == task_id] == ["completed"]
    assert client.get(f"/api/v1/tasks/{task_id}", headers=mallory).status_code == 404
