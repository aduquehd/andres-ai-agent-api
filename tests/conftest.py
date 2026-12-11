import io
import json
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Self
from unittest.mock import AsyncMock, patch

import logfire
import pytest
from fastapi import FastAPI
from logfire.testing import TestExporter
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from pydantic_ai import models

from modules.utils.telemetry import configure_telemetry


os.environ.setdefault(
    "DB_CONNECTION_STRING",
    "postgresql+asyncpg://chat_user:password@localhost:5432/chat_agent_db",
)
os.environ.setdefault("FASTAPI_ADMIN_SECRET_KEY", "test-secret-key-32-chars-minimum")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("ADMIN_PASSWORD", "admin")

models.ALLOW_MODEL_REQUESTS = False

SYSTEM_PROMPT = "You are Andres. Answer questions about your career and hobbies."


@pytest.fixture
def system_prompt() -> Iterator[str]:
    with patch(
        "modules.agent.agent.get_agent_context",
        new_callable=AsyncMock,
        return_value=SYSTEM_PROMPT,
    ):
        yield SYSTEM_PROMPT


class SessionTracker:
    """A session factory that counts how many of its sessions are open.

    The sessions only support being used as a context manager; the code under
    test reaches the database through patched service functions.
    """

    def __init__(self) -> None:
        self.open = 0
        self.opened = 0

    def __call__(self) -> "TrackedSession":
        return TrackedSession(self)


class TrackedSession:
    def __init__(self, tracker: SessionTracker) -> None:
        self.tracker = tracker

    async def __aenter__(self) -> Self:
        self.tracker.open += 1
        self.tracker.opened += 1
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        self.tracker.open -= 1


@pytest.fixture
def session_tracker() -> SessionTracker:
    return SessionTracker()


@pytest.fixture
def kb_search() -> Iterator[AsyncMock]:
    with (
        patch("modules.agent.agent.embed_query", new_callable=AsyncMock, return_value=[0.1] * 8),
        patch(
            "modules.agent.agent.get_knowledge_base_embedding_list",
            new_callable=AsyncMock,
        ) as search,
    ):
        search.return_value = []
        yield search


@dataclass
class Telemetry:
    """What a Logfire instance set up like production's exported and printed."""

    logfire: logfire.Logfire
    exporter: TestExporter = field(default_factory=TestExporter)
    console: io.StringIO = field(default_factory=io.StringIO)

    def spans(self) -> list[dict]:
        """Every exported span, pending spans included, without the resource."""
        return [
            {
                "name": span.name,
                "attributes": dict(span.attributes or {}),
                "events": [(event.name, dict(event.attributes or {})) for event in span.events],
                "status": span.status.description,
            }
            for span in self.exporter.exported_spans
        ]

    def output(self) -> str:
        """The exported spans and the console output, as text."""
        return json.dumps(self.spans(), default=str) + "\n" + self.console.getvalue()


@pytest.fixture
def instrument() -> Callable[[FastAPI], Telemetry]:
    """Instrument an app with production's telemetry setup, capturing its output."""

    def instrument(app: FastAPI) -> Telemetry:
        exporter, console = TestExporter(), io.StringIO()
        instance = configure_telemetry(
            app,
            span_processors=[SimpleSpanProcessor(exporter)],
            local=True,
            send_to_logfire=False,
            console=logfire.ConsoleOptions(output=console, colors="never"),
        )
        return Telemetry(instance, exporter, console)

    return instrument
