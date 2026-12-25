"""The client's month calendar and single-post page."""

import re
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.approvals.models import ApprovalAction
from apps.client_portal.models import MagicLinkToken
from apps.composer.models import ContentCategory, PlatformPost, Post
from apps.members.models import WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db
CHICAGO = ZoneInfo("America/Chicago")


@pytest.fixture
def workspace():
    org = Organization.objects.create(name="Test Org")
    return Workspace.objects.create(organization=org, name="Test Workspace", timezone="America/Chicago")


@pytest.fixture
def client_user(workspace):
    # Never accepted the app's terms: clients only ever open their link.
    user = User.objects.create_user(email="client@example.com")
    WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role="client")
    return user


@pytest.fixture
def link(workspace, client_user):
    token = MagicLinkToken.objects.create(user=client_user, workspace=workspace).token
    return reverse("client_portal:magic_link_entry", args=[token])


@pytest.fixture
def portal(client, link):
    client.post(link)
    return client


def make_post(workspace, *statuses, when=datetime(2030, 3, 5, 10, tzinfo=CHICAGO), **fields):
    post = Post.objects.create(workspace=workspace, scheduled_at=when, **fields)
    for number, status in enumerate(statuses):
        platform = ("facebook", "instagram")[number]
        account, _ = SocialAccount.objects.get_or_create(
            workspace=workspace, platform=platform, account_platform_id=platform, account_name=platform
        )
        PlatformPost.objects.create(post=post, social_account=account, status=status)
    return post


def month(portal, **query):
    return portal.get(reverse("client_portal:calendar"), {"month": "2030-03", **query})


def open_post(portal, post):
    return portal.get(reverse("client_portal:calendar_post", args=[post.id]))


def test_the_link_opens_the_calendar_without_a_terms_page(client, link):
    response = client.post(link, follow=True)
    assert response.redirect_chain == [(reverse("client_portal:calendar"), 302)]
    assert response.status_code == 200


def test_the_terms_page_still_guards_the_rest_of_the_app(portal, workspace):
    response = portal.get(reverse("composer:compose", args=[workspace.id]))
    assert response.url == reverse("accounts:accept_terms")


def test_tapping_the_used_link_again_goes_back_in(portal, link):
    assert portal.get(link).url == reverse("client_portal:calendar")


def test_a_used_link_is_dead_for_anyone_else(portal, link, django_user_model, client_user):
    from django.test import Client

    assert Client().get(link).url == reverse("client_portal:magic_link_expired")
    other = django_user_model.objects.create_user(email="other@example.com", tos_accepted_at=timezone.now())
    stranger = Client()
    stranger.force_login(other)
    assert stranger.get(link).url == reverse("client_portal:magic_link_expired")


def test_confirm_button_uses_a_colour_the_page_defines(client, link):
    assert "--brand-primary" not in client.get(link).content.decode()


def test_calendar_places_posts_by_workspace_time(portal, workspace):
    # 11:30 pm on the 5th in Chicago is already the 6th in UTC.
    make_post(workspace, "pending_client", when=datetime(2030, 3, 5, 23, 30, tzinfo=CHICAGO), title="Late post")
    page = month(portal, day="2030-03-05").content.decode()
    assert "Late post" in page
    assert "11:30 PM" in page
    assert "Late post" not in month(portal, day="2030-03-06").content.decode()


def test_month_opens_on_the_first_day_that_needs_the_client(portal, workspace):
    make_post(workspace, "approved", when=datetime(2030, 3, 2, 9, tzinfo=CHICAGO))
    make_post(workspace, "pending_client", when=datetime(2030, 3, 9, 9, tzinfo=CHICAGO))
    assert month(portal).context["selected"].day == 9


def test_grid_starts_on_sunday_and_covers_the_month(portal):
    weeks = month(portal).context["weeks"]
    # 1 March 2030 is a Friday.
    assert weeks[0][:5] == [None] * 5
    assert weeks[0][5]["date"].day == 1
    assert [c["date"].day for week in weeks for c in week if c] == list(range(1, 32))
    assert all(len(week) == 7 for week in weeks)


@pytest.mark.parametrize("raw", ["nope", "2030-13", "", "0001-01", "9999-12"])
def test_odd_months_do_not_break_the_page(portal, raw):
    assert portal.get(reverse("client_portal:calendar"), {"month": raw, "day": "x", "category": "y"}).status_code == 200


