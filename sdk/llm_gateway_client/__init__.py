"""Typed Python client for the LLM gateway."""

from ._core import RetryConfig
from .async_client import AsyncGatewayClient
from .client import GatewayClient
from .errors import (
    AuthenticationError,
    ConnectionFailedError,
    GatewayError,
    InvalidRequestError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    UpstreamError,
)
from .models import (
    ChatResponse,
    Cost,
    EmbeddingsResponse,
    FeedbackResponse,
    GuardrailDecision,
    StreamEvent,
    Usage,
)

__version__ = "0.1.0"

__all__ = [
    "AsyncGatewayClient",
    "AuthenticationError",
    "ChatResponse",
    "ConnectionFailedError",
    "Cost",
    "EmbeddingsResponse",
    "FeedbackResponse",
    "GatewayClient",
    "GatewayError",
    "GuardrailDecision",
    "InvalidRequestError",
    "NotFoundError",
    "PermissionDeniedError",
    "RateLimitError",
    "RetryConfig",
    "StreamEvent",
    "UpstreamError",
    "Usage",
    "__version__",
]
