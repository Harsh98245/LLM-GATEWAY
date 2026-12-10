import time

import jwt

from gateway.core.keys import (
    decode_jwt,
    generate_api_key,
    hash_api_key,
    issue_jwt,
    key_prefix,
    verify_api_key,
)
from tests.conftest import TEST_KEYS, Gateway


def test_generated_key_format_and_hash() -> None:
    key, prefix = generate_api_key()
    assert key.startswith(prefix + "_")
    assert key_prefix(key) == prefix
    assert verify_api_key(key, hash_api_key(key))
    assert not verify_api_key(key + "x", hash_api_key(key))


def test_malformed_key_has_no_prefix() -> None:
    assert key_prefix("sk-not-ours") is None
    assert key_prefix("lgw_XYZ_short") is None


def test_jwt_roundtrip_and_audience() -> None:
    token, ttl = issue_jwt(
        secret="s" * 40,
        issuer="i",
        audience="a",
        ttl_seconds=60,
        team_id="t",
        team_name="n",
        scopes=["chat"],
        kid="lgw_00000001",
    )
    claims = decode_jwt(token, secret="s" * 40, issuer="i", audience="a")
    assert claims["scope"] == "chat" and ttl == 60
    try:
        decode_jwt(token, secret="s" * 40, issuer="i", audience="other")
    except jwt.InvalidAudienceError:
        pass
    else:
        raise AssertionError("audience not checked")


async def test_missing_credentials_is_problem_json(gw: Gateway) -> None:
    r = await gw.client.get("/v1/models")
    assert r.status_code == 401
    assert r.headers["content-type"].startswith("application/problem+json")
    body = r.json()
    assert body["type"] == "urn:llm-gateway:problem:unauthorized"
    assert body["request_id"] == r.headers["x-request-id"]


async def test_api_key_lists_only_allowed_models(gw: Gateway) -> None:
    r = await gw.client.get("/v1/models", headers=gw.auth("public-demo"))
    assert r.status_code == 200
    ids = {m["id"] for m in r.json()["data"]}
    assert ids == {"chat-default", "chat-fast", "embed-default"}
    assert r.json()["pricing_verified"] is False


async def test_token_exchange_and_scope_narrowing(gw: Gateway) -> None:
    key = TEST_KEYS["support-app"]
    r = await gw.client.post(
        "/v1/auth/token",
        json={"client_id": key[:12], "client_secret": key, "scope": "chat"},
    )
    assert r.status_code == 200, r.text
    token = r.json()["access_token"]
    assert r.json()["scope"] == "chat"
    ok = await gw.client.get("/v1/models", headers={"Authorization": f"Bearer {token}"})
    assert ok.status_code == 200


async def test_token_cannot_request_scope_key_lacks(gw: Gateway) -> None:
    key = TEST_KEYS["support-app"]
    r = await gw.client.post(
        "/v1/auth/token", json={"client_id": key[:12], "client_secret": key, "scope": "admin"}
    )
    assert r.status_code == 403


async def test_wrong_secret_rejected(gw: Gateway) -> None:
    key = TEST_KEYS["support-app"]
    bad = key[:-4] + "zzzz"
    r = await gw.client.post("/v1/auth/token", json={"client_id": key[:12], "client_secret": bad})
    assert r.status_code == 401


async def test_expired_jwt_rejected(gw: Gateway) -> None:
    team = await gw.client.get("/v1/admin/teams", headers=gw.auth("platform-admin"))
    support_id = next(t["id"] for t in team.json() if t["name"] == "support-app")
    now = int(time.time())
    token = jwt.encode(
        {
            "iss": "llm-gateway",
            "aud": "llm-gateway-api",
            "sub": support_id,
            "scope": "chat",
            "kid": "lgw_00000002",
            "iat": now - 100,
            "exp": now - 10,
        },
        gw.state.settings.jwt_secret.get_secret_value(),
        algorithm="HS256",
    )
    r = await gw.client.get("/v1/models", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401
    assert r.json()["detail"] == "token expired"


async def test_non_admin_cannot_use_admin_routes(gw: Gateway) -> None:
    r = await gw.client.get("/v1/admin/teams", headers=gw.auth("support-app"))
    assert r.status_code == 403
    assert r.json()["type"].endswith("insufficient-scope")


async def test_admin_key_lifecycle(gw: Gateway) -> None:
    admin = gw.auth("platform-admin")
    created = await gw.client.post(
        "/v1/admin/teams",
        headers=admin,
        json={"name": "analytics", "scopes": ["chat"], "allowed_aliases": ["chat-default"]},
    )
    assert created.status_code == 201, created.text
    team_id = created.json()["id"]
    k = await gw.client.post(f"/v1/admin/teams/{team_id}/keys", headers=admin, json={"name": "ci"})
    assert k.status_code == 201
    new_key = k.json()["api_key"]
    assert (
        await gw.client.get("/v1/models", headers={"Authorization": f"Bearer {new_key}"})
    ).status_code == 200

    rotated = await gw.client.post(
        f"/v1/admin/keys/{k.json()['id']}/rotate", headers=admin, json={"grace_hours": 0}
    )
    assert rotated.status_code == 201
    assert rotated.json()["rotated_from"] == k.json()["id"]
    old = await gw.client.get("/v1/models", headers={"Authorization": f"Bearer {new_key}"})
    assert old.status_code == 401, "old key must expire after a zero-hour grace period"

    newer = rotated.json()["api_key"]
    revoke = await gw.client.post(f"/v1/admin/keys/{rotated.json()['id']}/revoke", headers=admin)
    assert revoke.status_code == 200
    r = await gw.client.get("/v1/models", headers={"Authorization": f"Bearer {newer}"})
    assert r.status_code == 401

    listed = await gw.client.get(f"/v1/admin/teams/{team_id}/keys", headers=admin)
    assert all("api_key" not in item for item in listed.json())
    audit = await gw.client.get("/v1/admin/audit", headers=admin)
    actions = [a["action"] for a in audit.json()]
    assert {"team.create", "key.create", "key.rotate", "key.revoke"} <= set(actions)


async def test_key_scopes_must_be_subset_of_team(gw: Gateway) -> None:
    admin = gw.auth("platform-admin")
    teams = (await gw.client.get("/v1/admin/teams", headers=admin)).json()
    demo = next(t for t in teams if t["name"] == "public-demo")
    r = await gw.client.post(
        f"/v1/admin/teams/{demo['id']}/keys", headers=admin, json={"scopes": ["admin"]}
    )
    assert r.status_code == 422


async def test_body_size_limit(gw: Gateway) -> None:
    big = "x" * (gw.state.settings.max_request_bytes + 10)
    r = await gw.client.post(
        "/v1/auth/token", content=big, headers={"content-type": "application/json"}
    )
    assert r.status_code == 413
    assert r.headers["content-type"].startswith("application/problem+json")


async def test_client_request_id_is_echoed(gw: Gateway) -> None:
    r = await gw.client.get("/healthz", headers={"X-Request-ID": "client-supplied-123"})
    assert r.headers["x-request-id"] == "client-supplied-123"


async def test_readyz(gw: Gateway) -> None:
    r = await gw.client.get("/readyz")
    assert r.status_code == 200 and r.json()["database"] is True
