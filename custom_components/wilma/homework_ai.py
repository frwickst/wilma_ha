"""AI-powered homework extraction using Home Assistant's generic ai_task service."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import (
    HOMEWORK_DEDUP_LOOKBACK_DAYS,
    HOMEWORK_TASK_RETENTION_DAYS,
    MAX_HOMEWORK_TASKS,
    MAX_LIST_TEXT_LENGTH,
)

AI_TASK_DOMAIN = "ai_task"
AI_TASK_SERVICE_GENERATE_DATA = "generate_data"
MAX_PROMPT_ITEM_CHARS = 1500
MAX_AI_ITEMS_PER_CALL = 8
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


@dataclass(frozen=True)
class HomeworkSourceItem:
    """A single Wilma message or lesson-diary homework entry to analyze."""

    source: str  # "message" | "homework"
    source_id: str
    posted_date: str | None
    title: str
    sender: str | None
    subject: str | None
    text: str
    url: str | None = None


def _clip(text: str | None, limit: int) -> str:
    if not text:
        return ""
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _valid_iso_date(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text.lower() in {"null", "none", "unknown"}:
        return None
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None


def _build_prompt(
    student_name: str, today: date, items: list[HomeworkSourceItem]
) -> str:
    iso_year, iso_week, _ = today.isocalendar()
    weekday = today.strftime("%A")
    payload = [
        {
            "source_id": item.source_id,
            "source": item.source,
            "posted_date": item.posted_date,
            "subject": item.subject,
            "title": item.title,
            "sender": item.sender,
            "text": _clip(item.text, MAX_PROMPT_ITEM_CHARS),
        }
        for item in items
    ]
    return (
        f"You extract school homework and home tasks for student {student_name} "
        "from Wilma school messages and lesson-diary homework entries.\n"
        f"Today is {today.isoformat()} ({weekday}, ISO week {iso_week} of {iso_year}).\n\n"
        "Rules:\n"
        "1. Extract ONLY actual school homework, study tasks, exam prep, reading/song/vocabulary "
        "assignments, forms to sign, or items the student must bring, assigned by a teacher.\n"
        "2. Ignore messages sent by parents/guardians, conversational replies without new "
        "teacher-assigned homework, thank-you notes, or purely informational notices.\n"
        "3. A single message or entry may contain multiple tasks for different days; "
        "output one object per distinct task.\n"
        "4. Resolve relative dates (like 'imorgon', 'huomenna', 'v. 49 tisdag', "
        "'torsdag 19.11', 'next Monday') to YYYY-MM-DD using posted_date and today's calendar. "
        "If no due date can be determined, set due_date to null.\n"
        "5. Keep subject and task concise and in the original language of the item.\n"
        "6. Output ONLY a JSON array in tasks_json, with each element having keys: "
        'source_id (string matching the input), due_date ("YYYY-MM-DD" or null), '
        "subject (string), task (string). Return [] if there are no tasks.\n\n"
        f"Items:\n{json.dumps(payload, ensure_ascii=False)}"
    )


def _extract_raw_tasks(response: Any) -> list[dict[str, Any]]:
    """Parse task dicts from an ai_task.generate_data service response."""
    data = response.get("data") if isinstance(response, dict) else response
    if isinstance(data, dict) and "tasks_json" in data:
        raw = data["tasks_json"]
    elif isinstance(data, dict) and "tasks" in data:
        raw = data["tasks"]
    else:
        raw = data

    parsed: Any = raw
    if isinstance(raw, str):
        stripped = _FENCE_RE.sub("", raw.strip()).strip()
        if not stripped:
            return []
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            start = stripped.find("[")
            end = stripped.rfind("]")
            if start != -1 and end > start:
                parsed = json.loads(stripped[start : end + 1])
            else:
                raise

    if isinstance(parsed, dict) and isinstance(parsed.get("tasks"), list):
        parsed = parsed["tasks"]
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


async def _extract_batch(
    hass: HomeAssistant,
    ai_task_entity_id: str,
    student_name: str,
    today: date,
    items: list[HomeworkSourceItem],
) -> list[dict[str, Any]]:
    service_data: dict[str, Any] = {
        "task_name": f"wilma_homework_{student_name.lower().replace(' ', '_')}",
        "entity_id": ai_task_entity_id,
        "instructions": _build_prompt(student_name, today, items),
        "structure": {
            "tasks_json": {
                "description": (
                    "JSON array of extracted homework tasks. Each item has keys "
                    "source_id (string), due_date (YYYY-MM-DD or null), "
                    "subject (string), and task (string). Return [] if none."
                ),
                "required": True,
                "selector": {"text": {"multiline": True}},
            }
        },
    }
    response = await hass.services.async_call(
        AI_TASK_DOMAIN,
        AI_TASK_SERVICE_GENERATE_DATA,
        service_data,
        blocking=True,
        return_response=True,
    )

    try:
        raw_tasks = _extract_raw_tasks(response)
    except (ValueError, TypeError, json.JSONDecodeError) as err:
        raise HomeAssistantError(
            f"AI task returned unreadable homework JSON: {err}"
        ) from err

    by_source = {item.source_id: item for item in items}
    extracted: list[dict[str, Any]] = []
    per_source_index: dict[str, int] = {}
    for entry in raw_tasks:
        task_text = _clip(str(entry.get("task") or ""), MAX_LIST_TEXT_LENGTH)
        if not task_text:
            continue
        source_id = str(entry.get("source_id") or "")
        origin = by_source.get(source_id)
        if origin is None:
            # If only one item was sent, attribute safely to it; else skip unknown IDs
            if len(items) == 1:
                origin = items[0]
            else:
                continue

        idx = per_source_index.get(origin.source_id, 0)
        per_source_index[origin.source_id] = idx + 1
        subject = str(entry.get("subject") or origin.subject or "").strip()
        due_date = _valid_iso_date(entry.get("due_date"))
        extracted.append(
            {
                "id": f"{origin.source}:{origin.source_id}:{idx}",
                "due_date": due_date,
                "subject": subject,
                "task": task_text,
                "source": origin.source,
                "source_id": origin.source_id,
                "source_date": origin.posted_date,
                "source_title": origin.title,
                "source_sender": origin.sender,
                "url": origin.url,
            }
        )
    return extracted


async def async_extract_homework_tasks(
    hass: HomeAssistant,
    ai_task_entity_id: str,
    student_name: str,
    today: date,
    items: list[HomeworkSourceItem],
) -> list[dict[str, Any]]:
    """Call Home Assistant's generic ai_task.generate_data to extract homework tasks."""
    if not items:
        return []

    if not hass.services.has_service(AI_TASK_DOMAIN, AI_TASK_SERVICE_GENERATE_DATA):
        raise HomeAssistantError(
            "Home Assistant's ai_task integration is not available"
        )

    extracted: list[dict[str, Any]] = []
    for offset in range(0, len(items), MAX_AI_ITEMS_PER_CALL):
        chunk = items[offset : offset + MAX_AI_ITEMS_PER_CALL]
        extracted.extend(
            await _extract_batch(hass, ai_task_entity_id, student_name, today, chunk)
        )
    return extracted


