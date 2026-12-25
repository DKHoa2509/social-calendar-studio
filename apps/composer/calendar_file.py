"""Read and validate a content calendar file. Writes nothing: see calendar_import."""

import zoneinfo
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator

from apps.composer.models import PlatformPost, Post
from apps.credentials.models import PlatformCredential

# JSON key read for each field; the command's --map option overrides them.
DEFAULT_KEYS = {
    "id": "id",
    "scheduled_at": "scheduled_at",
    "category": "category",
    "channels": "channels",
    "format": "format",
    "title": "title",
    "caption": "caption",
    "images": "images",
    "video": "video",
    "state": "state",
    "links": "links",
}

Status = PlatformPost.Status
STATE_TO_STATUS = {
    "planned": Status.DRAFT,
    "past": Status.DRAFT,
    "ready": Status.PENDING_CLIENT,
    "published": Status.PUBLISHED,
}

_PLATFORMS = {label.lower(): value for value, label in PlatformCredential.Platform.choices} | {
    value: value for value, _label in PlatformCredential.Platform.choices
}
_check_link = URLValidator(schemes=["https"])


class CalendarImportError(ValueError):
    """The file cannot be imported. The message lists every problem found."""


@dataclass
class Row:
    id: str
    scheduled_at: datetime
    status: str
    category: str = ""
    label: str = ""
    title: str = ""
    caption: str = ""
    platforms: list[str] = field(default_factory=list)
    images: list[Path] = field(default_factory=list)
    video: Path | None = None
    links: dict[str, str] = field(default_factory=dict)


def _text(value):
    return str(value).strip() if value is not None else ""


def _parse_row(raw, keys, base_dir, tz):
    def get(name):
        return raw.get(keys[name])

    def path(value):
        found = Path(value) if Path(value).is_absolute() else base_dir / value
        if not found.is_file():
            raise ValueError(f"file not found: {found}")
        return found

    row_id = _text(get("id"))
    if not row_id:
        raise ValueError(f"missing {keys['id']}")
    state = _text(get("state")) or "planned"
    if state not in STATE_TO_STATUS:
        raise ValueError(f"unknown state {state!r}, expected one of {', '.join(STATE_TO_STATUS)}")
    try:
        when = datetime.fromisoformat(_text(get("scheduled_at")))
    except ValueError:
        raise ValueError(f"{keys['scheduled_at']} is not an ISO date and time") from None

    platforms, other = [], []
    for channel in get("channels") or []:
        platform = _PLATFORMS.get(_text(channel).lower())
        if platform is None:
            other.append(_text(channel))
        elif platform not in platforms:
            platforms.append(platform)
    links = {}
    for channel, link in (get("links") or {}).items():
        platform = _PLATFORMS.get(_text(channel).lower())
        if platform not in platforms:
            raise ValueError(f"link for {channel!r}, which is not one of the post's channels")
        try:
            _check_link(link)
        except ValidationError:
            raise ValueError(f"link for {channel!r} is not an https address") from None
        links[platform] = link

    title = _text(get("title"))
    if len(title) > Post._meta.get_field("title").max_length:
        raise ValueError("title is too long")
    label = " · ".join(filter(None, [_text(get("format")), *other]))
    return Row(
        id=row_id,
        scheduled_at=when if when.tzinfo else when.replace(tzinfo=tz),
        # A link is proof the post is live, whatever the row's own state says.
        status=Status.PUBLISHED if links else STATE_TO_STATUS[state],
        category=_text(get("category"))[:100],
        label=label[: Post._meta.get_field("client_label").max_length],
        title=title,
        caption=_text(get("caption")),
        platforms=platforms,
        images=[path(p) for p in get("images") or []],
        video=path(get("video")) if get("video") else None,
        links=links,
    )


def parse_rows(items, *, base_dir, workspace, keys=None):
    """Validate the whole file before anything is written."""
    keys = DEFAULT_KEYS | (keys or {})
    if not isinstance(items, list):
        raise CalendarImportError("The file must hold a JSON list of posts.")
    tz = zoneinfo.ZoneInfo(workspace.effective_timezone or "UTC")
    rows, problems = [], []
    for number, raw in enumerate(items, 1):
        try:
            if not isinstance(raw, dict):
                raise ValueError("not an object")
            rows.append(_parse_row(raw, keys, base_dir, tz))
        except (ValueError, TypeError, AttributeError) as exc:
            name = raw.get(keys["id"]) if isinstance(raw, dict) else None
            problems.append(f"#{number} ({name or 'no id'}): {exc}")
    problems += [f"id used {n} times: {i}" for i, n in Counter(r.id for r in rows).items() if n > 1]
    if problems:
        raise CalendarImportError("\n".join(problems))
    return rows
