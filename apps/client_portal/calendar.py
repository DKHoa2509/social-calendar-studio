"""What a client sees on the portal calendar: which posts, on which days, in what state."""

import calendar as month_calendar
import zoneinfo
from dataclasses import dataclass
from datetime import date, datetime, time

from django.db.models import Q
from django.utils import timezone

from apps.composer.models import ContentCategory, Post
from apps.composer.services import annotate_channel_media

# Editorial states a client may see without the team sharing the post explicitly.
CLIENT_STATUSES = ("pending_client", "approved", "on_hold", "scheduled", "publishing", "published")


@dataclass(frozen=True)
class ClientStatus:
    """A state worded for the client. ``tone`` picks the badge colour in the template."""

    key: str
    label: str
    tone: str


REVIEW = ClientStatus("review", "Needs your review", "amber")
CHANGES = ClientStatus("changes", "Changes requested", "orange")
REJECTED = ClientStatus("rejected", "Rejected", "red")
ON_HOLD = ClientStatus("on_hold", "On hold", "violet")
APPROVED = ClientStatus("approved", "Approved", "teal")
SCHEDULED = ClientStatus("scheduled", "Scheduled", "blue")
PUBLISHED = ClientStatus("published", "Published", "green")
PASSED = ClientStatus("passed", "Date passed", "gray")
PLANNED = ClientStatus("planned", "Planned", "gray")

# First match wins, so a channel that needs the client is never hidden by its siblings.
_STATUS_ORDER = (
    ("pending_client", REVIEW),
    ("changes_requested", CHANGES),
    ("rejected", REJECTED),
    ("on_hold", ON_HOLD),
    ("approved", APPROVED),
    ("scheduled", SCHEDULED),
    ("publishing", SCHEDULED),
    ("published", PUBLISHED),
)


def portal_timezone(workspace):
    return zoneinfo.ZoneInfo(workspace.effective_timezone or "UTC")


def client_posts(workspace, user):
    """Posts of ``workspace`` this client may open. Internal drafts are not among them."""
    return (
        Post.objects.for_workspace(workspace.id)
        .filter(
            Q(client_visible=True)
            | Q(platform_posts__status__in=CLIENT_STATUSES)
            # A post the client sent back stays readable while the team reworks it.
            | Q(approval_actions__user=user)
        )
        .distinct()
    )


def client_status(post, now):
    statuses = {pp.status for pp in post.platform_posts.all()}
    for status, shown in _STATUS_ORDER:
        if status in statuses:
            return shown
    return PASSED if post.scheduled_at and post.scheduled_at < now else PLANNED


def prepare_posts(posts, workspace):
    """Attach the attributes the calendar templates read."""
    now = timezone.now()
    annotate_channel_media(posts, workspace)
    for post in posts:
        post.shown_status = client_status(post, now)
        # A post dated in the past will not get its picture any more.
        post.media_is_late = bool(post.scheduled_at and post.scheduled_at < now)
    return posts


def with_calendar_relations(posts):
    return posts.select_related("category").prefetch_related(
        "platform_posts__social_account", "media_attachments__media_asset"
    )


def categories_for(workspace, user):
    """Categories that have at least one post this client may open."""
    ids = client_posts(workspace, user).filter(category__isnull=False).values("category_id")
    return ContentCategory.objects.for_workspace(workspace.id).filter(id__in=ids).order_by("position", "name")


def parse_month(raw, today):
    try:
        return datetime.strptime(raw or "", "%Y-%m").date()
    except ValueError:
        return today.replace(day=1)


def _shift_month(first, months):
    index = first.year * 12 + first.month - 1 + months
    if not date.min.year * 12 <= index < (date.max.year + 1) * 12:
        return None
    return date(index // 12, index % 12 + 1, 1)


def build_month(posts, month, tz, today, selected_raw):
    """Weeks of day cells for ``month`` plus the selected day.

    The selected day is the requested one when it lies in the month, else today if it
    has posts, else the first day waiting for the client, else the first with a post.
    """
    by_day = {}
    for post in posts:
        by_day.setdefault(post.scheduled_at.astimezone(tz).date(), []).append(post)

    try:
        selected = date.fromisoformat(selected_raw or "")
    except ValueError:
        selected = None
    in_month = [day for day in sorted(by_day) if (day.year, day.month) == (month.year, month.month)]
    if selected is None or (selected.year, selected.month) != (month.year, month.month):
        waiting = [day for day in in_month if any(p.shown_status is REVIEW for p in by_day[day])]
        is_current_month = (today.year, today.month) == (month.year, month.month)
        if is_current_month and (today in by_day or not in_month):
            selected = today
        else:
            upcoming = [day for day in waiting if day >= today]
            selected = next(iter(upcoming or waiting or in_month), month)

    days_in_month = month_calendar.monthrange(month.year, month.month)[1]
    # Weekday offset, Sunday first; blanks are None so date.max/min cannot overflow.
    lead = (month.weekday() - month_calendar.SUNDAY) % 7
    cells = [None] * lead
    for number in range(1, days_in_month + 1):
        day = month.replace(day=number)
        items = by_day.get(day, [])
        cells.append(
            {
                "date": day,
                "posts": items,
                "lead": next((p for p in items if p.lead_media_asset), items[0] if items else None),
                "more": max(len(items) - 1, 0),
                "needs_review": any(p.shown_status is REVIEW for p in items),
                "is_today": day == today,
                "is_selected": day == selected,
            }
        )
    cells += [None] * (-len(cells) % 7)
    return {
        "weeks": [cells[i : i + 7] for i in range(0, len(cells), 7)],
        "selected": selected,
        "selected_posts": by_day.get(selected, []),
        "previous": _shift_month(month, -1),
        "next": _shift_month(month, 1),
    }


def month_bounds(month, tz):
    """UTC-aware start and end of ``month`` as the workspace's clock sees it."""
    days = month_calendar.monthrange(month.year, month.month)[1]
    start = datetime.combine(month, time.min, tzinfo=tz)
    last = datetime.combine(month.replace(day=days), time.max, tzinfo=tz)
    return start, last


def next_to_review(workspace, user, after, category=None):
    """The next post waiting for this client, by date, wrapping round to the earliest one.

    Stays within ``category`` when the client is working through a filtered calendar.
    """
    waiting = (
        client_posts(workspace, user)
        .filter(platform_posts__status="pending_client")
        .exclude(pk=after.pk)
        .order_by("scheduled_at", "id")
    )
    if category:
        waiting = waiting.filter(category=category)
    if after.scheduled_at:
        later = waiting.filter(scheduled_at__gte=after.scheduled_at).first()
        if later:
            return later
    return waiting.first()
