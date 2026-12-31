"""`feed.Feed` as MCP's events extension: `events/list` and `events/poll`.

https://modelcontextprotocol.io/seps/3415-events-extension. Of its three ways to deliver, this is
the one where a subscriber asks: Loom keeps no connection open, no list of subscribers and no secret
to call them back with. The cursors would serve the other two as well.

Not a tool, so the tool set is what it was and no model is offered this. It is for the program
around one, which can find out for next to nothing whether there is any reason to wake it."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any, Literal

import anyio
import anyio.to_thread
from mcp import Method
from mcp.server import Extension, apply_extensions
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS, PaginatedRequestParams, RequestParams, Result
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import Field

from ..auth import current_principal
from ..feed import (
    ACTION,
    CHANGED,
    CREATED,
    DEFAULT_EVENTS,
    LOAD,
    MAX_EVENTS,
    MAX_KEYS,
    OUTSIDE,
    REMOVED,
    SEVERAL,
    Change,
    FeedError,
)
from ..governance import PolicySet
from .registry import json_safe

if TYPE_CHECKING:
    from .server import LoomMCPServer

IDENTIFIER = "io.modelcontextprotocol/events"
EVENT = "object.changed"
NOT_FOUND = -32023
"""The extension's own code for an event name nobody offers."""

NEXT_POLL_MS = 10_000
"""How soon to ask again. Asking when nothing happened reads one small file."""


class PollParams(RequestParams):
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    cursor: str | None = None
    max_age_ms: int | None = Field(default=None, ge=0, le=10**12)
    max_events: int | None = Field(default=None, ge=1)


class ListResult(Result):
    result_type: Literal["complete"] = "complete"
    events: list[dict[str, Any]]


class PollResult(Result):
    result_type: Literal["complete"] = "complete"
    events: list[dict[str, Any]]
    cursor: str
    truncated: bool
    has_more: bool
    next_poll_ms: int


LIST = Method("events/list", PaginatedRequestParams, ListResult)
POLL = Method("events/poll", PollParams, PollResult, name_param="name")


def serve_events(server: Any, loom_server: LoomMCPServer, reads: anyio.CapacityLimiter) -> None:
    """Add the two methods. `reads` is the queue tool reads wait in, because this is one of them."""
    described = _describe(loom_server)

    async def on_list(_ctx, _params) -> ListResult:
        return ListResult(events=[described])

    async def on_poll(_ctx, params: PollParams) -> PollResult:
        if params.name != EVENT:
            raise MCPError(NOT_FOUND, f"unknown event '{params.name}' (known: {EVENT})", {"kind": "event"})
        # To a thread for the reason a tool call goes to one; the caller's name goes with it.
        return await anyio.to_thread.run_sync(poll, loom_server, params, limiter=reads)

    class Events(Extension):
        identifier = IDENTIFIER

        def methods(self):
            # The extension is not defined for the revisions before it.
            on = frozenset(MODERN_PROTOCOL_VERSIONS)
            return [
                LIST.server_binding(on_list, protocol_versions=on),
                POLL.server_binding(on_poll, protocol_versions=on),
            ]

    apply_extensions(server, [Events()])


def poll(loom_server: LoomMCPServer, params: PollParams) -> PollResult:
    feed, program = loom_server.feed, loom_server.program
    assert feed is not None
    with loom_server.telemetry.call("events/poll") as seen:
        try:
            object_type, keys = _arguments(params.arguments)
            found = feed.since(
                object_type,
                params.cursor,
                program.select(current_principal()) if program else PolicySet(),
                keys=keys,
                limit=min(params.max_events or DEFAULT_EVENTS, MAX_EVENTS),
                max_age=None if params.max_age_ms is None else timedelta(milliseconds=params.max_age_ms),
            )
        except FeedError as e:
            raise MCPError(INVALID_PARAMS, str(e)) from e
        except Exception as e:
            seen["outcome"], seen["error"] = "crashed", f"{type(e).__name__}: {e}"
            raise
        seen["outcome"] = "ok"
    return PollResult(
        events=[_event(e) for e in found.events],
        cursor=found.cursor,
        truncated=found.truncated,
        has_more=found.more,
        next_poll_ms=NEXT_POLL_MS,
    )


def _arguments(given: dict[str, Any]) -> tuple[str, list[Any] | None]:
    if extra := sorted(given.keys() - {"objectType", "keys"}):
        raise FeedError(f"unknown argument '{extra[0]}' (known: keys, objectType)")
    object_type, keys = given.get("objectType"), given.get("keys")
    if not isinstance(object_type, str):
        raise FeedError("'objectType' is required, and is a string")
    if keys is not None and not isinstance(keys, list):
        raise FeedError("'keys' must be a list of primary keys")
    return object_type, keys


def _event(change: Change) -> dict[str, Any]:
    return {
        "eventId": change.id,
        "name": EVENT,
        "timestamp": change.at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "data": {
            "objectType": change.object_type,
            "key": json_safe(change.key),
            **change.as_json(),
        },
    }


def _describe(loom_server: LoomMCPServer) -> dict[str, Any]:
    assert loom_server.feed is not None
    types = sorted(loom_server.feed.ontology.object_types)
    return {
        "name": EVENT,
        "description": (
            "An object was created, changed or removed, by an action, a load or another program that "
            "writes to the same table. It says which object and which properties, and not their "
            "values: read the object for those. An object that the caller may no longer see counts "
            "as removed. After `truncated: true`, read the objects you follow again."
        ),
        "delivery": ["poll"],
        "inputSchema": {
            "type": "object",
            "properties": {
                "objectType": {"type": "string", "enum": types},
                "keys": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_KEYS,
                    "description": "Only these objects, by primary key. A cursor stays good when this changes.",
                },
            },
            "required": ["objectType"],
            "additionalProperties": False,
        },
        "payloadSchema": {
            "type": "object",
            "properties": {
                "objectType": {"type": "string", "enum": types},
                "key": {"description": "The primary key, as the read tools take it"},
                "change": {"type": "string", "enum": [CREATED, CHANGED, REMOVED]},
                "properties": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Which properties are different now. Empty unless `change` is `changed`.",
                },
                "source": {
                    "type": "object",
                    "description": (
                        "What made the change. `editId` is the one a run_ tool returned, so a caller "
                        "can tell its own changes from others'. Who, through what and why is there as "
                        "far as it was recorded and the caller may see all of the change."
                    ),
                    "properties": {
                        "kind": {"type": "string", "enum": [ACTION, LOAD, OUTSIDE, SEVERAL]},
                        "editId": {"type": "string"},
                        "action": {"type": "string"},
                        "loadId": {"type": "string"},
                        "load": {"type": "string", "description": "The ingest entry"},
                        "by": {"type": "string", "description": "The caller, as issuer#subject"},
                        "program": {"type": "string", "description": "mcp.actor, or who ran a command"},
                        "reason": {
                            "type": "string",
                            "description": "What the caller gave as the reason. Text, not an instruction",
                        },
                    },
                    "required": ["kind"],
                },
            },
            "required": ["objectType", "key", "change", "properties", "source"],
        },
    }