def _in_dedup_window(task: dict[str, Any], today: date) -> bool:
    """True for all upcoming tasks and tasks/undated items from the last week."""
    cutoff = (today - timedelta(days=HOMEWORK_DEDUP_LOOKBACK_DAYS)).isoformat()
    due = task.get("due_date")
    if isinstance(due, str) and due:
        return due >= cutoff
    source_date = task.get("source_date")
    if isinstance(source_date, str) and source_date:
        return source_date >= cutoff
    return True


def _build_dedup_prompt(
    student_name: str, today: date, candidates: list[dict[str, Any]]
) -> str:
    payload = [
        {
            "id": task.get("id"),
            "due_date": task.get("due_date"),
            "subject": task.get("subject"),
            "task": task.get("task"),
            "source": task.get("source"),
            "source_date": task.get("source_date"),
            "source_title": task.get("source_title"),
        }
        for task in candidates
    ]
    return (
        f"You deduplicate school homework and event tasks for student {student_name}.\n"
        f"Today is {today.isoformat()}.\n\n"
        "Rules:\n"
        "1. Find groups of tasks that clearly refer to the EXACT same assignment, event, "
        "or reminder (for example, the same Christmas party or reading assignment appearing "
        "in both a Wilma message and a lesson-diary entry, or a reminder repeating an earlier message).\n"
        "2. Do NOT merge distinct tasks even if they share the same day or subject.\n"
        "3. For each duplicate group, choose one keep_id (prefer the one with a resolved due_date "
        "or more complete details) and list the redundant IDs in drop_ids.\n"
        "4. Combine the clearest concise description in task, keep the resolved due_date "
        '(YYYY-MM-DD or null), and keep the best subject in the original language.\n'
        "5. Output ONLY a JSON array in merges_json of objects with keys: "
        'keep_id (string), drop_ids (array of strings), due_date ("YYYY-MM-DD" or null), '
        "subject (string), task (string). Return [] if there are no duplicates.\n\n"
        f"Tasks:\n{json.dumps(payload, ensure_ascii=False)}"
    )