def test_category_filter(portal, workspace):
    north, south = (ContentCategory.objects.create(workspace=workspace, name=n) for n in ("North", "South"))
    make_post(workspace, "pending_client", title="North post", category=north)
    make_post(workspace, "pending_client", title="South post", category=south)
    page = month(portal, category=str(north.id), day="2030-03-05")
    assert "North post" in page.content.decode()
    assert "South post" not in page.content.decode()
    assert f"&category={north.id}" in page.content.decode().replace("&amp;", "&")


def test_categories_of_internal_posts_are_not_listed(portal, workspace):
    make_post(workspace, "draft", category=ContentCategory.objects.create(workspace=workspace, name="Secret launch"))
    assert "Secret launch" not in month(portal).content.decode()


@pytest.mark.parametrize("status", ["draft", "pending_review", "changes_requested", "failed"])
def test_internal_posts_stay_hidden(portal, workspace, status):
    post = make_post(workspace, status, title="Internal only")
    assert "Internal only" not in month(portal, day="2030-03-05").content.decode()
    assert open_post(portal, post).status_code == 404


def test_shared_topic_is_visible_but_not_decidable(portal, workspace):
    post = make_post(workspace, "draft", title="Topic", client_visible=True, internal_notes="for the team only")
    page = open_post(portal, post).content.decode()
    assert "Planned" in page
    assert "Image coming soon" in page
    assert "for the team only" not in page
    assert reverse("client_portal:approve", args=[post.id]) not in page


def test_posts_of_another_workspace_are_not_reachable(portal, workspace):
    other = Workspace.objects.create(organization=workspace.organization, name="Other")
    assert open_post(portal, make_post(other, "pending_client")).status_code == 404


def test_post_shows_local_time_and_channels(portal, workspace):
    page = open_post(portal, make_post(workspace, "pending_client", "pending_client", caption="Hi")).content.decode()
    assert "Tue, Mar 5, 2030 · 10:00 AM CST" in page
    assert re.search(r"Facebook,\s*Instagram", page)


def test_request_changes_keeps_the_post_and_the_note_readable(portal, workspace, client_user):
    post = make_post(workspace, "pending_client", caption="Hi")
    portal.post(reverse("client_portal:request_changes", args=[post.id]), {"comment": "Brighter photo please"})
    page = open_post(portal, post).content.decode()
    assert "Changes requested" in page
    assert "Brighter photo please" in page
    assert ApprovalAction.objects.get(post=post).user == client_user


def test_approving_does_not_schedule_the_post(portal, workspace):
    post = make_post(workspace, "pending_client")
    response = portal.post(reverse("client_portal:approve", args=[post.id]), HTTP_HX_REQUEST="true")
    assert "scheduled" not in response.headers["HX-Trigger"].lower()
    assert post.platform_posts.get().status == "approved"


def test_next_post_follows_the_date_and_the_filter(portal, workspace):
    north, south = (ContentCategory.objects.create(workspace=workspace, name=n) for n in ("North", "South"))
    done = make_post(workspace, "approved", category=north)
    sooner = make_post(workspace, "pending_client", category=south, when=datetime(2030, 3, 6, tzinfo=CHICAGO))
    later = make_post(workspace, "pending_client", category=north, when=datetime(2030, 3, 7, tzinfo=CHICAGO))
    url = reverse("client_portal:calendar_post", args=[done.id])
    assert portal.get(url).context["next_post"] == sooner
    assert portal.get(url, {"category": str(north.id)}).context["next_post"] == later


def test_published_post_links_to_the_live_post(portal, workspace):
    post = make_post(workspace, "published")
    assert "added yet" in open_post(portal, post).content.decode()
    post.platform_posts.update(permalink="https://www.facebook.com/1_2")
    page = open_post(portal, post).content.decode()
    assert 'href="https://www.facebook.com/1_2"' in page
    assert "added yet" not in page


def test_link_is_not_offered_before_the_post_is_live(portal, workspace):
    post = make_post(workspace, "approved")
    post.platform_posts.update(permalink="https://www.facebook.com/1_2")
    assert "facebook.com/1_2" not in open_post(portal, post).content.decode()


def test_calendar_needs_a_portal_session(client, workspace):
    for url in (reverse("client_portal:calendar"), reverse("client_portal:calendar_post", args=[uuid4()])):
        assert client.get(url).url == reverse("client_portal:magic_link_expired")
