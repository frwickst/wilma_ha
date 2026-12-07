"""Tests for AI-powered homework extraction and homework summary sensor."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from wilhelmina import Message

from custom_components.wilma.const import (
    CONF_HOMEWORK_AI_LOOKBACK_DAYS,
    CONF_HOMEWORK_AI_TASK_ENTITY,
    DOMAIN,
    SERVICE_REFRESH_HOMEWORK,
    SERVICE_SET_HOMEWORK_STATUS,
)

from .conftest import iso_day, make_message, make_overview, wilma_time


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _register_fake_ai_task(
    hass: HomeAssistant,
    handler: Any,
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def _service(call: ServiceCall) -> ServiceResponse:
        calls.append(dict(call.data))
        return await handler(call.data)

    hass.services.async_register(
        "ai_task",
        "generate_data",
        _service,
        supports_response=SupportsResponse.ONLY,
    )
    return calls


async def test_homework_summary_fallback_without_ai(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    await _setup(hass, mock_config_entry)

    entities = er.async_get(hass)
    entity_id = entities.async_get_entity_id("sensor", DOMAIN, "test_345_homework_summary")
    assert entity_id is not None

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "2"
    assert state.attributes["ai_enabled"] is False
    assert state.attributes["ai_task_entity_id"] is None
    assert len(state.attributes["tasks"]) == 2
    assert state.attributes["tasks"][0]["source"] == "homework"
    assert state.attributes["tasks"][0]["task"] == "Page 20"


async def test_ai_homework_bootstrap_incremental_and_persistence(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    tomorrow = iso_day(1)
    in_three_days = iso_day(3)
    hw_key = f"50|2|{iso_day(-1)}"

    # Provide a message from 10 days ago (outside normal 7-day initial message lookback,
    # inside 14-day AI homework lookback) plus a recent message.
    messages = [
        make_message(20, "Music rehearsal", days_ago=1),
        make_message(10, "Reading assignment", days_ago=10, unread=False),
        make_message(5, "Very old note", days_ago=40, unread=False),
    ]
    mock_client.get_messages = AsyncMock(return_value=messages)

    async def fake_ai(data: dict[str, Any]) -> dict[str, Any]:
        assert data["entity_id"] == "ai_task.google_ai_task"
        if "merges_json" in (data.get("structure") or {}):
            return {"data": {"merges_json": "[]"}}
        instructions = data["instructions"]
        extracted: list[dict[str, Any]] = []
        if '"source_id": "20"' in instructions:
            extracted.append(
                {
                    "source_id": "20",
                    "due_date": tomorrow,
                    "subject": "Musik",
                    "task": "Öva på julsången",
                }
            )
        if '"source_id": "10"' in instructions:
            extracted.append(
                {
                    "source_id": "10",
                    "due_date": in_three_days,
                    "subject": "Svenska",
                    "task": "Läs sidorna 5–6",
                }
            )
        if f'"source_id": "{hw_key}"' in instructions:
            extracted.append(
                {
                    "source_id": hw_key,
                    "due_date": tomorrow,
                    "subject": "Matematik",
                    "task": "Gör sidan 20",
                }
            )
        if '"source_id": "30"' in instructions:
            extracted.append(
                {
                    "source_id": "30",
                    "due_date": in_three_days,
                    "subject": "Engelska",
                    "task": "Lär dig orden",
                }
            )
        return {"data": {"tasks_json": json.dumps(extracted)}}

    ai_calls = _register_fake_ai_task(hass, fake_ai)

    mock_config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Wilma (testuser)",
        data=dict(mock_config_entry.data),
        options={
            CONF_HOMEWORK_AI_TASK_ENTITY: "ai_task.google_ai_task",
            CONF_HOMEWORK_AI_LOOKBACK_DAYS: 14,
        },
        unique_id=mock_config_entry.unique_id,
        entry_id=mock_config_entry.entry_id,
    )
    await _setup(hass, mock_config_entry)

    # Bootstrap analyzed messages 20 and 10 (not 40-day-old message 5) + lesson-diary homework
    extract_calls = [c for c in ai_calls if "tasks_json" in (c.get("structure") or {})]
    dedup_calls = [c for c in ai_calls if "merges_json" in (c.get("structure") or {})]
    assert len(extract_calls) == 1
    assert len(dedup_calls) == 1
    assert '"source_id": "20"' in extract_calls[0]["instructions"]
    assert '"source_id": "10"' in extract_calls[0]["instructions"]
    assert '"source_id": "5"' not in extract_calls[0]["instructions"]

    entities = er.async_get(hass)
    entity_id = entities.async_get_entity_id("sensor", DOMAIN, "test_345_homework_summary")
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "3"
    assert state.attributes["ai_enabled"] is True
    assert state.attributes["ai_task_entity_id"] == "ai_task.google_ai_task"
    assert state.attributes["tomorrow_count"] == 2
    assert state.attributes["upcoming_count"] == 3
    tasks = state.attributes["tasks"]
    assert [t["task"] for t in tasks] == [
        "Gör sidan 20",
        "Öva på julsången",
        "Läs sidorna 5–6",
    ]
    assert tasks[1]["source"] == "message"
    assert tasks[1]["url"].endswith("/!12345/messages/20")
    assert "Tomorrow" in state.attributes["summary_markdown"]

    # Subsequent poll with no new messages or homework does NOT call AI again
    coordinator = mock_config_entry.runtime_data
    await coordinator.async_refresh()
    assert len(ai_calls) == 2

    # When a new message arrives, ONLY that new message is sent to AI (followed by dedup)
    messages.insert(0, make_message(30, "English words", days_ago=0))
    await coordinator.async_refresh()
    extract_calls = [c for c in ai_calls if "tasks_json" in (c.get("structure") or {})]
    assert len(extract_calls) == 2
    assert '"source_id": "30"' in extract_calls[1]["instructions"]
    assert '"source_id": "20"' not in extract_calls[1]["instructions"]

    state = hass.states.get(entity_id)
    assert state.state == "4"
    assert any(t["task"] == "Lär dig orden" for t in state.attributes["tasks"])

    # Reloading persists processed IDs and tasks without re-calling AI
    calls_before_reload = len(ai_calls)
    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert len(ai_calls) == calls_before_reload
    reloaded_state = hass.states.get(entity_id)
    assert reloaded_state.state == "4"

    # refresh_homework with reprocess_days re-analyzes recent window and returns summary
    result = await hass.services.async_call(
        DOMAIN,
        SERVICE_REFRESH_HOMEWORK,
        {"reprocess_days": 14},
        blocking=True,
        return_response=True,
    )
    extract_calls = [c for c in ai_calls if "tasks_json" in (c.get("structure") or {})]
    assert len(extract_calls) == 3
    assert result["ai_enabled"] is True
    assert result["upcoming_count"] == 4
    assert "Lär dig orden" in result["summary_markdown"]

    # Checking off a task hides it from counts/summary and persists across reload
    status_res = await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_HOMEWORK_STATUS,
        {"task_id": "message:20:0", "done": True},
        blocking=True,
        return_response=True,
    )
    assert status_res["done"] is True
    assert status_res["upcoming_count"] == 3
    assert "Öva på julsången" not in status_res["summary_markdown"]
    assert hass.states.get(entity_id).state == "3"

    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "3"
    done_flags = {
        t["id"]: t["done"] for t in hass.states.get(entity_id).attributes["tasks"]
    }
    assert done_flags["message:20:0"] is True

    # Restoring the task brings it back
    restored = await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_HOMEWORK_STATUS,
        {"task_id": "message:20:0", "done": False},
        blocking=True,
        return_response=True,
    )
    assert restored["done"] is False
    assert restored["upcoming_count"] == 4


async def test_ai_homework_skips_guardian_messages(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    parent_msg = Message.from_dict(
        {
            "Id": 77,
            "Subject": "Parent note",
            "TimeStamp": wilma_time(1),
            "Folder": "inbox",
            "SenderId": 99,
            "SenderType": 4,
            "Sender": "Parent Name (Anna Student, 3B)",
            "SenderGuardianName": "Parent Name",
        }
    )
    teacher_msg = make_message(78, "Teacher homework", days_ago=1)
    mock_client.get_messages = AsyncMock(return_value=[parent_msg, teacher_msg])

    async def fake_ai(data: dict[str, Any]) -> dict[str, Any]:
        return {"data": {"tasks_json": "[]"}}

    ai_calls = _register_fake_ai_task(hass, fake_ai)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Wilma (testuser)",
        data=dict(mock_config_entry.data),
        options={CONF_HOMEWORK_AI_TASK_ENTITY: "ai_task.google_ai_task"},
        unique_id=mock_config_entry.unique_id,
        entry_id=mock_config_entry.entry_id,
    )
    await _setup(hass, entry)

    assert len(ai_calls) == 1
    assert '"source_id": "78"' in ai_calls[0]["instructions"]
    assert '"source_id": "77"' not in ai_calls[0]["instructions"]


async def test_ai_homework_deduplication_merges_and_preserves_url_and_done(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    party_day = iso_day(2)
    hw_key = f"50|2|{iso_day(-1)}"
    messages = [make_message(55, "Julfest kl 18", days_ago=1)]
    mock_client.get_messages = AsyncMock(return_value=messages)

    async def fake_ai(data: dict[str, Any]) -> dict[str, Any]:
        if "merges_json" in (data.get("structure") or {}):
            return {
                "data": {
                    "merges_json": json.dumps(
                        [
                            {
                                "keep_id": f"homework:{hw_key}:0",
                                "drop_ids": ["message:55:0"],
                                "due_date": party_day,
                                "subject": "Julfest",
                                "task": "Julfest kl. 18.00, samling 17.50 i egen klass",
                            }
                        ]
                    )
                }
            }
        return {
            "data": {
                "tasks_json": json.dumps(
                    [
                        {
                            "source_id": "55",
                            "due_date": party_day,
                            "subject": "Julfest",
                            "task": "Julfest kl. 18.00",
                        },
                        {
                            "source_id": hw_key,
                            "due_date": party_day,
                            "subject": "Musik",
                            "task": "Julfest kl 18, samling 17.50",
                        },
                    ]
                )
            }
        }

    ai_calls = _register_fake_ai_task(hass, fake_ai)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Wilma (testuser)",
        data=dict(mock_config_entry.data),
        options={CONF_HOMEWORK_AI_TASK_ENTITY: "ai_task.google_ai_task"},
        unique_id=mock_config_entry.unique_id,
        entry_id=mock_config_entry.entry_id,
    )
    await _setup(hass, entry)

    assert len(ai_calls) == 2
    entities = er.async_get(hass)
    entity_id = entities.async_get_entity_id("sensor", DOMAIN, "test_345_homework_summary")
    state = hass.states.get(entity_id)
    assert state.state == "1"
    tasks = state.attributes["tasks"]
    assert len(tasks) == 1
    assert tasks[0]["task"] == "Julfest kl. 18.00, samling 17.50 i egen klass"
    # Kept the Wilma message URL from the dropped duplicate
    assert tasks[0]["url"].endswith("/!12345/messages/55")


async def test_ai_homework_zero_lookback_skips_historical_and_processes_new(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    tomorrow = iso_day(1)
    messages = [make_message(40, "Old homework", days_ago=2)]
    mock_client.get_messages = AsyncMock(return_value=messages)

    async def fake_ai(data: dict[str, Any]) -> dict[str, Any]:
        if "merges_json" in (data.get("structure") or {}):
            return {"data": {"merges_json": "[]"}}
        return {
            "data": {
                "tasks_json": json.dumps(
                    [
                        {
                            "source_id": "41",
                            "due_date": tomorrow,
                            "subject": "Matematik",
                            "task": "New task only",
                        }
                    ]
                )
            }
        }

    ai_calls = _register_fake_ai_task(hass, fake_ai)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Wilma (testuser)",
        data=dict(mock_config_entry.data),
        options={
            CONF_HOMEWORK_AI_TASK_ENTITY: "ai_task.google_ai_task",
            CONF_HOMEWORK_AI_LOOKBACK_DAYS: 0,
        },
        unique_id=mock_config_entry.unique_id,
        entry_id=mock_config_entry.entry_id,
    )
    await _setup(hass, entry)

    # Historical messages and homework were skipped (0 AI calls on bootstrap)
    assert len(ai_calls) == 0

    # A brand-new message arriving afterwards IS analyzed
    messages.insert(0, make_message(41, "Fresh homework", days_ago=0))
    await entry.runtime_data.async_refresh()
    assert len(ai_calls) == 1
    assert '"source_id": "41"' in ai_calls[0]["instructions"]
    assert '"source_id": "40"' not in ai_calls[0]["instructions"]

    entities = er.async_get(hass)
    entity_id = entities.async_get_entity_id("sensor", DOMAIN, "test_345_homework_summary")
    assert hass.states.get(entity_id).state == "1"


async def test_ai_homework_failure_records_partial_error_without_breaking_update(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    async def failing_ai(_data: dict[str, Any]) -> dict[str, Any]:
        raise HomeAssistantError("LLM quota exceeded")

    _register_fake_ai_task(hass, failing_ai)

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Wilma (testuser)",
        data=dict(mock_config_entry.data),
        options={CONF_HOMEWORK_AI_TASK_ENTITY: "ai_task.any_llm"},
        unique_id=mock_config_entry.unique_id,
        entry_id=mock_config_entry.entry_id,
    )
    mock_client.get_overview = AsyncMock(return_value=make_overview())
    await _setup(hass, entry)

    coordinator = entry.runtime_data
    assert any("AI homework extraction" in err for err in coordinator.partial_errors)
    # Normal Wilma sensors still work
    entities = er.async_get(hass)
    msg_entity = entities.async_get_entity_id("sensor", DOMAIN, "test_345_latest_message")
    assert hass.states.get(msg_entity).state == "Recent message"
