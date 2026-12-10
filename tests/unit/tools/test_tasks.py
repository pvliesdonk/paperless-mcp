"""Tool-layer tests for list_tasks pagination."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp import Client, FastMCP

from paperless_mcp.models.common import Paginated
from paperless_mcp.models.task import Task, TaskType
from paperless_mcp.tools import tasks as tasks_mod
from paperless_mcp.tools._context import ToolContext


@pytest.fixture
def mock_client() -> Any:
    client = MagicMock()
    client.tasks.list = AsyncMock()
    client.tasks.get = AsyncMock()
    client.tasks.wait_for = AsyncMock()
    return client


def test_list_tasks_registered_with_pagination(mock_client: Any) -> None:
    mcp = FastMCP("test")
    ctx = ToolContext(client=mock_client, default_page_size=25, public_url="")
    tasks_mod.register(mcp, ctx)
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert "list_tasks" in tools
    schema = tools["list_tasks"].parameters
    assert "page" in schema["properties"]
    assert "page_size" in schema["properties"]
    assert "include_acknowledged" in schema["properties"]


@pytest.mark.asyncio
async def test_list_tasks_default_forwards_filter(mock_client: Any) -> None:
    mcp = FastMCP("test")
    ctx = ToolContext(client=mock_client, default_page_size=25, public_url="")
    tasks_mod.register(mcp, ctx)
    mock_client.tasks.list.return_value = Paginated[Task].model_validate(
        {"count": 0, "results": []}
    )

    async with Client(mcp) as c:
        await c.call_tool("list_tasks", {})

    mock_client.tasks.list.assert_awaited_once()
    kwargs = mock_client.tasks.list.await_args.kwargs
    assert kwargs["page"] == 1
    assert kwargs["page_size"] == 25
    assert kwargs.get("include_acknowledged") is False
    assert kwargs.get("acknowledged") is None
    assert kwargs.get("task_type") is None


@pytest.mark.asyncio
async def test_list_tasks_forwards_task_type(mock_client: Any) -> None:
    # The filter that makes bulk_edit_documents' queued rebuild observable.
    mcp = FastMCP("test")
    ctx = ToolContext(client=mock_client, default_page_size=25, public_url="")
    tasks_mod.register(mcp, ctx)
    mock_client.tasks.list.return_value = Paginated[Task].model_validate(
        {"count": 0, "results": []}
    )

    async with Client(mcp) as c:
        await c.call_tool("list_tasks", {"task_type": "bulk_update"})

    kwargs = mock_client.tasks.list.await_args.kwargs
    assert kwargs["task_type"] is TaskType.BULK_UPDATE


@pytest.mark.asyncio
async def test_list_tasks_exposes_task_type_choices(mock_client: Any) -> None:
    mcp = FastMCP("test")
    ctx = ToolContext(client=mock_client, default_page_size=25, public_url="")
    tasks_mod.register(mcp, ctx)
    async with Client(mcp) as c:
        tools = {t.name: t for t in await c.list_tools()}
    schema = tools["list_tasks"].input_schema
    assert "task_type" in schema["properties"]
    # Every upstream task type is offered, not just the one bulk edits queue.
    # The enum is inlined into the property's anyOf, beside the null variant.
    variants = schema["properties"]["task_type"]["anyOf"]
    enum_schema = next(variant for variant in variants if "enum" in variant)
    assert set(enum_schema["enum"]) == {member.value for member in TaskType}
    assert "/api/" not in enum_schema["description"]
    assert "docs/" not in enum_schema["description"]


@pytest.mark.asyncio
async def test_list_tasks_result_carries_task_name(mock_client: Any) -> None:
    # The kind of work arrives as `task_name` at payload version 9 — an
    # undeclared field kept by `extra="allow"`, which list_tasks' docstring
    # promises reaches the caller.  `type` is the trigger source instead.
    mcp = FastMCP("test")
    ctx = ToolContext(client=mock_client, default_page_size=25, public_url="")
    tasks_mod.register(mcp, ctx)
    mock_client.tasks.list.return_value = Paginated[Task].model_validate(
        {
            "count": 1,
            "results": [
                {
                    "id": 3950,
                    "task_id": "2cf8a2c0",
                    "task_name": "bulk_update",
                    "type": "auto_task",
                    "status": "SUCCESS",
                    "date_created": "2026-09-16T11:54:21.192534+02:00",
                    "acknowledged": False,
                }
            ],
        }
    )

    async with Client(mcp) as c:
        result = await c.call_tool("list_tasks", {"task_type": "bulk_update"})

    assert result.structured_content is not None
    task = result.structured_content["results"][0]
    assert task["task_name"] == "bulk_update"
    assert task["type"] == "auto_task"


@pytest.mark.asyncio
async def test_v10_task_details_reach_mcp(mock_client: Any) -> None:
    task = Task.model_validate(
        {
            "id": 1,
            "task_id": "task",
            "date_created": "2026-09-20T00:00:00Z",
            "task_type": "bulk_update",
            "trigger_source": "system",
            "status": "success",
            "result_data": {"document_ids": [1, 2]},
            "related_document_ids": [1, 2],
            "duration_seconds": 2.0,
        }
    )
    mock_client.tasks.list.return_value = Paginated[Task](count=1, results=[task])
    mock_client.tasks.get.return_value = task
    mock_client.tasks.wait_for.return_value = task
    mcp = FastMCP("test")
    tasks_mod.register(
        mcp, ToolContext(client=mock_client, default_page_size=25, public_url="")
    )
    async with Client(mcp) as client:
        for name, args in (
            ("list_tasks", {}),
            ("get_task", {"task_uuid": "task"}),
            ("wait_for_task", {"task_uuid": "task"}),
        ):
            result = await client.call_tool(name, args)
            payload = result.structured_content
            assert payload is not None
            if name == "list_tasks":
                payload = payload["results"][0]
            elif name == "get_task":
                payload = payload["result"]
            assert payload["result_data"] == {"document_ids": [1, 2]}
            assert payload["related_document_ids"] == [1, 2]
            assert payload["status"] == "SUCCESS"


@pytest.mark.asyncio
async def test_wait_for_task_deadline_tells_the_model_to_wait_again(
    mock_client: Any,
) -> None:
    """A task still running at the deadline is an INFO outcome, not a fault."""
    import logging

    from fastmcp.exceptions import ToolError

    mock_client.tasks.wait_for.side_effect = TimeoutError("still running")
    mock_client.tasks.get.return_value = MagicMock()
    mcp = FastMCP("test")
    tasks_mod.register(
        mcp, ToolContext(client=mock_client, default_page_size=25, public_url="")
    )
    with pytest.raises(ToolError) as excinfo:
        await mcp.call_tool("wait_for_task", {"task_uuid": "abc", "timeout_seconds": 5})
    assert "has not finished after 5 seconds" in str(excinfo.value)
    assert "get_task" in str(excinfo.value)
    assert excinfo.value.log_level == logging.INFO


@pytest.mark.asyncio
async def test_wait_for_task_names_an_unknown_task(mock_client: Any) -> None:
    """A task id Paperless never knew is reported as such, not as still running."""
    from fastmcp.exceptions import ToolError

    mock_client.tasks.wait_for.side_effect = TimeoutError("no such task")
    mock_client.tasks.get.return_value = None
    mcp = FastMCP("test")
    tasks_mod.register(
        mcp, ToolContext(client=mock_client, default_page_size=25, public_url="")
    )
    with pytest.raises(ToolError, match="has no task with id abc"):
        await mcp.call_tool("wait_for_task", {"task_uuid": "abc", "timeout_seconds": 1})


@pytest.mark.asyncio
async def test_wait_for_task_returns_a_task_that_finished_at_the_deadline(
    mock_client: Any,
) -> None:
    """The extra read after the timeout returns a task that just finished."""
    from paperless_mcp.models.task import TaskStatus

    finished = MagicMock(status=TaskStatus.SUCCESS)
    mock_client.tasks.wait_for.side_effect = TimeoutError("raced")
    mock_client.tasks.get.return_value = finished
    mcp = FastMCP("test")
    tasks_mod.register(
        mcp, ToolContext(client=mock_client, default_page_size=25, public_url="")
    )
    from fastmcp.tools import FunctionTool

    tool = await mcp.get_tool("wait_for_task")
    assert isinstance(tool, FunctionTool)
    assert await tool.fn(task_uuid="abc", timeout_seconds=1) is finished
