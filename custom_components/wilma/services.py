"""Service actions for the Wilma integration."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import probatio as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from wilhelmina import MessageFolder, WilmaError

from .const import (
    DEFAULT_MESSAGE_LIST_LIMIT,
    DOMAIN,
    MAX_MESSAGE_LIST_LIMIT,
    SERVICE_GET_MESSAGE,
    SERVICE_LIST_MESSAGES,
    SERVICE_REFRESH_HOMEWORK,
    SERVICE_SET_HOMEWORK_STATUS,
)
from .coordinator import StudentData, WilmaConfigEntry, WilmaCoordinator
from .entity import student_key

ATTR_ENTITY_ID = "entity_id"
ATTR_DEVICE_ID = "device_id"
ATTR_STUDENT = "student"
ATTR_FOLDER = "folder"
ATTR_ONLY_UNREAD = "only_unread"
ATTR_DATE = "date"
ATTR_AFTER = "after"
ATTR_BEFORE = "before"
ATTR_SENDER = "sender"
ATTR_SEARCH = "search"
ATTR_HAS_REPLIES = "has_replies"
ATTR_IS_EVENT = "is_event"
ATTR_LIMIT = "limit"
ATTR_OFFSET = "offset"
ATTR_MESSAGE_ID = "message_id"
ATTR_FORCE_REFRESH = "force_refresh"
ATTR_REPROCESS_DAYS = "reprocess_days"
ATTR_TASK_ID = "task_id"
ATTR_DONE = "done"

VALID_FOLDERS = tuple(folder.value for folder in MessageFolder)


def _parse_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return date.fromisoformat(text)
        except ValueError as err:
            raise vol.Invalid(
                f"Invalid date '{value}'. Expected YYYY-MM-DD."
            ) from err
    raise vol.Invalid(f"Invalid date '{value}'. Expected YYYY-MM-DD.")


def _parse_date_or_datetime(value: Any) -> datetime | date:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return date.fromisoformat(text)
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(text)
        except ValueError as err:
            raise vol.Invalid(
                f"Invalid date or datetime '{value}'. Expected ISO 8601 format."
            ) from err
    raise vol.Invalid(f"Invalid date or datetime '{value}'. Expected ISO 8601 format.")


LIST_MESSAGES_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTITY_ID): cv.string,
        vol.Optional(ATTR_DEVICE_ID): cv.string,
        vol.Optional(ATTR_STUDENT): cv.string,
        vol.Optional(ATTR_FOLDER, default=MessageFolder.INBOX.value): vol.In(
            VALID_FOLDERS
        ),
        vol.Optional(ATTR_ONLY_UNREAD, default=False): cv.boolean,
        vol.Optional(ATTR_DATE): _parse_date,
        vol.Optional(ATTR_AFTER): _parse_date_or_datetime,
        vol.Optional(ATTR_BEFORE): _parse_date_or_datetime,
        vol.Optional(ATTR_SENDER): cv.string,
        vol.Optional(ATTR_SEARCH): cv.string,
        vol.Optional(ATTR_HAS_REPLIES): cv.boolean,
        vol.Optional(ATTR_IS_EVENT): cv.boolean,
        vol.Optional(ATTR_LIMIT, default=DEFAULT_MESSAGE_LIST_LIMIT): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=MAX_MESSAGE_LIST_LIMIT)
        ),
        vol.Optional(ATTR_OFFSET, default=0): vol.All(
            vol.Coerce(int), vol.Range(min=0)
        ),
    }
)

GET_MESSAGE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTITY_ID): cv.string,
        vol.Optional(ATTR_DEVICE_ID): cv.string,
        vol.Optional(ATTR_STUDENT): cv.string,
        vol.Required(ATTR_MESSAGE_ID): vol.All(vol.Coerce(int), vol.Range(min=1)),
        vol.Optional(ATTR_FORCE_REFRESH, default=False): cv.boolean,
    }
)

REFRESH_HOMEWORK_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTITY_ID): cv.string,
        vol.Optional(ATTR_DEVICE_ID): cv.string,
        vol.Optional(ATTR_STUDENT): cv.string,
        vol.Optional(ATTR_REPROCESS_DAYS): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=60)
        ),
    }
)

SET_HOMEWORK_STATUS_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTITY_ID): cv.string,
        vol.Optional(ATTR_DEVICE_ID): cv.string,
        vol.Optional(ATTR_STUDENT): cv.string,
        vol.Required(ATTR_TASK_ID): cv.string,
        vol.Optional(ATTR_DONE, default=True): cv.boolean,
    }
)


def _loaded_entries(hass: HomeAssistant) -> list[WilmaConfigEntry]:
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
        and isinstance(getattr(entry, "runtime_data", None), WilmaCoordinator)
    ]


def _all_students(
    entries: list[WilmaConfigEntry],
) -> list[tuple[WilmaConfigEntry, WilmaCoordinator, StudentData]]:
    students: list[tuple[WilmaConfigEntry, WilmaCoordinator, StudentData]] = []
    for entry in entries:
        coordinator: WilmaCoordinator = entry.runtime_data
        if coordinator.data is None:
            continue
        for student in coordinator.data.students.values():
            students.append((entry, coordinator, student))
    return students


def _resolve_by_device(
    hass: HomeAssistant,
    entries: list[WilmaConfigEntry],
    device_id: str,
) -> tuple[WilmaCoordinator, StudentData]:
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        raise ServiceValidationError(f"Unknown device_id: {device_id}")

    by_entry = {entry.entry_id: entry for entry in entries}
    for domain, identifier in device.identifiers:
        if domain != DOMAIN:
            continue
        # Student device identifier: "{entry_id}_{student_key}"
        for entry_id, entry in by_entry.items():
            coordinator: WilmaCoordinator = entry.runtime_data
            if coordinator.data is None:
                continue
            for student in coordinator.data.students.values():
                if identifier == f"{entry_id}_{student_key(student)}":
                    return coordinator, student
            # Account device identifier: "{entry_id}" (allowed if single student)
            if identifier == entry_id:
                entry_students = list(coordinator.data.students.values())
                if len(entry_students) == 1:
                    return coordinator, entry_students[0]
                names = ", ".join(s.name for s in entry_students)
                raise ServiceValidationError(
                    f"Account device '{device_id}' has multiple students ({names}); "
                    "specify a student device, entity_id, or student name."
                )

    raise ServiceValidationError(
        f"Device '{device_id}' does not belong to a loaded Wilma student."
    )


def _resolve_by_entity(
    hass: HomeAssistant,
    entries: list[WilmaConfigEntry],
    entity_id: str,
) -> tuple[WilmaCoordinator, StudentData]:
    entity = er.async_get(hass).async_get(entity_id)
    if entity is None or entity.platform != DOMAIN:
        raise ServiceValidationError(f"Entity '{entity_id}' is not a Wilma entity.")
    if entity.device_id:
        return _resolve_by_device(hass, entries, entity.device_id)
    raise ServiceValidationError(
        f"Wilma entity '{entity_id}' is not linked to a student device."
    )


def _resolve_by_student_query(
    students: list[tuple[WilmaConfigEntry, WilmaCoordinator, StudentData]],
    query: str,
) -> tuple[WilmaCoordinator, StudentData]:
    needle = query.strip().casefold()
    if not needle:
        raise ServiceValidationError("Student selector cannot be empty.")

    exact: list[tuple[WilmaCoordinator, StudentData]] = []
    for _entry, coordinator, student in students:
        candidates = {
            student.user_id.casefold(),
            student.user_id.lstrip("!").casefold(),
            student_key(student).casefold(),
            student.name.casefold(),
            student.first_name.casefold(),
        }
        if needle in candidates:
            exact.append((coordinator, student))

    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        names = ", ".join(f"{s.name} ({s.user_id})" for _, s in exact)
        raise ServiceValidationError(
            f"Student '{query}' matched multiple students ({names}); "
            "specify device_id, entity_id, or student user_id."
        )

    available = ", ".join(f"{s.name} ({s.user_id})" for _, _, s in students)
    raise ServiceValidationError(
        f"Unknown student '{query}'. Available students: {available}."
    )


def _resolve_student(
    hass: HomeAssistant, call: ServiceCall
) -> tuple[WilmaCoordinator, StudentData]:
    entries = _loaded_entries(hass)
    if not entries:
        raise ServiceValidationError("No Wilma integration is currently loaded.")

    if entity_id := call.data.get(ATTR_ENTITY_ID):
        return _resolve_by_entity(hass, entries, entity_id)
    if device_id := call.data.get(ATTR_DEVICE_ID):
        return _resolve_by_device(hass, entries, device_id)

    students = _all_students(entries)
    if not students:
        raise ServiceValidationError("No Wilma students are currently loaded.")

    if student_query := call.data.get(ATTR_STUDENT):
        return _resolve_by_student_query(students, student_query)

    if len(students) == 1:
        _, coordinator, student = students[0]
        return coordinator, student

    names = ", ".join(s.name for _, _, s in students)
    raise ServiceValidationError(
        f"Multiple Wilma students are configured ({names}); "
        "specify entity_id, device_id, or student."
    )


async def _handle_list_messages(call: ServiceCall) -> ServiceResponse:
    coordinator, student = _resolve_student(call.hass, call)
    folder = MessageFolder(call.data[ATTR_FOLDER])
    try:
        return await coordinator.async_list_messages(
            student.user_id,
            folder=folder,
            only_unread=call.data[ATTR_ONLY_UNREAD],
            date_filter=call.data.get(ATTR_DATE),
            after=call.data.get(ATTR_AFTER),
            before=call.data.get(ATTR_BEFORE),
            sender=call.data.get(ATTR_SENDER),
            search=call.data.get(ATTR_SEARCH),
            has_replies=call.data.get(ATTR_HAS_REPLIES),
            is_event=call.data.get(ATTR_IS_EVENT),
            limit=call.data[ATTR_LIMIT],
            offset=call.data[ATTR_OFFSET],
        )
    except WilmaError as err:
        raise HomeAssistantError(f"Could not list Wilma messages: {err}") from err


async def _handle_get_message(call: ServiceCall) -> ServiceResponse:
    coordinator, student = _resolve_student(call.hass, call)
    message_id: int = call.data[ATTR_MESSAGE_ID]
    force_refresh: bool = call.data[ATTR_FORCE_REFRESH]
    try:
        return await coordinator.async_get_message(
            student.user_id,
            message_id,
            force_refresh=force_refresh,
        )
    except WilmaError as err:
        raise HomeAssistantError(
            f"Could not fetch Wilma message {message_id}: {err}"
        ) from err


async def _handle_refresh_homework(call: ServiceCall) -> ServiceResponse:
    coordinator, student = _resolve_student(call.hass, call)
    reprocess_days: int | None = call.data.get(ATTR_REPROCESS_DAYS)
    try:
        return await coordinator.async_refresh_homework(
            student.user_id, reprocess_days=reprocess_days
        )
    except WilmaError as err:
        raise HomeAssistantError(f"Could not refresh Wilma homework: {err}") from err


async def _handle_set_homework_status(call: ServiceCall) -> ServiceResponse:
    coordinator, student = _resolve_student(call.hass, call)
    task_id: str = call.data[ATTR_TASK_ID]
    done: bool = call.data[ATTR_DONE]
    try:
        return await coordinator.async_set_homework_status(
            student.user_id, task_id, done=done
        )
    except WilmaError as err:
        raise HomeAssistantError(
            f"Could not update Wilma homework status: {err}"
        ) from err


def async_register_services(hass: HomeAssistant) -> None:
    """Register Wilma service actions once per Home Assistant instance."""
    if not hass.services.has_service(DOMAIN, SERVICE_LIST_MESSAGES):
        hass.services.async_register(
            DOMAIN,
            SERVICE_LIST_MESSAGES,
            _handle_list_messages,
            schema=LIST_MESSAGES_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )
    if not hass.services.has_service(DOMAIN, SERVICE_GET_MESSAGE):
        hass.services.async_register(
            DOMAIN,
            SERVICE_GET_MESSAGE,
            _handle_get_message,
            schema=GET_MESSAGE_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )
    if not hass.services.has_service(DOMAIN, SERVICE_REFRESH_HOMEWORK):
        hass.services.async_register(
            DOMAIN,
            SERVICE_REFRESH_HOMEWORK,
            _handle_refresh_homework,
            schema=REFRESH_HOMEWORK_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )
    if not hass.services.has_service(DOMAIN, SERVICE_SET_HOMEWORK_STATUS):
        hass.services.async_register(
            DOMAIN,
            SERVICE_SET_HOMEWORK_STATUS,
            _handle_set_homework_status,
            schema=SET_HOMEWORK_STATUS_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
