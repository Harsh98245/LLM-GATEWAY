# llm-gateway-client

Typed sync and async Python client for the LLM gateway in this repository.

```python
from llm_gateway_client import GatewayClient

with GatewayClient(base_url="http://localhost:8000", api_key="lgw_...") as client:
    resp = client.chat(prompt="support-triage", variables={"ticket": "My card was declined."})
    print(resp.output.content, resp.usage.total_tokens, resp.cost.estimated_usd)
```

- Exchanges the API key for a short-lived JWT (`/v1/auth/token`) and refreshes it before expiry.
- Retries 429/502/503/504 and connection errors with exponential backoff and jitter, honouring `Retry-After`.
- Raises typed errors (`RateLimitError`, `AuthenticationError`, `GatewayError`) built from problem+json bodies.

See `CHANGELOG.md` for versions. The package follows semantic versioning.
