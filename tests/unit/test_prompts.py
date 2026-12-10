import json
from collections import Counter
from pathlib import Path

import pytest

from gateway.prompts.registry import PromptSpec, load_prompt_files, parse_ref, parse_version
from gateway.prompts.render import PromptRenderError, render_messages
from gateway.prompts.rollout import RolloutError, choose_version, validate_weights
from tests.conftest import Gateway

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("spec", "status", "examples"),
    load_prompt_files(ROOT / "prompts"),
    ids=lambda v: f"{v.name}@{v.version}" if isinstance(v, PromptSpec) else "",
)
def test_every_prompt_file_renders_its_examples(
    spec: PromptSpec, status: str, examples: list
) -> None:
    """CI check: every committed prompt version renders with its example variables."""
    assert status in {"draft", "active", "deprecated"}
    assert examples, f"{spec.name}@{spec.version} needs at least one example"
    for example in examples:
        msgs = render_messages(
            [m.model_dump() for m in spec.messages], spec.variables_schema, example["variables"]
        )
        assert all(m["content"].strip() for m in msgs)
        assert "{{" not in "".join(m["content"] for m in msgs)


def test_render_validates_variables() -> None:
    schema = {
        "type": "object",
        "required": ["ticket"],
        "properties": {"ticket": {"type": "string"}},
    }
    msgs = [{"role": "user", "content": "Ticket: {{ ticket }}"}]
    assert render_messages(msgs, schema, {"ticket": "x"})[0]["content"] == "Ticket: x"
    with pytest.raises(PromptRenderError, match="ticket"):
        render_messages(msgs, schema, {})
    with pytest.raises(PromptRenderError):
        render_messages(msgs, schema, {"ticket": 3})


def test_sandbox_blocks_python_internals() -> None:
    msgs = [{"role": "user", "content": "{{ ''.__class__.__mro__[1].__subclasses__() }}"}]
    with pytest.raises(PromptRenderError):
        render_messages(msgs, {"type": "object"}, {})


def test_undefined_variable_fails_loudly() -> None:
    with pytest.raises(PromptRenderError):
        render_messages([{"role": "user", "content": "{{ missing }}"}], {"type": "object"}, {})


def test_semver_and_refs() -> None:
    assert parse_version("1.10.0") == (1, 10, 0)
    for bad in ("1.0", "01.0.0", "1.0.0-beta", "v1.0.0"):
        with pytest.raises(ValueError):
            parse_version(bad)
    assert parse_ref("p@1.2.3") == ("p", "1.2.3") and parse_ref("p") == ("p", None)


def test_rollout_weights_are_respected_and_sticky() -> None:
    weights = {"1.0.0": 90, "1.1.0": 10}
    counts = Counter(choose_version("p", weights, f"user-{i}") for i in range(5000))
    assert 0.07 < counts["1.1.0"] / 5000 < 0.13
    assert all(
        choose_version("p", weights, "same") == choose_version("p", weights, "same")
        for _ in range(5)
    )
    with pytest.raises(RolloutError):
        validate_weights({"1.0.0": 50})


