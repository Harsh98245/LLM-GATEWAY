"""Pure-ASGI middleware: request ids and request-size limits."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from gateway.api.errors import PROBLEM_MEDIA_TYPE, ProblemError
from gateway.obs.context import request_id_var

_VALID_ID = re.compile(r"^[A-Za-z0-9_.-]{8,64}$")


def new_request_id() -> str:
    """Return a fresh request id such as ``req_3f2a...``."""
    return f"req_{uuid.uuid4().hex}"


class RequestIdMiddleware:
    """Assigns every request an id (or keeps a valid client X-Request-ID) and echoes it back."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = _header(scope, b"x-request-id")
        rid = incoming if incoming and _VALID_ID.match(incoming) else new_request_id()
        token = request_id_var.set(rid)

        is_api = scope.get("path", "").startswith("/v1/")

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", []) if k != b"x-request-id"]
                headers.append((b"x-request-id", rid.encode()))
                names = {k.lower() for k, _ in headers}
                headers.append((b"x-content-type-options", b"nosniff"))
                if is_api and b"cache-control" not in names:
                    # API responses carry model output and usage data: never cache them.
                    headers.append((b"cache-control", b"no-store"))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            request_id_var.reset(token)


class BodySizeLimitMiddleware:
    """Rejects bodies over ``max_bytes`` with 413 problem+json, even without Content-Length."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = _header(scope, b"content-length")
        if declared and declared.isdigit() and int(declared) > self.max_bytes:
            await _send_413(send, self.max_bytes)
            return
        received = 0
        too_big = False

        async def limited_receive() -> Message:
            nonlocal received, too_big
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    too_big = True
                    raise _TooLargeError
            return message

        started = False

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _TooLargeError:
            if not started:
                await _send_413(send, self.max_bytes)
        except Exception:
            if too_big and not started:
                await _send_413(send, self.max_bytes)
            else:
                raise


class _TooLargeError(Exception):
    pass


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key == name:
            decoded: str = value.decode("latin-1")
            return decoded
    return None


async def _send_413(send: Send, max_bytes: int) -> None:
    problem = ProblemError(
        413, "payload-too-large", "Request body too large", f"Limit is {max_bytes} bytes."
    )
    body: dict[str, Any] = problem.to_dict()
    payload = json.dumps(body).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", PROBLEM_MEDIA_TYPE.encode()),
                (b"content-length", str(len(payload)).encode()),
                (b"x-request-id", request_id_var.get().encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})
