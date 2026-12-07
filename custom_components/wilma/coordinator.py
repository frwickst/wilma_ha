"""DataUpdateCoordinator for the Wilma integration."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from wilhelmina import (
    AttendanceMark,
    AttendanceRange,
    AttendanceReport,
    AuthenticationError,
    Bulletin,
    BulletinSection,
    Exam,
    Homework,
    Lesson,
    Message,
    MessageFolder,
    Overview,
    Role,
    WeekSchedule,
    WilmaClient,
    WilmaError,
)
from wilhelmina.utils import html_to_markdown

from .const import (
    ATTR_STUDENT_ID,
    ATTR_STUDENT_NAME,
    CONF_HOMEWORK_AI_LOOKBACK_DAYS,
    CONF_HOMEWORK_AI_TASK_ENTITY,
    CONF_PASSWORD,
    CONF_RECENT_THRESHOLD_HOURS,
    CONF_SCAN_INTERVAL_MINUTES,
    CONF_SERVER_URL,
    CONF_USERNAME,
    DEFAULT_HOMEWORK_AI_LOOKBACK_DAYS,
    DEFAULT_MESSAGE_LIST_LIMIT,
    DEFAULT_RECENT_THRESHOLD_HOURS,
    DEFAULT_SCAN_INTERVAL_MINUTES,
    DOMAIN,
    EVENT_NEW_ATTENDANCE_MARK,
    EVENT_NEW_BULLETIN,
    EVENT_NEW_EXAM,
    EVENT_NEW_EXAM_GRADE,
    EVENT_NEW_HOMEWORK,
    EVENT_NEW_MESSAGE,
    HOMEWORK_TASK_RETENTION_DAYS,
    INITIAL_MESSAGE_LOOKBACK,
    MAX_BULLETIN_FETCHES_PER_UPDATE,
    MAX_CACHED_BULLETINS,
    MAX_CACHED_WEEKS,
    MAX_CONTENT_FETCHES_PER_UPDATE,
    MAX_GRADE_LENGTH,
    MAX_HOMEWORK_AI_BOOTSTRAP_MESSAGES,
    MAX_HOMEWORK_TASKS,
    MAX_LIST_TEXT_LENGTH,
    MAX_SEEN_EXAM_IDS,
    MAX_STORED_MESSAGES,
    MAX_TEXT_LENGTH,
    RECENT_BULLETINS,
    SEEN_HOMEWORK_RETENTION,
    SEEN_MARK_RETENTION,
    STORAGE_KEY,
    STORAGE_VERSION,
    WEEK_CACHE_TTL,
)
from .homework_ai import (
    HomeworkSourceItem,
    async_deduplicate_homework_tasks,
    async_extract_homework_tasks,
    merge_and_prune_tasks,
    summarize_homework,
)

_LOGGER = logging.getLogger(__name__)

type WilmaConfigEntry = ConfigEntry[WilmaCoordinator]


def week_start(day: date) -> date:
    """The Monday of the week containing ``day``."""
    return day - timedelta(days=day.weekday())


def mark_attributes(mark: AttendanceMark) -> dict[str, Any]:
    """Flat, JSON-serialisable description of an attendance mark."""
    return {
        "key": mark.key,
        "date": mark.date.isoformat(),
        "hour": mark.hour,
        "type_id": mark.type.id,
        "code": mark.type.code,
        "description": mark.type.description,
        "color": mark.type.color,
        "name": mark.name,
        "course": mark.course,
        "comment": mark.comment,
        "teacher": mark.teacher,
        "teacher_code": mark.teacher_code,
        "clarification": mark.clarification,
        "title": mark.title,
    }


def truncate(text: str | None, length: int) -> str | None:
    """``text`` cut to at most ``length`` characters, marked with an ellipsis when cut."""
    if text is None or len(text) <= length:
        return text
    return text[: length - 1].rstrip() + "…"


def exam_grade(exam: Exam) -> str | None:
    """The exam's grade, or else its verbal assessment."""
    return exam.grade or exam.verbal_grade


def exam_attributes(exam: Exam, text_length: int = MAX_TEXT_LENGTH) -> dict[str, Any]:
    """Flat, JSON-serialisable description of an exam."""
    return {
        "id": exam.id,
        "date": exam.date.isoformat(),
        "subject": exam.subject,
        "course": exam.course,
        "name": exam.name or None,
        "info": truncate(exam.info, text_length),
        "teachers": exam.teacher_names,
        "grade": truncate(exam.grade, MAX_GRADE_LENGTH),
        "verbal_grade": truncate(exam.verbal_grade, text_length),
    }


def homework_attributes(
    homework: Homework, text_length: int = MAX_TEXT_LENGTH
) -> dict[str, Any]:
    """Flat, JSON-serialisable description of a homework entry."""
    return {
        "date": homework.date.isoformat(),
        "subject": homework.subject,
        "course": homework.course,
        "text": truncate(homework.text, text_length),
    }


_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def lesson_attributes(lesson: Lesson, tz: ZoneInfo) -> dict[str, Any]:
    """Flat, JSON-serialisable description of a lesson."""
    attrs: dict[str, Any] = {
        "start": lesson.starts_at.replace(tzinfo=tz).isoformat(),
        "end": lesson.ends_at.replace(tzinfo=tz).isoformat(),
        "subject": lesson.subject,
        "teachers": lesson.teachers,
        "rooms": lesson.rooms,
    }
    # The course colour Wilma shows the lesson in, when it has a valid one
    if lesson.color and _HEX_COLOR_RE.match(lesson.color):
        attrs["color"] = lesson.color.upper()
    return attrs


@dataclass
class StudentData:
    """Data of one student, as provided to entities."""

    user_id: str
    name: str
    primus_id: int
    messages: list[dict[str, Any]] = field(default_factory=list)
    """Stored messages, newest first."""
    unread_count: int = 0
    attendance: AttendanceReport | None = None
    schedule: dict[date, WeekSchedule] = field(default_factory=dict)
    """The current and next week, keyed by their Monday."""
    latest_bulletin: dict[str, Any] | None = None
    new_bulletin_count: int = 0
    """Bulletins that appeared within the recent threshold."""
    latest_new_mark_seen: datetime | None = None
    """When the most recent previously unseen attendance mark was detected."""
    recent_bulletins: list[dict[str, Any]] = field(default_factory=list)
    """The newest current bulletins, without content."""
    overview: Overview | None = None
    """Current courses with their exams and homework."""
    homework_tasks: list[dict[str, Any]] = field(default_factory=list)
    """Structured homework tasks (AI-extracted when enabled, else from lesson diary)."""
    homework_ai_enabled: bool = False
    homework_ai_entity_id: str | None = None
    homework_last_analyzed: datetime | None = None

    @property
    def first_name(self) -> str:
        """The student's first name, for naming the device."""
        return self.name.split()[0] if self.name.strip() else self.user_id

    @property
    def latest_message(self) -> dict[str, Any] | None:
        """The newest stored message."""
        return self.messages[0] if self.messages else None

    @property
    def latest_attendance_mark(self) -> AttendanceMark | None:
        """The attendance mark on the latest date and hour."""
        return self.attendance.latest if self.attendance else None

    @property
    def exams(self) -> list[Exam] | None:
        """All exams of the current courses, oldest first; None if not fetched."""
        return self.overview.exams if self.overview else None

    def upcoming_exams(self, today: date) -> list[Exam] | None:
        """Exams on or after ``today``, soonest first; None if not fetched."""
        return self.overview.upcoming_exams(today) if self.overview else None

    def graded_exams(self) -> list[Exam] | None:
        """Graded exams, newest first; None if not fetched."""
        return self.overview.graded_exams() if self.overview else None

    @property
    def homework(self) -> list[Homework] | None:
        """Homework of the current courses, newest first; None if not fetched."""
        return self.overview.homework if self.overview else None

    def lessons_on(self, day: date) -> list[Lesson] | None:
        """Lessons on ``day``, or None if that week has not been fetched."""
        week = self.schedule.get(week_start(day))
        return week.lessons_on(day) if week else None

    def upcoming_lessons(self) -> list[Lesson]:
        """Lessons of the fetched weeks, in order."""
        return sorted(
            (lesson for week in self.schedule.values() for lesson in week.lessons),
            key=lambda lesson: lesson.starts_at,
        )