async def test_chat_with_prompt_reference(gw: Gateway) -> None:
    r = await gw.client.post(
        "/v1/chat",
        headers=gw.auth("support-app"),
        json={
            "prompt": "support-triage@1.1.0",
            "variables": {"ticket": "Someone stole my card and made unauthorized purchases."},
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["prompt"] == {"name": "support-triage", "version": "1.1.0"}
    out = json.loads(body["output"]["content"])
    assert out["category"] == "fraud_report" and out["priority"] == "high"


async def test_prompt_name_resolves_through_rollout(gw: Gateway) -> None:
    seen = set()
    for i in range(40):
        r = await gw.client.post(
            "/v1/chat",
            headers=gw.auth("support-app"),
            json={"prompt": "support-triage", "variables": {"ticket": "hello"}, "user": f"u{i}"},
        )
        seen.add(r.json()["prompt"]["version"])
    assert seen <= {"1.0.0", "1.1.0"} and "1.0.0" in seen


async def test_bad_variables_rejected(gw: Gateway) -> None:
    r = await gw.client.post(
        "/v1/chat",
        headers=gw.auth("support-app"),
        json={"prompt": "support-triage@1.0.0", "variables": {"oops": 1}},
    )
    assert r.status_code == 422 and r.json()["type"].endswith("prompt-variables-invalid")


async def test_draft_requires_eval_scope(gw: Gateway) -> None:
    body = {"prompt": "support-triage@1.2.0", "variables": {"ticket": "x"}}
    assert (
        await gw.client.post("/v1/chat", headers=gw.auth("public-demo"), json=body)
    ).status_code == 403
    assert (
        await gw.client.post("/v1/chat", headers=gw.auth("support-app"), json=body)
    ).status_code == 200


async def test_unknown_prompt(gw: Gateway) -> None:
    r = await gw.client.post(
        "/v1/chat", headers=gw.auth("support-app"), json={"prompt": "nope@1.0.0"}
    )
    assert r.status_code == 404


async def test_prompt_lifecycle_via_admin_api(gw: Gateway) -> None:
    admin = gw.auth("platform-admin")
    spec = {
        "name": "greeting",
        "version": "1.0.0",
        "author": "test",
        "messages": [{"role": "user", "content": "Say hi to {{ who }}"}],
        "variables_schema": {
            "type": "object",
            "required": ["who"],
            "properties": {"who": {"type": "string"}},
        },
    }
    created = await gw.client.post("/v1/admin/prompts", headers=admin, json=spec)
    assert created.status_code == 201 and created.json()["status"] == "draft"
    assert (await gw.client.post("/v1/admin/prompts", headers=admin, json=spec)).status_code == 409
    spec["change_note"] = "edited while draft"
    assert (
        await gw.client.put("/v1/admin/prompts/greeting/1.0.0", headers=admin, json=spec)
    ).status_code == 200
    preview = await gw.client.post(
        "/v1/admin/prompts/greeting/1.0.0/render", headers=admin, json={"variables": {"who": "Sam"}}
    )
    assert preview.json()["messages"][0]["content"] == "Say hi to Sam"
    assert (
        await gw.client.post("/v1/admin/prompts/greeting/1.0.0/activate", headers=admin)
    ).status_code == 200
    immutable = await gw.client.put("/v1/admin/prompts/greeting/1.0.0", headers=admin, json=spec)
    assert immutable.status_code == 409 and immutable.json()["type"].endswith("immutable-prompt")
    spec["version"] = "1.1.0"
    await gw.client.post("/v1/admin/prompts", headers=admin, json=spec)
    bad_rollout = await gw.client.put(
        "/v1/admin/prompts/greeting/rollout",
        headers=admin,
        json={"weights": {"1.0.0": 50, "1.1.0": 50}},
    )
    assert bad_rollout.status_code == 409, "draft versions cannot receive traffic"
    await gw.client.post("/v1/admin/prompts/greeting/1.1.0/activate", headers=admin)
    ok = await gw.client.put(
        "/v1/admin/prompts/greeting/rollout",
        headers=admin,
        json={"weights": {"1.0.0": 50, "1.1.0": 50}},
    )
    assert ok.status_code == 200
    in_use = await gw.client.post("/v1/admin/prompts/greeting/1.0.0/deprecate", headers=admin)
    assert in_use.status_code == 409
    await gw.client.put(
        "/v1/admin/prompts/greeting/rollout",
        headers=admin,
        json={"weights": {"1.0.0": 0, "1.1.0": 100}},
    )
    assert (
        await gw.client.post("/v1/admin/prompts/greeting/1.0.0/deprecate", headers=admin)
    ).status_code == 200
    r = await gw.client.post(
        "/v1/chat", headers=admin, json={"prompt": "greeting@1.0.0", "variables": {"who": "x"}}
    )
    assert any("deprecated" in w for w in r.json()["warnings"])
    audit = (await gw.client.get("/v1/admin/audit", headers=admin)).json()
    assert {"prompt.create", "prompt.active", "prompt.rollout", "prompt.deprecated"} <= {
        a["action"] for a in audit
    }


async def test_rollout_get_route_not_shadowed(gw: Gateway) -> None:
    r = await gw.client.get(
        "/v1/admin/prompts/support-triage/rollout", headers=gw.auth("platform-admin")
    )
    assert r.status_code == 200 and r.json()["weights"] == {"1.0.0": 90, "1.1.0": 10}
