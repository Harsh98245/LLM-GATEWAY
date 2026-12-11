"""Property-based contract tests: generate requests from the OpenAPI schema and check that
every response matches the documented schema and that no request causes a 5xx.

Run: make test-contract   (in-process gateway, fake providers, no network)
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest
import schemathesis
from hypothesis import HealthCheck, settings
from schemathesis.checks import response_schema_conformance, status_code_conformance

from gateway.main import create_app
from tests.conftest import TEST_KEYS, make_settings

pytestmark = pytest.mark.contract

_tmp = Path(tempfile.mkdtemp(prefix="contract-"))
APP = create_app(make_settings(_tmp, max_messages=8))
_lifespan = APP.router.lifespan_context(APP)
asyncio.run(_lifespan.__aenter__())  # tables + seed; the app object is reused by every case

schema = schemathesis.openapi.from_asgi("/openapi.json", APP)
AUTH = {"Authorization": f"Bearer {TEST_KEYS['platform-admin']}"}
# Admin write routes would mutate keys/teams under random input; they are covered by unit
# tests. The contract run focuses on the public API surface.
PUBLIC = schema.include(
    path_regex=r"^/v1/(chat|embeddings|models|usage|completions|feedback|auth/token)$"
)


def no_unhandled_error(ctx, response, case):  # type: ignore[no-untyped-def]
    """Fail on 500 (an unhandled exception). 502/503 are documented upstream outcomes, e.g.
    ``output-invalid`` when a requested JSON schema is not met by the (fake) model."""
    if response.status_code == 500:
        raise AssertionError(f"unhandled server error: {response.text[:300]}")
    return True


@PUBLIC.parametrize()
@settings(max_examples=60, deadline=None, suppress_health_check=list(HealthCheck))
def test_public_api_contract(case: schemathesis.Case) -> None:
    """No 5xx for any generated input, and every response matches the documented schema.

    (negative_data_rejection is not used: the test always injects a valid Authorization
    header, which defeats schemathesis's header-removal mutations and gives false alarms.)
    """
    response = case.call(headers=AUTH)
    case.validate_response(
        response,
        checks=[
            no_unhandled_error,
            status_code_conformance,
            response_schema_conformance,
        ],
    )