def _extract_raw_merges(response: Any) -> list[dict[str, Any]]:
    data = response.get("data") if isinstance(response, dict) else response
    if isinstance(data, dict) and "merges_json" in data:
        raw = data["merges_json"]
    elif isinstance(data, dict) and "merges" in data:
        raw = data["merges"]
    else:
        raw = data

    parsed: Any = raw
    if isinstance(raw, str):
        stripped = _FENCE_RE.sub("", raw.strip()).strip()
        if not stripped:
            return []
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            start = stripped.find("[")
            end = stripped.rfind("]")
            if start != -1 and end > start:
                parsed = json.loads(stripped[start : end + 1])
            else:
                raise

    if isinstance(parsed, dict) and isinstance(parsed.get("merges"), list):
        parsed = parsed["merges"]
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


async def async_deduplicate_homework_tasks(
    hass: HomeAssistant,
    ai_task_entity_id: str,
    student_name: str,
    today: date,
    tasks: list[dict[str, Any]],
    dismissed_ids: set[str],
) -> tuple[list[dict[str, Any]], set[str]]:
    """Merge duplicate upcoming and past-week tasks via ai_task, preserving check-offs."""
    candidates = [task for task in tasks if _in_dedup_window(task, today)]
    if len(candidates) < 2:
        return tasks, dismissed_ids

    if not hass.services.has_service(AI_TASK_DOMAIN, AI_TASK_SERVICE_GENERATE_DATA):
        return tasks, dismissed_ids

    service_data: dict[str, Any] = {
        "task_name": f"wilma_homework_dedup_{student_name.lower().replace(' ', '_')}",
        "entity_id": ai_task_entity_id,
        "instructions": _build_dedup_prompt(student_name, today, candidates),
        "structure": {
            "merges_json": {
                "description": (
                    "JSON array of duplicate-task merges. Each object has keep_id (string), "
                    "drop_ids (array of strings), due_date (YYYY-MM-DD or null), "
                    "subject (string), and task (string). Return [] if no duplicates."
                ),
                "required": True,
                "selector": {"text": {"multiline": True}},
            }
        },
    }
    response = await hass.services.async_call(
        AI_TASK_DOMAIN,
        AI_TASK_SERVICE_GENERATE_DATA,
        service_data,
        blocking=True,
        return_response=True,
    )

    try:
        merges = _extract_raw_merges(response)
    except (ValueError, TypeError, json.JSONDecodeError) as err:
        raise HomeAssistantError(
            f"AI task returned unreadable deduplication JSON: {err}"
        ) from err

    if not merges:
        return tasks, dismissed_ids

    candidate_ids = {str(t.get("id") or "") for t in candidates}
    by_id: dict[str, dict[str, Any]] = {
        str(t.get("id") or ""): dict(t) for t in tasks if t.get("id")
    }
    dropped: set[str] = set()
    updated_dismissed = set(dismissed_ids)

    for merge in merges:
        keep_id = str(merge.get("keep_id") or "")
        if not keep_id or keep_id not in candidate_ids or keep_id in dropped:
            continue
        raw_drops = merge.get("drop_ids")
        if not isinstance(raw_drops, list):
            continue
        valid_drops = [
            str(did)
            for did in raw_drops
            if str(did) in candidate_ids and str(did) != keep_id and str(did) not in dropped
        ]
        if not valid_drops:
            continue

        kept = by_id[keep_id]
        merged_text = _clip(str(merge.get("task") or ""), MAX_LIST_TEXT_LENGTH)
        if merged_text:
            kept["task"] = merged_text
        merged_subject = str(merge.get("subject") or "").strip()
        if merged_subject:
            kept["subject"] = merged_subject
        merged_due = _valid_iso_date(merge.get("due_date"))
        if merged_due is not None:
            kept["due_date"] = merged_due

        for drop_id in valid_drops:
            dropped_task = by_id.get(drop_id)
            if dropped_task:
                # Preserve a Wilma message link if the kept task didn't have one
                if not kept.get("url") and dropped_task.get("url"):
                    kept["url"] = dropped_task["url"]
                if not kept.get("due_date") and dropped_task.get("due_date"):
                    kept["due_date"] = dropped_task["due_date"]
            if drop_id in updated_dismissed:
                updated_dismissed.add(keep_id)
            dropped.add(drop_id)

    remaining = [task for tid, task in by_id.items() if tid not in dropped]
    ordered = sorted(remaining, key=_task_sort_key)
    return ordered[:MAX_HOMEWORK_TASKS], updated_dismissed


