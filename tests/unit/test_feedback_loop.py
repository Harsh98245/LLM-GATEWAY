"""Feedback -> candidate -> review -> export -> promote, end to end."""

import json
from pathlib import Path

from evalkit.promote import promote_candidates
from tests.conftest import Gateway

TICKET = {
    "prompt": "support-triage",
    "variables": {"ticket": "My card was declined at the store today."},
}


async def test_thumbs_down_creates_redacted_candidate(gw: Gateway) -> None:
    r = await gw.client.post(
        "/v1/chat",
        headers=gw.auth("support-app"),
        json={
            "prompt": "support-triage",
            "variables": {"ticket": "Card 4111 1111 1111 1111 declined, email jo@example.com"},
        },
    )
    assert r.status_code == 200
    rid = r.json()["request_id"]
    fb = await gw.client.post(
        "/v1/feedback",
        headers=gw.auth("support-app"),
        json={"request_id": rid, "rating": "down", "comment": "wrong category"},
    )
    assert fb.status_code == 201 and fb.json()["stored_as_candidate"] is True
    listed = await gw.client.get("/v1/admin/candidates", headers=gw.auth("platform-admin"))
    cands = [c for c in listed.json() if c["request_id"] == rid]
    assert cands and cands[0]["reason"] == "negative_feedback"
    dumped = json.dumps(cands[0])
    assert "4111" not in dumped and "jo@example.com" not in dumped


async def test_feedback_only_for_own_team(gw: Gateway) -> None:
    r = await gw.client.post("/v1/chat", headers=gw.auth("support-app"), json=TICKET)
    rid = r.json()["request_id"]
    other = await gw.client.post(
        "/v1/feedback",
        headers=gw.auth("platform-admin"),
        json={"request_id": rid, "rating": "down"},
    )
    assert other.status_code == 404
    missing = await gw.client.post(
        "/v1/feedback",
        headers=gw.auth("support-app"),
        json={"request_id": "req_doesnotexist", "rating": "up"},
    )
    assert missing.status_code == 404


async def test_thumbs_up_stores_feedback_only(gw: Gateway) -> None:
    r = await gw.client.post("/v1/chat", headers=gw.auth("support-app"), json=TICKET)
    fb = await gw.client.post(
        "/v1/feedback",
        headers=gw.auth("support-app"),
        json={"request_id": r.json()["request_id"], "rating": "up"},
    )
    assert fb.status_code == 201 and fb.json()["stored_as_candidate"] is False


async def test_review_export_promote(gw: Gateway, tmp_path: Path) -> None:
    r = await gw.client.post("/v1/chat", headers=gw.auth("support-app"), json=TICKET)
    rid = r.json()["request_id"]
    await gw.client.post(
        "/v1/feedback", headers=gw.auth("support-app"), json={"request_id": rid, "rating": "down"}
    )
    admin = gw.auth("platform-admin")
    cand = next(
        c
        for c in (await gw.client.get("/v1/admin/candidates", headers=admin)).json()
        if c["request_id"] == rid
    )
    bad = await gw.client.post(
        f"/v1/admin/candidates/{cand['id']}/review", headers=admin, json={"status": "approved"}
    )
    assert bad.status_code == 422
    ok = await gw.client.post(
        f"/v1/admin/candidates/{cand['id']}/review",
        headers=admin,
        json={"status": "approved", "expected": {"category": "card_issue", "priority": "medium"}},
    )
    assert ok.status_code == 200 and ok.json()["reviewed_by"] == "platform-admin"
    export = await gw.client.get("/v1/admin/candidates/export", headers=admin)
    src = tmp_path / "candidates.jsonl"
    src.write_text(export.text, encoding="utf-8")
    dest = tmp_path / "golden.jsonl"
    result = promote_candidates(src, dest)
    assert result["added"] == [f"cand-{cand['id']}"]
    again = promote_candidates(src, dest)
    assert again["added"] == [] and "duplicate" in next(iter(again["skipped"].values()))
    row = json.loads(dest.read_text(encoding="utf-8").splitlines()[0])
    assert row["input"] == TICKET["variables"] and row["meta"]["request_id"] == rid


def test_promote_rejects_pii_and_unreviewed(tmp_path: Path) -> None:
    src = tmp_path / "c.jsonl"
    src.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "id": "a",
                        "input": {"ticket": "call me 416-555-0199"},
                        "expected": {"category": "general"},
                    }
                ),
                json.dumps({"id": "b", "input": {"ticket": "hello"}, "expected": {}}),
            ]
        ),
        encoding="utf-8",
    )
    result = promote_candidates(src, tmp_path / "g.jsonl")
    assert result["added"] == []
    assert result["skipped"] == {
        "a": "contains personal data",
        "b": "no expected answer (not reviewed)",
    }


async def test_sampling_creates_candidates(gw: Gateway) -> None:
    gw.state.traces.sample_rate = 1.0
    r = await gw.client.post("/v1/chat", headers=gw.auth("support-app"), json=TICKET)
    await gw.state.usage.flush()
    listed = await gw.client.get("/v1/admin/candidates", headers=gw.auth("platform-admin"))
    assert any(
        c["request_id"] == r.json()["request_id"] and c["reason"] == "sampled"
        for c in listed.json()
    )