@dataclass
class WilmaData:
    """Data provided by the coordinator."""

    students: dict[str, StudentData]
    """Students by user ID."""
    last_update: datetime


def _message_to_dict(message: Message, student: Role) -> dict[str, Any]:
    data = message.to_dict()
    data["content_markdown"] = (
        message.content_markdown if message.content_html else None
    )
    data[ATTR_STUDENT_ID] = student.user_id
    data[ATTR_STUDENT_NAME] = student.name
    return data


def _is_teacher_message(msg: dict[str, Any] | Message) -> bool:
    """Return True when a Wilma message was sent by a teacher (not a guardian/student)."""
    if isinstance(msg, Message):
        if msg.sender_guardian_name or msg.sender_student_name:
            return False
        return msg.sender_type in (None, 1)
    if msg.get("sender_guardian_name") or msg.get("sender_student_name"):
        return False
    return msg.get("sender_type") in (None, 1)


def _with_done_flags(
    tasks: list[dict[str, Any]], dismissed: set[str]
) -> list[dict[str, Any]]:
    return [{**task, "done": str(task.get("id") or "") in dismissed} for task in tasks]


def _message_time(message: Message) -> datetime | None:
    try:
        return message.format_timestamp()
    except (TypeError, ValueError):
        return None


def _to_local_datetime(
    value: datetime | date, tz: ZoneInfo, *, end_of_day: bool = False
) -> datetime:
    """Convert a date or datetime filter bound to naive local Wilma time."""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(tz).replace(tzinfo=None)
        return value
    return datetime.combine(value, time.max if end_of_day else time.min)


def _sender_names(message: Message) -> list[str]:
    """Sender names on a message, preserving order and avoiding duplicates."""
    names: list[str] = []
    if message.sender:
        names.append(message.sender)
    for sender in message.senders:
        if sender.name and sender.name not in names:
            names.append(sender.name)
    return names


def _matches_sender(message: Message, needle: str) -> bool:
    return any(needle in name.casefold() for name in _sender_names(message))


def _matches_search(
    message: Message, needle: str, cached: dict[str, Any] | None
) -> bool:
    if needle in (message.subject or "").casefold():
        return True
    if _matches_sender(message, needle):
        return True
    if cached:
        body = cached.get("content_markdown")
        if isinstance(body, str) and needle in body.casefold():
            return True
    return False


def _reply_to_dict(reply: dict[str, Any]) -> dict[str, Any]:
    content_html = reply.get("content_html")
    content_markdown = reply.get("content_markdown")
    if content_markdown is None and isinstance(content_html, str) and content_html:
        content_markdown = html_to_markdown(content_html)
    return {
        "id": reply.get("id"),
        "timestamp": reply.get("timestamp"),
        "sender": reply.get("sender"),
        "content_html": content_html,
        "content_markdown": content_markdown,
    }


def _message_url(server_url: str, user_id: str, message_id: int) -> str:
    base = server_url.rstrip("/")
    return f"{base}/{user_id}/messages/{message_id}" if user_id else f"{base}/messages/{message_id}"


def _message_summary(
    message: Message, user_id: str, server_url: str, *, has_cached_content: bool
) -> dict[str, Any]:
    return {
        "id": message.id,
        "subject": message.subject,
        "sender": message.sender,
        "senders": _sender_names(message),
        "timestamp": message.timestamp,
        "folder": message.folder,
        "unread": bool(message.unread),
        "replies": message.replies,
        "is_event": bool(message.is_event),
        "has_cached_content": has_cached_content,
        "url": _message_url(server_url, user_id, message.id),
    }


def _message_detail(
    data: dict[str, Any],
    user_id: str,
    student_name: str,
    server_url: str,
    *,
    from_cache: bool,
) -> dict[str, Any]:
    content_html = data.get("content_html")
    content_markdown = data.get("content_markdown")
    if content_markdown is None and isinstance(content_html, str) and content_html:
        content_markdown = html_to_markdown(content_html)
    raw_senders = data.get("senders") or []
    senders: list[str] = []
    if isinstance(data.get("sender"), str) and data["sender"]:
        senders.append(data["sender"])
    for item in raw_senders:
        name = item.get("name") if isinstance(item, dict) else str(item)
        if name and name not in senders:
            senders.append(name)
    replies = [
        _reply_to_dict(reply)
        for reply in (data.get("reply_list") or [])
        if isinstance(reply, dict)
    ]
    return {
        "id": data["id"],
        ATTR_STUDENT_ID: user_id,
        ATTR_STUDENT_NAME: student_name,
        "subject": data.get("subject"),
        "sender": data.get("sender"),
        "senders": senders,
        "timestamp": data.get("timestamp"),
        "folder": data.get("folder"),
        "unread": bool(data.get("unread", False)),
        "recipients": list(data.get("recipients") or []),
        "recipient": data.get("recipient"),
        "recipient_count": data.get("recipient_count"),
        "content_html": content_html,
        "content_markdown": content_markdown,
        "replies": replies,
        "url": _message_url(server_url, user_id, int(data["id"])),
        "from_cache": from_cache,
    }