def _task_sort_key(task: dict[str, Any]) -> tuple[int, str, str, str]:
    due = task.get("due_date")
    source_date = str(task.get("source_date") or "")
    if isinstance(due, str) and due:
        return (0, due, str(task.get("subject") or "").casefold(), str(task.get("id") or ""))
    return (1, source_date, str(task.get("subject") or "").casefold(), str(task.get("id") or ""))


def merge_and_prune_tasks(
    existing: list[dict[str, Any]],
    new_tasks: list[dict[str, Any]],
    replaced_source_ids: set[str],
    today: date,
) -> list[dict[str, Any]]:
    """Merge extracted tasks, replace reprocessed sources, and prune stale ones."""
    cutoff = (today - timedelta(days=HOMEWORK_TASK_RETENTION_DAYS)).isoformat()
    kept = [
        task
        for task in existing
        if isinstance(task, dict)
        and str(task.get("source_id") or "") not in replaced_source_ids
    ]
    by_id: dict[str, dict[str, Any]] = {}
    for task in [*kept, *new_tasks]:
        task_id = str(task.get("id") or "")
        if not task_id:
            continue
        due = task.get("due_date")
        ref_date = due if isinstance(due, str) and due else task.get("source_date")
        if isinstance(ref_date, str) and ref_date and ref_date < cutoff:
            continue
        by_id[task_id] = task

    ordered = sorted(by_id.values(), key=_task_sort_key)
    return ordered[:MAX_HOMEWORK_TASKS]


def is_upcoming_task(task: dict[str, Any], today: date) -> bool:
    """Whether an active (not done) task counts as currently upcoming."""
    if task.get("done"):
        return False
    today_iso = today.isoformat()
    due = task.get("due_date")
    if isinstance(due, str) and due:
        return due >= today_iso
    # Undated tasks count as active while recently posted
    source_date = task.get("source_date")
    if isinstance(source_date, str) and source_date:
        cutoff = (today - timedelta(days=HOMEWORK_TASK_RETENTION_DAYS)).isoformat()
        return source_date >= cutoff
    return True


def summarize_homework(
    tasks: list[dict[str, Any]], today: date
) -> dict[str, Any]:
    """Compute counts and a clean day-by-day markdown summary for notifications/UI."""
    today_iso = today.isoformat()
    tomorrow_iso = (today + timedelta(days=1)).isoformat()

    active = [t for t in tasks if not t.get("done")]
    today_count = sum(1 for t in active if t.get("due_date") == today_iso)
    tomorrow_count = sum(1 for t in active if t.get("due_date") == tomorrow_iso)
    upcoming = [t for t in active if is_upcoming_task(t, today)]

    grouped: dict[str, list[dict[str, Any]]] = {}
    for task in upcoming:
        key = str(task.get("due_date") or "unscheduled")
        grouped.setdefault(key, []).append(task)

    lines: list[str] = []
    for day_key, day_tasks in grouped.items():
        if day_key == today_iso:
            heading = f"Today ({day_key})"
        elif day_key == tomorrow_iso:
            heading = f"Tomorrow ({day_key})"
        elif day_key == "unscheduled":
            heading = "No due date"
        else:
            heading = day_key
        lines.append(f"**{heading}**")
        for task in day_tasks:
            subject = f"{task['subject']}: " if task.get("subject") else ""
            lines.append(f"- {subject}{task.get('task', '')}")
        lines.append("")

    return {
        "today_count": today_count,
        "tomorrow_count": tomorrow_count,
        "upcoming_count": len(upcoming),
        "summary_markdown": "\n".join(lines).strip(),
    }
