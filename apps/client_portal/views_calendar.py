"""Client portal calendar: a month of posts, and one post at a time."""

from urllib.parse import urlencode
from uuid import UUID

from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.http import require_GET

from .calendar import (
    REVIEW,
    build_month,
    categories_for,
    client_posts,
    month_bounds,
    next_to_review,
    parse_month,
    portal_timezone,
    prepare_posts,
    with_calendar_relations,
)
from .decorators import portal_auth_required


def _selected_category(request, categories):
    try:
        wanted = UUID(request.GET.get("category", ""))
    except ValueError:
        return None
    return next((c for c in categories if c.id == wanted), None)


@portal_auth_required
@require_GET
def portal_calendar(request):
    """Month grid with thumbnails, filtered by category, and the selected day's posts."""
    workspace = request.portal_workspace
    tz = portal_timezone(workspace)
    today = timezone.now().astimezone(tz).date()
    month = parse_month(request.GET.get("month"), today)
    categories = list(categories_for(workspace, request.user))
    category = _selected_category(request, categories)

    posts = with_calendar_relations(client_posts(workspace, request.user)).filter(
        scheduled_at__range=month_bounds(month, tz)
    )
    if category:
        posts = posts.filter(category=category)
    posts = prepare_posts(list(posts.order_by("scheduled_at", "id")), workspace)

    return render(
        request,
        "client_portal/calendar.html",
        {
            "workspace": workspace,
            "portal_tz": tz,
            "month": month,
            "categories": categories,
            "category": category,
            # Appended to every calendar link so the filter survives navigation.
            "filter_query": f"&{urlencode({'category': category.id})}" if category else "",
            "review_count": sum(p.shown_status is REVIEW for p in posts),
            "post_count": len(posts),
            **build_month(posts, month, tz, today, request.GET.get("day")),
        },
    )


@portal_auth_required
@require_GET
def portal_calendar_post(request, post_id):
    """One post: media, caption, date, and the client's decision."""
    workspace = request.portal_workspace
    post = get_object_or_404(with_calendar_relations(client_posts(workspace, request.user)), pk=post_id)
    prepare_posts([post], workspace)
    tz = portal_timezone(workspace)

    media_groups = post.channel_media or [
        {"channels": "", "assets": [pm.media_asset for pm in post.media_attachments.all()], "own": False}
    ]
    category = _selected_category(request, [post.category] if post.category else [])
    return render(
        request,
        "client_portal/calendar_post.html",
        {
            "workspace": workspace,
            "portal_tz": tz,
            "post": post,
            "post_day": post.scheduled_at.astimezone(tz).date() if post.scheduled_at else None,
            "media_groups": [group for group in media_groups if group["assets"]],
            "live_links": [pp for pp in post.platform_posts.all() if pp.status == "published" and pp.permalink],
            "my_last_action": post.approval_actions.filter(user=request.user).first(),
            "next_post": next_to_review(workspace, request.user, post, category),
            "category": category,
            "filter_query": f"&{urlencode({'category': category.id})}" if category else "",
        },
    )