def _merge_messages(
    new: list[dict[str, Any]], stored: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Merge messages by ID, newest first, keeping at most MAX_STORED_MESSAGES."""
    by_id: dict[Any, dict[str, Any]] = {}
    for message in [*new, *stored]:
        if isinstance(message, dict) and "id" in message:
            by_id.setdefault(message["id"], message)
    merged = sorted(
        by_id.values(), key=lambda m: str(m.get("timestamp") or ""), reverse=True
    )
    return merged[:MAX_STORED_MESSAGES]


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    return dt_util.parse_datetime(value)


@dataclass
class _StudentState:
    """Mutable per-student state; the persisted part survives restarts."""

    messages: list[dict[str, Any]] = field(default_factory=list)
    # None until the first successful update of that kind: that update records what
    # already exists without announcing it as new.
    seen_message_ids: set[int] | None = None
    seen_mark_keys: set[str] | None = None
    seen_bulletin_ids: set[int] | None = None
    seen_exam_ids: set[int] | None = None
    seen_homework_keys: set[str] | None = None
    # Last known grade of each seen exam (None while ungraded)
    exam_grades: dict[int, str | None] = field(default_factory=dict)
    # When previously unseen marks and bulletins were detected
    mark_first_seen: dict[str, datetime] = field(default_factory=dict)
    bulletin_first_seen: dict[int, datetime] = field(default_factory=dict)
    bulletin_cache: dict[int, dict[str, Any]] = field(default_factory=dict)
    # Persisted AI homework tracker state
    ai_homework_tasks: list[dict[str, Any]] = field(default_factory=list)
    ai_processed_message_ids: set[int] | None = None
    ai_processed_homework_keys: set[str] | None = None
    ai_homework_last_analyzed: datetime | None = None
    dismissed_homework_ids: set[str] = field(default_factory=set)
    # Not persisted
    unread_count: int = 0
    attendance: AttendanceReport | None = None
    schedule: dict[date, WeekSchedule] = field(default_factory=dict)
    latest_bulletin_id: int | None = None
    recent_bulletins: list[dict[str, Any]] = field(default_factory=list)
    overview: Overview | None = None
    week_cache: dict[date, tuple[WeekSchedule, datetime]] = field(default_factory=dict)
    fetched_messages: dict[int, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def from_store(cls, data: dict[str, Any]) -> _StudentState:
        state = cls(messages=_merge_messages([], data.get("messages") or []))
        if data.get("seen_message_ids") is not None:
            state.seen_message_ids = set(data["seen_message_ids"])
        if data.get("seen_attendance_keys") is not None:
            state.seen_mark_keys = set(data["seen_attendance_keys"])
        if data.get("seen_bulletin_ids") is not None:
            state.seen_bulletin_ids = set(data["seen_bulletin_ids"])
        if data.get("seen_exam_ids") is not None:
            state.seen_exam_ids = set(data["seen_exam_ids"])
        if data.get("seen_homework_keys") is not None:
            state.seen_homework_keys = set(data["seen_homework_keys"])
        for key, value in (data.get("exam_grades") or {}).items():
            state.exam_grades[int(key)] = value if isinstance(value, str) else None
        for key, value in (data.get("mark_first_seen") or {}).items():
            if (seen := _parse_time(value)) is not None:
                state.mark_first_seen[key] = seen
        for key, value in (data.get("bulletin_first_seen") or {}).items():
            if (seen := _parse_time(value)) is not None:
                state.bulletin_first_seen[int(key)] = seen
        for key, value in (data.get("bulletin_cache") or {}).items():
            if isinstance(value, dict):
                state.bulletin_cache[int(key)] = value
        if isinstance(data.get("ai_homework_tasks"), list):
            state.ai_homework_tasks = [
                task for task in data["ai_homework_tasks"] if isinstance(task, dict)
            ]
        if data.get("ai_processed_message_ids") is not None:
            state.ai_processed_message_ids = {
                int(mid) for mid in data["ai_processed_message_ids"]
            }
        if data.get("ai_processed_homework_keys") is not None:
            state.ai_processed_homework_keys = set(data["ai_processed_homework_keys"])
        state.ai_homework_last_analyzed = _parse_time(
            data.get("ai_homework_last_analyzed")
        )
        if isinstance(data.get("dismissed_homework_ids"), list):
            state.dismissed_homework_ids = {
                str(tid) for tid in data["dismissed_homework_ids"] if tid
            }
        return state

    def to_store(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "messages": self.messages,
            "mark_first_seen": {
                k: v.isoformat() for k, v in self.mark_first_seen.items()
            },
            "bulletin_first_seen": {
                str(k): v.isoformat() for k, v in self.bulletin_first_seen.items()
            },
            "bulletin_cache": {str(k): v for k, v in self.bulletin_cache.items()},
            "exam_grades": {str(k): v for k, v in self.exam_grades.items()},
            "ai_homework_tasks": self.ai_homework_tasks,
            "dismissed_homework_ids": sorted(self.dismissed_homework_ids),
        }
        if self.ai_homework_last_analyzed is not None:
            data["ai_homework_last_analyzed"] = (
                self.ai_homework_last_analyzed.isoformat()
            )
        if self.ai_processed_message_ids is not None:
            data["ai_processed_message_ids"] = sorted(self.ai_processed_message_ids)
        if self.ai_processed_homework_keys is not None:
            data["ai_processed_homework_keys"] = sorted(
                self.ai_processed_homework_keys
            )
        if self.seen_message_ids is not None:
            data["seen_message_ids"] = sorted(self.seen_message_ids)
        if self.seen_mark_keys is not None:
            data["seen_attendance_keys"] = sorted(self.seen_mark_keys)
        if self.seen_bulletin_ids is not None:
            data["seen_bulletin_ids"] = sorted(self.seen_bulletin_ids)
        if self.seen_exam_ids is not None:
            data["seen_exam_ids"] = sorted(self.seen_exam_ids)
        if self.seen_homework_keys is not None:
            data["seen_homework_keys"] = sorted(self.seen_homework_keys)
        return data


class WilmaCoordinator(DataUpdateCoordinator[WilmaData]):
    """Coordinator for fetching data of all students of an account from Wilma."""

    config_entry: WilmaConfigEntry

    def __init__(self, hass: HomeAssistant, entry: WilmaConfigEntry) -> None:
        """Initialize the coordinator."""
        minutes = entry.options.get(
            CONF_SCAN_INTERVAL_MINUTES, DEFAULT_SCAN_INTERVAL_MINUTES
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(minutes=minutes),
        )
        self.server_url: str = entry.data[CONF_SERVER_URL]
        self.username: str = entry.data[CONF_USERNAME]
        self.password: str = entry.data[CONF_PASSWORD]
        self.client: WilmaClient | None = None
        self.store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY}_{entry.entry_id}"
        )
        self.students: list[Role] = []
        self.primary_user_id: str | None = None
        self.partial_errors: list[str] = []
        self.timezone = ZoneInfo("Europe/Helsinki")
        self._states: dict[str, _StudentState] = {}
        # State stored before multi-student support, for the account's primary student
        self._legacy_state: dict[str, Any] | None = None
        # Serialises use of the client, so concurrent callers don't log in twice and end
        # each other's session.
        self._client_lock = asyncio.Lock()

    @property
    def recent_threshold(self) -> timedelta:
        """How long new items count as recent."""
        hours = self.config_entry.options.get(
            CONF_RECENT_THRESHOLD_HOURS, DEFAULT_RECENT_THRESHOLD_HOURS
        )
        return timedelta(hours=hours)

    @property
    def homework_ai_entity_id(self) -> str | None:
        """Configured Home Assistant ai_task entity for homework extraction, if any."""
        value = self.config_entry.options.get(CONF_HOMEWORK_AI_TASK_ENTITY)
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    @property
    def homework_ai_lookback_days(self) -> int:
        """How many days back to scan messages when initializing AI homework tracking."""
        return int(
            self.config_entry.options.get(
                CONF_HOMEWORK_AI_LOOKBACK_DAYS, DEFAULT_HOMEWORK_AI_LOOKBACK_DAYS
            )
        )

    @property
    def primary_student(self) -> Role | None:
        """The student the account logs in to, or else the first one."""
        for student in self.students:
            if student.user_id == self.primary_user_id:
                return student
        return self.students[0] if self.students else None

    async def _async_setup(self) -> None:
        """Load persisted state."""
        stored = await self.store.async_load() or {}
        if isinstance(stored.get("students"), dict):
            self._states = {
                user_id: _StudentState.from_store(data)
                for user_id, data in stored["students"].items()
                if isinstance(data, dict)
            }
        elif stored:
            self._legacy_state = stored

    async def _async_update_data(self) -> WilmaData:
        """Fetch data for all students from Wilma."""
        self.partial_errors = []
        pending_ai: list[
            tuple[
                Role,
                _StudentState,
                list[HomeworkSourceItem],
                set[int],
                set[str],
                set[str],
                date,
            ]
        ] = []
        try:
            async with self._client_lock:
                client = await self._ensure_client()
                for student in self.students:
                    state = self._state_for(student)
                    await self._update_messages(client, student, state)
                    await self._update_attendance(client, student, state)
                    await self._update_schedule(client, student, state)
                    await self._update_bulletins(client, student, state)
                    await self._update_overview(client, student, state)
                    if self.homework_ai_entity_id:
                        prepared = await self._prepare_homework_ai(
                            client, student, state
                        )
                        pending_ai.append(prepared)
        except AuthenticationError as err:
            await self.async_close_client()
            raise UpdateFailed(f"Authentication failed: {err}") from err
        except WilmaError as err:
            raise UpdateFailed(f"Error communicating with Wilma: {err}") from err

        # Run LLM calls outside the Wilma client lock so on-demand queries aren't blocked
        for student, state, items, msg_ids, hw_keys, cleared_ids, today in pending_ai:
            await self._run_homework_ai(
                student, state, items, msg_ids, hw_keys, cleared_ids, today
            )

        await self._async_save()
        return WilmaData(
            students={
                student.user_id or "": self._student_data(student)
                for student in self.students
            },
            last_update=dt_util.utcnow(),
        )

    async def _ensure_client(self) -> WilmaClient:
        if self.client is None:
            client = WilmaClient(self.server_url)
            try:
                await client.login(self.username, self.password)
                students = await self._discover_students(client)
            except BaseException:
                await client.close()
                raise
            self.client = client
            self.timezone = client.timezone
            self.primary_user_id = client.user_id
            self.students = students
        return self.client

    async def _discover_students(self, client: WilmaClient) -> list[Role]:
        try:
            students = await client.get_students()
        except AuthenticationError:
            raise
        except WilmaError as err:
            _LOGGER.warning("Could not list the account's students: %s", err)
            students = []
        if not students and client.user_id:
            # Fall back to the user ID the login landed on
            students = [
                Role(
                    name=self.username,
                    type="student",
                    primus_id=0,
                    slug=f"/{client.user_id}",
                )
            ]
        return students

    def _state_for(self, student: Role) -> _StudentState:
        user_id = student.user_id or ""
        if user_id not in self._states:
            if self._legacy_state is not None and user_id == self.primary_user_id:
                self._states[user_id] = _StudentState.from_store(self._legacy_state)
                self._legacy_state = None
            else:
                self._states[user_id] = _StudentState()
        return self._states[user_id]

    def _student_data(self, student: Role) -> StudentData:
        state = self._state_for(student)
        now = dt_util.utcnow()
        threshold = self.recent_threshold
        new_bulletins = sum(
            1 for seen in state.bulletin_first_seen.values() if now - seen <= threshold
        )
        latest_bulletin = (
            state.bulletin_cache.get(state.latest_bulletin_id)
            if state.latest_bulletin_id is not None
            else None
        )
        ai_entity = self.homework_ai_entity_id
        today = datetime.now(self.timezone).date()
        raw_tasks = (
            list(state.ai_homework_tasks)
            if ai_entity
            else self._fallback_homework_tasks(state, today)
        )
        homework_tasks = _with_done_flags(raw_tasks, state.dismissed_homework_ids)
        return StudentData(
            user_id=student.user_id or "",
            name=student.name,
            primus_id=student.primus_id,
            messages=list(state.messages),
            unread_count=state.unread_count,
            attendance=state.attendance,
            schedule=dict(state.schedule),
            latest_bulletin=latest_bulletin,
            new_bulletin_count=new_bulletins,
            latest_new_mark_seen=max(state.mark_first_seen.values(), default=None),
            recent_bulletins=list(state.recent_bulletins),
            overview=state.overview,
            homework_tasks=homework_tasks,
            homework_ai_enabled=bool(ai_entity),
            homework_ai_entity_id=ai_entity,
            homework_last_analyzed=state.ai_homework_last_analyzed,
        )

    def _fallback_homework_tasks(
        self, state: _StudentState, today: date
    ) -> list[dict[str, Any]]:
        """Lesson-diary homework formatted as task dicts when AI extraction is disabled."""
        if not state.overview or not state.overview.homework:
            return []
        cutoff = today - timedelta(days=HOMEWORK_TASK_RETENTION_DAYS * 2)
        tasks: list[dict[str, Any]] = []
        for entry in state.overview.homework:
            if entry.date < cutoff:
                continue
            tasks.append(
                {
                    "id": f"homework:{entry.key}:0",
                    "due_date": None,
                    "subject": entry.subject or "",
                    "task": truncate(entry.text, MAX_LIST_TEXT_LENGTH) or "",
                    "source": "homework",
                    "source_id": entry.key,
                    "source_date": entry.date.isoformat(),
                    "source_title": entry.course or entry.subject or "",
                    "source_sender": None,
                    "url": None,
                }
            )
            if len(tasks) >= MAX_HOMEWORK_TASKS:
                break
        return tasks

    def _event_base(self, student: Role) -> dict[str, Any]:
        return {
            "entry_id": self.config_entry.entry_id,
            ATTR_STUDENT_ID: student.user_id,
            ATTR_STUDENT_NAME: student.name,
        }

    def _partial_failure(self, what: str, student: Role, err: WilmaError) -> None:
        message = f"{what} for {student.name}: {err}"
        _LOGGER.warning("Could not fetch %s", message)
        self.partial_errors.append(message)

    async def _update_messages(
        self, client: WilmaClient, student: Role, state: _StudentState
    ) -> None:
        listed = await client.get_messages(user_id=student.user_id)
        state.unread_count = sum(1 for message in listed if message.unread)
        known = set(state.seen_message_ids or ()) | {m["id"] for m in state.messages}
        unseen = [message for message in listed if message.id not in known]

        first_run = state.seen_message_ids is None
        if first_run:
            cutoff = (
                datetime.now(client.timezone).replace(tzinfo=None)
                - INITIAL_MESSAGE_LOOKBACK
            )
            unseen = [
                m for m in unseen if (t := _message_time(m)) is not None and t > cutoff
            ]

        # The listing is newest first; fetching content marks messages as read in Wilma
        to_fetch = unseen[:MAX_CONTENT_FETCHES_PER_UPDATE]
        if to_fetch:
            await client.fetch_content(to_fetch, user_id=student.user_id)

        new_messages = [_message_to_dict(message, student) for message in unseen]
        state.messages = _merge_messages(new_messages, state.messages)
        # Stored messages follow Wilma's current read status
        listed_unread = {message.id: message.unread for message in listed}
        for stored in state.messages:
            if stored["id"] in listed_unread:
                stored["unread"] = listed_unread[stored["id"]]

        if listed:
            state.seen_message_ids = {message.id for message in listed}
        elif state.seen_message_ids is None:
            state.seen_message_ids = set()

        if not first_run:
            for message in reversed(new_messages):
                self.hass.bus.async_fire(
                    EVENT_NEW_MESSAGE,
                    {
                        **self._event_base(student),
                        "id": message["id"],
                        "subject": message.get("subject"),
                        "sender": message.get("sender"),
                        "timestamp": message.get("timestamp"),
                        "unread": message.get("unread"),
                        "content_html": message.get("content_html"),
                        "content_markdown": message.get("content_markdown"),
                    },
                )

    async def _update_attendance(
        self, client: WilmaClient, student: Role, state: _StudentState
    ) -> None:
        try:
            report = await client.get_attendance(
                AttendanceRange.SCHOOL_YEAR, user_id=student.user_id
            )
        except AuthenticationError:
            raise
        except WilmaError as err:
            # Attendance comes from an HTML page; don't let it break message updates
            self._partial_failure("attendance marks", student, err)
            return

        keys = {mark.key for mark in report.marks}
        if state.seen_mark_keys is None:
            state.seen_mark_keys = keys
        else:
            now = dt_util.utcnow()
            new_marks = [
                mark for mark in report.marks if mark.key not in state.seen_mark_keys
            ]
            for mark in sorted(new_marks, key=lambda m: (m.date, m.hour or 0)):
                state.mark_first_seen[mark.key] = now
                self.hass.bus.async_fire(
                    EVENT_NEW_ATTENDANCE_MARK,
                    {**self._event_base(student), **mark_attributes(mark)},
                )
            cutoff = (dt_util.now().date() - SEEN_MARK_RETENTION).isoformat()
            state.seen_mark_keys = {
                key for key in state.seen_mark_keys | keys if key[:10] >= cutoff
            }
            state.mark_first_seen = {
                key: seen
                for key, seen in state.mark_first_seen.items()
                if key in state.seen_mark_keys
            }

        state.attendance = report

    async def _update_schedule(
        self, client: WilmaClient, student: Role, state: _StudentState
    ) -> None:
        this_week = week_start(client.today())
        weeks: dict[date, WeekSchedule] = {}
        for monday in (this_week, this_week + timedelta(days=7)):
            try:
                weeks[monday] = await client.get_schedule(
                    monday, user_id=student.user_id
                )
            except AuthenticationError:
                raise
            except WilmaError as err:
                self._partial_failure(
                    f"the schedule for week of {monday}", student, err
                )
                if monday in state.schedule:
                    weeks[monday] = state.schedule[monday]
        state.schedule = weeks

    async def _update_bulletins(
        self, client: WilmaClient, student: Role, state: _StudentState
    ) -> None:
        try:
            bulletins = await client.get_bulletins(user_id=student.user_id)
        except AuthenticationError:
            raise
        except WilmaError as err:
            self._partial_failure("bulletins", student, err)
            return

        listed_ids = {bulletin.id for bulletin in bulletins}
        first_run = state.seen_bulletin_ids is None
        seen = state.seen_bulletin_ids or set()
        new = [] if first_run else [b for b in bulletins if b.id not in seen]

        current = [b for b in bulletins if b.section is BulletinSection.CURRENT]
        latest = current[0] if current else None

        to_fetch = new[:MAX_BULLETIN_FETCHES_PER_UPDATE]
        if latest and latest.id not in state.bulletin_cache and latest not in to_fetch:
            to_fetch.append(latest)
        for bulletin in to_fetch:
            await self._cache_bulletin(client, student, state, bulletin)

        now = dt_util.utcnow()
        for bulletin in reversed(new):
            state.bulletin_first_seen[bulletin.id] = now
            data = state.bulletin_cache.get(bulletin.id) or self._bulletin_dict(
                student, bulletin
            )
            self.hass.bus.async_fire(
                EVENT_NEW_BULLETIN,
                {
                    **self._event_base(student),
                    "id": bulletin.id,
                    "title": data.get("title"),
                    "date": data.get("date"),
                    "section": data.get("section"),
                    "author": data.get("author"),
                    "url": data.get("url"),
                    "content_html": data.get("content_html"),
                    "content_markdown": data.get("content_markdown"),
                },
            )

        if bulletins:
            state.seen_bulletin_ids = listed_ids
        elif state.seen_bulletin_ids is None:
            state.seen_bulletin_ids = set()
        state.bulletin_first_seen = {
            key: seen
            for key, seen in state.bulletin_first_seen.items()
            if key in state.seen_bulletin_ids
        }
        state.latest_bulletin_id = latest.id if latest else None
        state.recent_bulletins = [
            self._bulletin_summary(student, state, bulletin)
            for bulletin in current[:RECENT_BULLETINS]
        ]
        keep = {state.latest_bulletin_id} | set(state.bulletin_first_seen)
        for key in sorted(state.bulletin_cache, reverse=True):
            if key not in keep and len(state.bulletin_cache) > MAX_CACHED_BULLETINS:
                del state.bulletin_cache[key]

    def _bulletin_summary(
        self, student: Role, state: _StudentState, bulletin: Bulletin
    ) -> dict[str, Any]:
        cached = state.bulletin_cache.get(bulletin.id) or {}
        return {
            "id": bulletin.id,
            "title": cached.get("title") or bulletin.title,
            "date": bulletin.date.isoformat() if bulletin.date else cached.get("date"),
            "author": cached.get("author") or bulletin.author,
            "url": f"{self.server_url}/{student.user_id}/news/{bulletin.id}",
        }

    async def _update_overview(
        self, client: WilmaClient, student: Role, state: _StudentState
    ) -> None:
        try:
            overview = await client.get_overview(user_id=student.user_id)
        except AuthenticationError:
            raise
        except WilmaError as err:
            self._partial_failure("exams and homework", student, err)
            return

        self._detect_new_exams(student, state, overview.exams)
        self._detect_new_homework(student, state, overview.homework)
        state.overview = overview

    def _detect_new_exams(
        self, student: Role, state: _StudentState, exams: list[Exam]
    ) -> None:
        first_run = state.seen_exam_ids is None
        seen = state.seen_exam_ids or set()
        for exam in exams:
            grade = exam_grade(exam)
            if not first_run:
                if exam.id not in seen:
                    self.hass.bus.async_fire(
                        EVENT_NEW_EXAM,
                        {**self._event_base(student), **exam_attributes(exam)},
                    )
                if grade is not None and state.exam_grades.get(exam.id) != grade:
                    self.hass.bus.async_fire(
                        EVENT_NEW_EXAM_GRADE,
                        {
                            **self._event_base(student),
                            **exam_attributes(exam),
                            "previous_grade": state.exam_grades.get(exam.id),
                        },
                    )
            state.exam_grades[exam.id] = grade

        ids = sorted(seen | {exam.id for exam in exams}, reverse=True)
        state.seen_exam_ids = set(ids[:MAX_SEEN_EXAM_IDS])
        state.exam_grades = {
            key: grade
            for key, grade in state.exam_grades.items()
            if key in state.seen_exam_ids
        }

    def _detect_new_homework(
        self, student: Role, state: _StudentState, homework: list[Homework]
    ) -> None:
        keys = {entry.key for entry in homework}
        if state.seen_homework_keys is None:
            state.seen_homework_keys = keys
            return
        new = [entry for entry in homework if entry.key not in state.seen_homework_keys]
        for entry in reversed(new):
            self.hass.bus.async_fire(
                EVENT_NEW_HOMEWORK,
                {
                    **self._event_base(student),
                    "key": entry.key,
                    **homework_attributes(entry),
                },
            )
        # Keys end with the homework's date
        cutoff = (dt_util.now().date() - SEEN_HOMEWORK_RETENTION).isoformat()
        state.seen_homework_keys = {
            key for key in state.seen_homework_keys | keys if key[-10:] >= cutoff
        }

    def _bulletin_dict(self, student: Role, bulletin: Bulletin) -> dict[str, Any]:
        return {
            "id": bulletin.id,
            "title": bulletin.title,
            "date": bulletin.date.isoformat() if bulletin.date else None,
            "section": bulletin.section.value if bulletin.section else None,
            "author": bulletin.author,
            "audience": bulletin.audience,
            "url": f"{self.server_url}/{student.user_id}/news/{bulletin.id}",
            "content_html": bulletin.content_html,
            "content_markdown": bulletin.content_markdown
            if bulletin.content_html
            else None,
        }

    async def _cache_bulletin(
        self, client: WilmaClient, student: Role, state: _StudentState, listed: Bulletin
    ) -> None:
        try:
            full = await client.get_bulletin(listed.id, user_id=student.user_id)
        except AuthenticationError:
            raise
        except WilmaError as err:
            self._partial_failure(f"bulletin {listed.id}", student, err)
            full = listed
        else:
            full.section = listed.section
            full.date = full.date or listed.date
            full.title = full.title or listed.title
            full.author = listed.author or full.author
        state.bulletin_cache[listed.id] = self._bulletin_dict(student, full)

    async def async_get_weeks(
        self, user_id: str, start: date, end: date
    ) -> list[WeekSchedule]:
        """A student's schedules of the weeks overlapping ``start``..``end``.

        Weeks other than the current and next one are fetched on demand and cached. At most
        MAX_CACHED_WEEKS weeks are returned, starting from ``start``.
        """
        state = self._states.get(user_id)
        if state is None:
            return []

        mondays: list[date] = []
        monday = week_start(start)
        while monday <= end and len(mondays) < MAX_CACHED_WEEKS:
            mondays.append(monday)
            monday += timedelta(days=7)

        now = dt_util.utcnow()
        weeks = []
        for monday in mondays:
            if monday in state.schedule:
                weeks.append(state.schedule[monday])
                continue
            cached = state.week_cache.get(monday)
            if cached and now - cached[1] < WEEK_CACHE_TTL:
                weeks.append(cached[0])
                continue
            async with self._client_lock:
                client = await self._ensure_client()
                week = await client.get_schedule(monday, user_id=user_id)
            state.week_cache[monday] = (week, now)
            weeks.append(week)

        # Keep the cache bounded, dropping the oldest fetches first
        for monday, _ in sorted(state.week_cache.items(), key=lambda item: item[1][1])[
            : max(0, len(state.week_cache) - MAX_CACHED_WEEKS)
        ]:
            del state.week_cache[monday]
        return weeks

    def _student_role(self, user_id: str) -> Role | None:
        for student in self.students:
            if (student.user_id or "") == user_id:
                return student
        return None

    def _cached_message(
        self, state: _StudentState, message_id: int
    ) -> dict[str, Any] | None:
        for stored in state.messages:
            if stored.get("id") == message_id and stored.get("content_html") is not None:
                return stored
        cached = state.fetched_messages.get(message_id)
        if cached and cached.get("content_html") is not None:
            return cached
        return None

    async def async_list_messages(
        self,
        user_id: str,
        *,
        folder: MessageFolder = MessageFolder.INBOX,
        only_unread: bool = False,
        date_filter: date | None = None,
        after: datetime | date | None = None,
        before: datetime | date | None = None,
        sender: str | None = None,
        search: str | None = None,
        has_replies: bool | None = None,
        is_event: bool | None = None,
        limit: int = DEFAULT_MESSAGE_LIST_LIMIT,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List and filter a student's messages without marking any as read."""
        student = self._student_role(user_id)
        state = self._states.get(user_id)
        if student is None or state is None:
            raise WilmaError(f"Unknown student: {user_id}")

        try:
            async with self._client_lock:
                client = await self._ensure_client()
                listed = await client.get_messages(
                    only_unread=only_unread,
                    folder=folder,
                    user_id=user_id,
                )
        except AuthenticationError:
            await self.async_close_client()
            raise

        cached_by_id: dict[int, dict[str, Any]] = {
            int(m["id"]): m
            for m in state.messages
            if "id" in m and m.get("content_html") is not None
        }
        cached_by_id.update(
            {
                msg_id: msg
                for msg_id, msg in state.fetched_messages.items()
                if msg.get("content_html") is not None
            }
        )

        after_dt = (
            _to_local_datetime(after, self.timezone, end_of_day=False)
            if after is not None
            else None
        )
        before_dt = (
            _to_local_datetime(before, self.timezone, end_of_day=True)
            if before is not None
            else None
        )
        sender_needle = sender.strip().casefold() if sender else None
        search_needle = search.strip().casefold() if search else None

        filtered: list[Message] = []
        for message in listed:
            msg_time = _message_time(message)
            if date_filter is not None and (
                msg_time is None or msg_time.date() != date_filter
            ):
                continue
            if after_dt is not None and (msg_time is None or msg_time < after_dt):
                continue
            if before_dt is not None and (msg_time is None or msg_time > before_dt):
                continue
            if sender_needle and not _matches_sender(message, sender_needle):
                continue
            if search_needle and not _matches_search(
                message, search_needle, cached_by_id.get(message.id)
            ):
                continue
            if has_replies is not None and (message.replies > 0) is not has_replies:
                continue
            if is_event is not None and bool(message.is_event) is not is_event:
                continue
            filtered.append(message)

        total_count = len(filtered)
        page = filtered[offset : offset + limit]
        items = [
            _message_summary(
                message,
                user_id,
                self.server_url,
                has_cached_content=message.id in cached_by_id,
            )
            for message in page
        ]
        return {
            ATTR_STUDENT_ID: user_id,
            ATTR_STUDENT_NAME: student.name,
            "folder": folder.value,
            "total_count": total_count,
            "returned_count": len(items),
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(items) < total_count,
            "messages": items,
        }

    async def async_get_message(
        self,
        user_id: str,
        message_id: int,
        *,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Fetch a single message's full content and replies, using local cache first."""
        student = self._student_role(user_id)
        state = self._states.get(user_id)
        if student is None or state is None:
            raise WilmaError(f"Unknown student: {user_id}")

        if not force_refresh:
            cached = self._cached_message(state, message_id)
            if cached is not None:
                return _message_detail(
                    cached, user_id, student.name, self.server_url, from_cache=True
                )

        try:
            async with self._client_lock:
                client = await self._ensure_client()
                full = await client.get_message_content(message_id, user_id=user_id)
        except AuthenticationError:
            await self.async_close_client()
            raise

        data = _message_to_dict(full, student)
        # Fetching a message's content marks it as read in Wilma
        data["unread"] = False

        # Keep the on-demand cache bounded
        state.fetched_messages.pop(message_id, None)
        state.fetched_messages[message_id] = data
        while len(state.fetched_messages) > MAX_STORED_MESSAGES:
            state.fetched_messages.pop(next(iter(state.fetched_messages)))

        # If this message is among the persisted messages, update it in place
        updated_stored = False
        was_unread = False
        for index, stored in enumerate(state.messages):
            if stored.get("id") == message_id:
                was_unread = bool(stored.get("unread"))
                merged = {**stored, **data, "unread": False}
                state.messages[index] = merged
                updated_stored = True
                break
        if updated_stored:
            await self._async_save()
            if was_unread and state.unread_count > 0:
                state.unread_count -= 1
            if self.data is not None:
                self.async_set_updated_data(
                    WilmaData(
                        students={
                            s.user_id or "": self._student_data(s)
                            for s in self.students
                        },
                        last_update=self.data.last_update,
                    )
                )

        return _message_detail(
            data, user_id, student.name, self.server_url, from_cache=False
        )

    async def _prepare_homework_ai(
        self,
        client: WilmaClient,
        student: Role,
        state: _StudentState,
        *,
        reprocess_days: int | None = None,
    ) -> tuple[
        Role, _StudentState, list[HomeworkSourceItem], set[int], set[str], set[str], date
    ]:
        """Collect unprocessed teacher messages and lesson-diary homework for AI extraction."""
        today = client.today()
        user_id = student.user_id or ""
        is_bootstrap = state.ai_processed_message_ids is None or reprocess_days is not None
        lookback_days = (
            reprocess_days
            if reprocess_days is not None
            else self.homework_ai_lookback_days
        )
        cutoff_dt = datetime.now(client.timezone).replace(tzinfo=None) - timedelta(
            days=lookback_days
        )
        cutoff_date = today - timedelta(days=lookback_days)

        processed_msgs = (
            set()
            if reprocess_days is not None
            else set(state.ai_processed_message_ids or ())
        )
        processed_hw = (
            set()
            if reprocess_days is not None
            else set(state.ai_processed_homework_keys or ())
        )

        # Gather candidate teacher messages (skip parent/guardian/student messages)
        candidate_messages: list[dict[str, Any]] = []
        skipped_msg_ids: set[int] = set()
        if is_bootstrap:
            try:
                listed = await client.get_messages(user_id=user_id)
            except AuthenticationError:
                raise
            except WilmaError as err:
                self._partial_failure("messages for AI homework", student, err)
                listed = []

            if lookback_days <= 0:
                # Historical fetch disabled: record existing messages/homework as seen
                # without fetching old message bodies, so only new items are analyzed.
                existing_msg_ids = {m.id for m in listed} | {
                    int(m["id"]) for m in state.messages if "id" in m
                }
                existing_hw_keys = (
                    {entry.key for entry in state.overview.homework}
                    if state.overview and state.overview.homework
                    else set()
                )
                return (
                    student,
                    state,
                    [],
                    existing_msg_ids,
                    existing_hw_keys,
                    set(),
                    today,
                )

            recent_all = [
                m
                for m in listed
                if (t := _message_time(m)) is not None and t >= cutoff_dt
            ]
            recent: list[Message] = []
            for msg in recent_all:
                if not _is_teacher_message(msg):
                    skipped_msg_ids.add(msg.id)
                    continue
                recent.append(msg)
                if len(recent) >= MAX_HOMEWORK_AI_BOOTSTRAP_MESSAGES:
                    break

            missing: list[Message] = []
            for msg in recent:
                if msg.id in processed_msgs:
                    continue
                if self._cached_message(state, msg.id) is None:
                    missing.append(msg)
            if missing:
                try:
                    await client.fetch_content(
                        missing,
                        no_message_content_fetch_limit=len(missing) > 10,
                        user_id=user_id,
                    )
                except AuthenticationError:
                    raise
                except WilmaError as err:
                    self._partial_failure("message content for AI homework", student, err)
                else:
                    fetched_dicts = [_message_to_dict(m, student) for m in missing]
                    state.messages = _merge_messages(fetched_dicts, state.messages)
                    for item in fetched_dicts:
                        state.fetched_messages[int(item["id"])] = item
                    while len(state.fetched_messages) > MAX_STORED_MESSAGES:
                        state.fetched_messages.pop(next(iter(state.fetched_messages)))

            for msg in recent:
                if msg.id in processed_msgs:
                    continue
                cached = self._cached_message(state, msg.id)
                if cached is not None and _is_teacher_message(cached):
                    candidate_messages.append(cached)
        else:
            for stored in state.messages:
                msg_id = stored.get("id")
                if not isinstance(msg_id, int) or msg_id in processed_msgs:
                    continue
                if not _is_teacher_message(stored):
                    skipped_msg_ids.add(msg_id)
                    continue
                if stored.get("content_markdown") or stored.get("subject"):
                    candidate_messages.append(stored)

        items: list[HomeworkSourceItem] = []
        new_msg_ids: set[int] = set(skipped_msg_ids)
        cleared_source_ids: set[str] = {str(mid) for mid in skipped_msg_ids}
        for msg_data in candidate_messages:
            msg_id = int(msg_data["id"])
            new_msg_ids.add(msg_id)
            ts = str(msg_data.get("timestamp") or "")
            posted = ts[:10] if len(ts) >= 10 else None
            body = str(msg_data.get("content_markdown") or "")
            items.append(
                HomeworkSourceItem(
                    source="message",
                    source_id=str(msg_id),
                    posted_date=posted,
                    title=str(msg_data.get("subject") or ""),
                    sender=str(msg_data.get("sender") or "") or None,
                    subject=None,
                    text=body or str(msg_data.get("subject") or ""),
                    url=_message_url(self.server_url, user_id, msg_id),
                )
            )

        new_hw_keys: set[str] = set()
        if state.overview and state.overview.homework:
            for entry in state.overview.homework:
                if entry.date < cutoff_date or entry.key in processed_hw:
                    continue
                new_hw_keys.add(entry.key)
                items.append(
                    HomeworkSourceItem(
                        source="homework",
                        source_id=entry.key,
                        posted_date=entry.date.isoformat(),
                        title=entry.course or entry.subject or "",
                        sender=None,
                        subject=entry.subject or None,
                        text=entry.text,
                        url=None,
                    )
                )

        return (
            student,
            state,
            items,
            new_msg_ids,
            new_hw_keys,
            cleared_source_ids,
            today,
        )

    async def _run_homework_ai(
        self,
        student: Role,
        state: _StudentState,
        items: list[HomeworkSourceItem],
        new_msg_ids: set[int],
        new_hw_keys: set[str],
        cleared_source_ids: set[str],
        today: date,
    ) -> None:
        """Run AI extraction on prepared items and merge into persisted state."""
        ai_entity = self.homework_ai_entity_id
        if not ai_entity:
            return

        if not items:
            state.ai_processed_message_ids = (
                set(state.ai_processed_message_ids or ()) | new_msg_ids
            )
            state.ai_processed_homework_keys = (
                set(state.ai_processed_homework_keys or ()) | new_hw_keys
            )
            state.ai_homework_tasks = merge_and_prune_tasks(
                state.ai_homework_tasks, [], cleared_source_ids, today
            )
            return

        try:
            extracted = await async_extract_homework_tasks(
                self.hass, ai_entity, student.name, today, items
            )
        except HomeAssistantError as err:
            message = f"AI homework extraction for {student.name}: {err}"
            _LOGGER.warning("Could not run %s", message)
            self.partial_errors.append(message)
            return

        replaced_ids = {item.source_id for item in items} | cleared_source_ids
        merged = merge_and_prune_tasks(
            state.ai_homework_tasks, extracted, replaced_ids, today
        )
        if extracted and len(merged) >= 2:
            try:
                merged, state.dismissed_homework_ids = (
                    await async_deduplicate_homework_tasks(
                        self.hass,
                        ai_entity,
                        student.name,
                        today,
                        merged,
                        state.dismissed_homework_ids,
                    )
                )
            except HomeAssistantError as err:
                _LOGGER.warning(
                    "Could not deduplicate AI homework for %s: %s", student.name, err
                )
        state.ai_homework_tasks = merged
        state.ai_processed_message_ids = (
            set(state.ai_processed_message_ids or ()) | new_msg_ids
        )
        state.ai_processed_homework_keys = (
            set(state.ai_processed_homework_keys or ()) | new_hw_keys
        )
        state.ai_homework_last_analyzed = dt_util.utcnow()

    async def async_refresh_homework(
        self,
        user_id: str,
        *,
        reprocess_days: int | None = None,
    ) -> dict[str, Any]:
        """Refresh a student's homework summary on demand (e.g. from a schedule/action)."""
        student = self._student_role(user_id)
        state = self._states.get(user_id)
        if student is None or state is None:
            raise WilmaError(f"Unknown student: {user_id}")

        ai_entity = self.homework_ai_entity_id
        today = datetime.now(self.timezone).date()
        prepared: tuple[
            Role,
            _StudentState,
            list[HomeworkSourceItem],
            set[int],
            set[str],
            set[str],
            date,
        ] | None = None
        try:
            async with self._client_lock:
                client = await self._ensure_client()
                today = client.today()
                await self._update_messages(client, student, state)
                await self._update_overview(client, student, state)
                if ai_entity:
                    prepared = await self._prepare_homework_ai(
                        client, student, state, reprocess_days=reprocess_days
                    )
        except AuthenticationError:
            await self.async_close_client()
            raise

        if prepared is not None:
            p_student, p_state, items, msg_ids, hw_keys, cleared_ids, p_today = prepared
            if items:
                extracted = await async_extract_homework_tasks(
                    self.hass, ai_entity or "", p_student.name, p_today, items
                )
                replaced_ids = {item.source_id for item in items} | cleared_ids
                merged = merge_and_prune_tasks(
                    p_state.ai_homework_tasks, extracted, replaced_ids, p_today
                )
                if extracted and len(merged) >= 2:
                    try:
                        merged, p_state.dismissed_homework_ids = (
                            await async_deduplicate_homework_tasks(
                                self.hass,
                                ai_entity or "",
                                p_student.name,
                                p_today,
                                merged,
                                p_state.dismissed_homework_ids,
                            )
                        )
                    except HomeAssistantError as err:
                        _LOGGER.warning(
                            "Could not deduplicate AI homework for %s: %s",
                            p_student.name,
                            err,
                        )
                p_state.ai_homework_tasks = merged
                p_state.ai_processed_message_ids = (
                    set(p_state.ai_processed_message_ids or ()) | msg_ids
                )
                p_state.ai_processed_homework_keys = (
                    set(p_state.ai_processed_homework_keys or ()) | hw_keys
                )
                p_state.ai_homework_last_analyzed = dt_util.utcnow()
            else:
                p_state.ai_processed_message_ids = (
                    set(p_state.ai_processed_message_ids or ()) | msg_ids
                )
                p_state.ai_processed_homework_keys = (
                    set(p_state.ai_processed_homework_keys or ()) | hw_keys
                )
                p_state.ai_homework_tasks = merge_and_prune_tasks(
                    p_state.ai_homework_tasks, [], cleared_ids, p_today
                )

        await self._async_save()
        if self.data is not None:
            self.async_set_updated_data(
                WilmaData(
                    students={
                        s.user_id or "": self._student_data(s) for s in self.students
                    },
                    last_update=self.data.last_update,
                )
            )

        raw_tasks = (
            list(state.ai_homework_tasks)
            if ai_entity
            else self._fallback_homework_tasks(state, today)
        )
        tasks = _with_done_flags(raw_tasks, state.dismissed_homework_ids)
        summary = summarize_homework(tasks, today)
        return {
            ATTR_STUDENT_ID: user_id,
            ATTR_STUDENT_NAME: student.name,
            "ai_enabled": bool(ai_entity),
            "ai_task_entity_id": ai_entity,
            "last_analyzed": (
                state.ai_homework_last_analyzed.isoformat()
                if state.ai_homework_last_analyzed
                else None
            ),
            "tasks": tasks,
            **summary,
        }

    async def async_set_homework_status(
        self,
        user_id: str,
        task_id: str,
        *,
        done: bool = True,
    ) -> dict[str, Any]:
        """Mark a homework task as done/hidden (or restore it), persisted in HA storage."""
        student = self._student_role(user_id)
        state = self._states.get(user_id)
        if student is None or state is None:
            raise WilmaError(f"Unknown student: {user_id}")

        cleaned_id = task_id.strip()
        if done:
            state.dismissed_homework_ids.add(cleaned_id)
            if len(state.dismissed_homework_ids) > 500:
                # Keep active task IDs and drop oldest excess
                active_ids = {str(t.get("id") or "") for t in state.ai_homework_tasks}
                extras = sorted(state.dismissed_homework_ids - active_ids)
                for stale in extras[: len(state.dismissed_homework_ids) - 500]:
                    state.dismissed_homework_ids.discard(stale)
        else:
            state.dismissed_homework_ids.discard(cleaned_id)

        await self._async_save()
        if self.data is not None:
            self.async_set_updated_data(
                WilmaData(
                    students={
                        s.user_id or "": self._student_data(s) for s in self.students
                    },
                    last_update=self.data.last_update,
                )
            )

        today = datetime.now(self.timezone).date()
        raw_tasks = (
            list(state.ai_homework_tasks)
            if self.homework_ai_entity_id
            else self._fallback_homework_tasks(state, today)
        )
        tasks = _with_done_flags(raw_tasks, state.dismissed_homework_ids)
        summary = summarize_homework(tasks, today)
        return {
            ATTR_STUDENT_ID: user_id,
            ATTR_STUDENT_NAME: student.name,
            "task_id": cleaned_id,
            "done": done,
            **summary,
        }

    async def _async_save(self) -> None:
        data: dict[str, Any] = {
            "students": {
                user_id: state.to_store() for user_id, state in self._states.items()
            }
        }
        await self.store.async_save(data)

    async def async_close_client(self) -> None:
        """Close the Wilma client."""
        if self.client:
            try:
                await self.client.close()
            finally:
                self.client = None
