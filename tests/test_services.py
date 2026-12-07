"""Tests for Wilma message service actions."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from wilhelmina import AuthenticationError, Message, MessageFolder, WilmaError

from custom_components.wilma.const import (
    DOMAIN,
    SERVICE_GET_MESSAGE,
    SERVICE_LIST_MESSAGES,
)

from .conftest import STUDENT


def _dated_message(
    message_id: int,
    subject: str,
    timestamp: str,
    *,
    sender: str = "Grönholm Pia ( .G)",
    senders: list[dict[str, str]] | None = None,
    folder: str = "inbox",
    unread: bool = False,
    replies: int = 0,
    is_event: bool = False,
    content_html: str | None = None,
    reply_list: list[dict[str, object]] | None = None,
    recipients: list[str] | None = None,
) -> Message:
    data: dict[str, object] = {
        "Id": message_id,
        "Subject": subject,
        "TimeStamp": timestamp,
        "Folder": folder,
        "SenderId": 1,
        "SenderType": 1,
        "Sender": sender,
        "Replies": replies,
        "IsEvent": is_event,
    }
    if unread:
        data["Status"] = 1
    if senders is not None:
        data["Senders"] = senders
    if content_html is not None:
        data["ContentHtml"] = content_html
    if reply_list is not None:
        data["ReplyList"] = reply_list
    if recipients is not None:
        data["Recipients"] = recipients
    return Message.from_dict(data)


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_list_messages_filters_without_marking_read(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    await _setup(hass, mock_config_entry)
    mock_client.fetch_content.reset_mock()
    mock_client.get_message_content = AsyncMock()

    catalog = [
        _dated_message(
            105,
            "Julgåva",
            "2026-12-07 09:10",
            sender="Grönholm Pia ( .G)",
            unread=True,
            replies=2,
        ),
        _dated_message(
            104,
            "Samling inför julfesten",
            "2026-12-02 13:40",
            sender="Rancken Jenny (J.R)",
            senders=[{"Name": "Rancken Jenny (J.R)"}, {"Name": "Co-Teacher"}],
            unread=False,
            is_event=True,
        ),
        _dated_message(
            103,
            "Matematik läxa",
            "2026-12-02 08:15",
            sender="Lujan Rebecca (rluj)",
            unread=True,
        ),
        _dated_message(
            2,
            "Recent message",
            "2026-12-01 08:00",
            sender="Teacher 2",
            unread=False,
        ),
    ]

    async def list_side_effect(
        *,
        only_unread: bool = False,
        folder: MessageFolder = MessageFolder.INBOX,
        user_id: str | None = None,
    ) -> list[Message]:
        assert user_id == STUDENT.user_id
        if folder is MessageFolder.ARCHIVE:
            return [
                _dated_message(
                    50, "Archived note", "2026-09-01 10:00", folder="archive"
                )
            ]
        return [m for m in catalog if not only_unread or m.unread]

    mock_client.get_messages = AsyncMock(side_effect=list_side_effect)

    # Default inbox list for single student without specifying target
    result = await hass.services.async_call(
        DOMAIN,
        SERVICE_LIST_MESSAGES,
        {},
        blocking=True,
        return_response=True,
    )
    assert result["student_id"] == STUDENT.user_id
    assert result["folder"] == "inbox"
    assert result["total_count"] == 4
    assert result["returned_count"] == 4
    assert result["has_more"] is False
    # Message 2 was cached during initial setup
    cached_flags = {m["id"]: m["has_cached_content"] for m in result["messages"]}
    assert cached_flags[2] is True
    assert cached_flags[105] is False
    assert result["messages"][0]["url"].endswith("/!12345/messages/105")

    # Never marks messages as read
    mock_client.fetch_content.assert_not_awaited()
    mock_client.get_message_content.assert_not_awaited()

    # Exact day filter
    by_day = await hass.services.async_call(
        DOMAIN,
        SERVICE_LIST_MESSAGES,
        {"date": "2026-12-02"},
        blocking=True,
        return_response=True,
    )
    assert [m["id"] for m in by_day["messages"]] == [104, 103]

    # Date range filter (after + before)
    by_range = await hass.services.async_call(
        DOMAIN,
        SERVICE_LIST_MESSAGES,
        {"after": "2026-12-02 10:00", "before": "2026-12-07"},
        blocking=True,
        return_response=True,
    )
    assert [m["id"] for m in by_range["messages"]] == [105, 104]

    # Sender filter (matches main sender and secondary senders, case-insensitive)
    by_sender = await hass.services.async_call(
        DOMAIN,
        SERVICE_LIST_MESSAGES,
        {"sender": "co-teacher"},
        blocking=True,
        return_response=True,
    )
    assert [m["id"] for m in by_sender["messages"]] == [104]

    # Search filter matches subject, sender, and locally cached body text ("Content 2")
    by_cached_body = await hass.services.async_call(
        DOMAIN,
        SERVICE_LIST_MESSAGES,
        {"search": "content 2"},
        blocking=True,
        return_response=True,
    )
    assert [m["id"] for m in by_cached_body["messages"]] == [2]

    # Only unread + has_replies + is_event
    by_flags = await hass.services.async_call(
        DOMAIN,
        SERVICE_LIST_MESSAGES,
        {"only_unread": True, "has_replies": True},
        blocking=True,
        return_response=True,
    )
    assert [m["id"] for m in by_flags["messages"]] == [105]

    by_event = await hass.services.async_call(
        DOMAIN,
        SERVICE_LIST_MESSAGES,
        {"is_event": True},
        blocking=True,
        return_response=True,
    )
    assert [m["id"] for m in by_event["messages"]] == [104]

    # Pagination
    page1 = await hass.services.async_call(
        DOMAIN,
        SERVICE_LIST_MESSAGES,
        {"limit": 2, "offset": 0},
        blocking=True,
        return_response=True,
    )
    assert [m["id"] for m in page1["messages"]] == [105, 104]
    assert page1["total_count"] == 4
    assert page1["has_more"] is True

    page2 = await hass.services.async_call(
        DOMAIN,
        SERVICE_LIST_MESSAGES,
        {"limit": 2, "offset": 2},
        blocking=True,
        return_response=True,
    )
    assert [m["id"] for m in page2["messages"]] == [103, 2]
    assert page2["has_more"] is False

    # Archive folder
    archived = await hass.services.async_call(
        DOMAIN,
        SERVICE_LIST_MESSAGES,
        {"folder": "archive"},
        blocking=True,
        return_response=True,
    )
    assert archived["folder"] == "archive"
    assert [m["id"] for m in archived["messages"]] == [50]


async def test_get_message_uses_cache_and_fetches_uncached_with_replies(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    await _setup(hass, mock_config_entry)
    mock_client.get_message_content = AsyncMock(
        return_value=_dated_message(
            999,
            "Older message",
            "2026-10-15 11:30",
            sender="Grönholm Pia",
            content_html="<p>Bring <b>skates</b> tomorrow.</p>",
            recipients=["Parent A", "Parent B"],
            reply_list=[
                {
                    "Id": "r1",
                    "TimeStamp": "2026-10-15 12:00",
                    "Sender": "Parent A",
                    "ContentHtml": "<p>Thanks!</p>",
                }
            ],
        )
    )

    # Message 2 was fetched during setup, so it comes straight from cache
    cached = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_MESSAGE,
        {"message_id": 2},
        blocking=True,
        return_response=True,
    )
    assert cached["id"] == 2
    assert cached["from_cache"] is True
    assert cached["content_markdown"] == "Content 2"
    mock_client.get_message_content.assert_not_awaited()

    # Uncached message 999 fetches live from Wilma and converts replies to markdown
    fetched = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_MESSAGE,
        {"message_id": 999},
        blocking=True,
        return_response=True,
    )
    assert fetched["id"] == 999
    assert fetched["from_cache"] is False
    assert fetched["unread"] is False
    assert fetched["recipients"] == ["Parent A", "Parent B"]
    assert "skates" in fetched["content_markdown"]
    assert len(fetched["replies"]) == 1
    assert fetched["replies"][0]["sender"] == "Parent A"
    assert fetched["replies"][0]["content_markdown"] == "Thanks!"
    assert fetched["url"].endswith("/!12345/messages/999")
    mock_client.get_message_content.assert_awaited_once_with(
        999, user_id=STUDENT.user_id
    )

    # Second fetch for 999 comes from the on-demand cache without hitting Wilma
    cached_again = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_MESSAGE,
        {"message_id": 999},
        blocking=True,
        return_response=True,
    )
    assert cached_again["from_cache"] is True
    assert mock_client.get_message_content.await_count == 1

    # force_refresh bypasses the cache
    refreshed = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_MESSAGE,
        {"message_id": 999, "force_refresh": True},
        blocking=True,
        return_response=True,
    )
    assert refreshed["from_cache"] is False
    assert mock_client.get_message_content.await_count == 2


async def test_multi_student_resolution_and_errors(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_two_student_client: MagicMock,
) -> None:
    await _setup(hass, mock_config_entry)
    mock_two_student_client.get_messages.reset_mock()

    # Unspecified student fails when multiple students exist
    with pytest.raises(ServiceValidationError, match="Multiple Wilma students"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_LIST_MESSAGES,
            {},
            blocking=True,
            return_response=True,
        )

    # Resolve by student first name
    by_name = await hass.services.async_call(
        DOMAIN,
        SERVICE_LIST_MESSAGES,
        {"student": "Bo"},
        blocking=True,
        return_response=True,
    )
    assert by_name["student_id"] == "!67890"
    assert by_name["student_name"] == "Bo Student"

    # Resolve by device_id
    devices = dr.async_get(hass)
    anna_device = devices.async_get_device_by_identifier((DOMAIN, "test_345"), "test")
    by_device = await hass.services.async_call(
        DOMAIN,
        SERVICE_LIST_MESSAGES,
        {"device_id": anna_device.id},
        blocking=True,
        return_response=True,
    )
    assert by_device["student_id"] == "!12345"

    # Resolve by entity_id
    entities = er.async_get(hass)
    bo_entity = entities.async_get_entity_id("sensor", DOMAIN, "test_678_latest_message")
    by_entity = await hass.services.async_call(
        DOMAIN,
        SERVICE_LIST_MESSAGES,
        {"entity_id": bo_entity},
        blocking=True,
        return_response=True,
    )
    assert by_entity["student_id"] == "!67890"

    # Unknown student / entity / device
    with pytest.raises(ServiceValidationError, match="Unknown student"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_LIST_MESSAGES,
            {"student": "Nobody"},
            blocking=True,
            return_response=True,
        )

    with pytest.raises(ServiceValidationError, match="not a Wilma entity"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_LIST_MESSAGES,
            {"entity_id": "sensor.other"},
            blocking=True,
            return_response=True,
        )


async def test_service_wraps_wilma_errors_and_closes_on_auth_error(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: MagicMock,
) -> None:
    await _setup(hass, mock_config_entry)
    mock_client.get_messages = AsyncMock(side_effect=WilmaError("temporary error"))

    with pytest.raises(HomeAssistantError, match="temporary error"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_LIST_MESSAGES,
            {},
            blocking=True,
            return_response=True,
        )

    mock_client.get_message_content = AsyncMock(
        side_effect=AuthenticationError("session expired")
    )
    with pytest.raises(HomeAssistantError, match="session expired"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_MESSAGE,
            {"message_id": 777},
            blocking=True,
            return_response=True,
        )
    mock_client.close.assert_awaited()
