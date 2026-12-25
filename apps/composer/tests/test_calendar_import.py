"""Loading a content calendar from JSON, once and again."""

import io
import json

import pytest
from django.core.management import CommandError, call_command
from PIL import Image

from apps.accounts.models import User
from apps.composer.calendar_import import CalendarImporter
from apps.composer.models import PlatformPost, Post
from apps.media_library.models import MediaAsset
from apps.members.models import WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def media_root(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path / "media")


@pytest.fixture
def workspace():
    org = Organization.objects.create(name="Test Org")
    workspace = Workspace.objects.create(organization=org, name="Test Workspace", timezone="America/Chicago")
    for email, role in (("team@example.com", "manager"), ("client@example.com", "client")):
        WorkspaceMembership.objects.create(
            user=User.objects.create_user(email=email), workspace=workspace, workspace_role=role
        )
    return workspace


def picture(path, colour="red"):
    Image.new("RGB", (80, 60), colour).save(path)
    return path.name


def row(**changes):
    return {
        "id": "one",
        "scheduled_at": "2030-03-05T10:00:00-06:00",
        "category": "North",
        "channels": ["Facebook", "Instagram"],
        "format": "Photo",
        "title": "First",
        "caption": "Hello",
        "images": ["a.jpg"],
        "state": "ready",
    } | changes


@pytest.fixture
def load(workspace, tmp_path):
    picture(tmp_path / "a.jpg")

    def run(*rows, author="team@example.com", **options):
        path = tmp_path / "calendar.json"
        path.write_text(json.dumps(rows))
        out = io.StringIO()
        call_command(
            "import_content_calendar", str(path), workspace=str(workspace.id), author=author, stdout=out, **options
        )
        return out.getvalue()

    return run


def statuses():
    return set(PlatformPost.objects.values_list("status", flat=True))


def test_loads_a_post_with_its_image_and_no_connected_account(load):
    load(row())
    post = Post.objects.get()
    assert (post.title, post.caption, post.category.name, post.client_label) == ("First", "Hello", "North", "Photo")
    assert post.scheduled_at.isoformat() == "2030-03-05T16:00:00+00:00"
    assert post.client_visible
    assert post.media_attachments.get().media_asset.thumbnail
    assert statuses() == {"pending_client"}
    assert {a.connection_status for a in SocialAccount.objects.all()} == {"disconnected"}


def test_running_again_changes_nothing(load):
    load(row(), row(id="two", images=[]))
    before = (
        Post.objects.count(),
        PlatformPost.objects.count(),
        MediaAsset.objects.count(),
        SocialAccount.objects.count(),
    )
    assert "0 created, 0 updated, 2 unchanged, 0 media" in load(row(), row(id="two", images=[]))
    assert before == (
        Post.objects.count(),
        PlatformPost.objects.count(),
        MediaAsset.objects.count(),
        SocialAccount.objects.count(),
    )


def test_client_decision_survives_a_reload_until_the_content_changes(load):
    load(row())
    PlatformPost.objects.update(status="approved")
    load(row(scheduled_at="2030-03-06T10:00:00-06:00"))
    assert statuses() == {"approved"}
    load(row(caption="Hello again"))
    assert statuses() == {"pending_client"}


def test_new_picture_asks_the_client_again(load, tmp_path):
    load(row())
    PlatformPost.objects.update(status="changes_requested")
    picture(tmp_path / "b.jpg", "blue")
    load(row(images=["b.jpg"]))
    assert statuses() == {"pending_client"}
    assert Post.objects.get().media_attachments.get().media_asset.filename == "b.jpg"


def test_topic_becomes_reviewable_once_it_is_ready(load):
    load(row(state="planned", caption=None, images=[]))
    assert statuses() == {"draft"}
    load(row())
    assert statuses() == {"pending_client"}


def test_a_link_marks_the_post_published(load):
    load(row(state="past"))
    assert statuses() == {"draft"}
    load(row(state="past", links={"Facebook": "https://www.facebook.com/1_2"}))
    assert statuses() == {"published"}
    assert PlatformPost.objects.get(social_account__platform="facebook").permalink == "https://www.facebook.com/1_2"
    # The other channel's link can still follow; the text is history.
    load(row(state="past", caption="Rewritten", links={"Instagram": "https://www.instagram.com/p/abc/"}))
    assert PlatformPost.objects.get(social_account__platform="instagram").permalink.endswith("/p/abc/")
    assert Post.objects.get().caption == "Hello"


def test_never_touches_a_real_account_or_queues_a_post(load, workspace):
    real = SocialAccount.objects.create(
        workspace=workspace, platform="facebook", account_platform_id="1", account_name="Real"
    )
    load(row(), row(id="two", state="past", scheduled_at="2020-01-01T10:00:00-06:00"))
    assert not real.platform_posts.exists()
    assert not statuses() & {"scheduled", "publishing"}


def test_unknown_channel_is_named_in_the_label(load):
    load(row(channels=["Website"], format="Article"))
    assert Post.objects.get().client_label == "Article · Website"
    assert not PlatformPost.objects.exists()


def test_keys_can_be_mapped_and_unused_ones_are_reported(load):
    item = row(note="internal remark")
    item["when"] = item.pop("scheduled_at")
    assert "Ignored keys: note" in load(item, map=["scheduled_at=when"])
    assert "internal remark" not in str(Post.objects.values().get())


def test_time_without_an_offset_is_the_workspaces_own(load):
    load(row(scheduled_at="2030-03-05T10:00:00"))
    assert Post.objects.get().scheduled_at.isoformat() == "2030-03-05T16:00:00+00:00"


def test_check_writes_nothing(load):
    assert "1 posts are ready" in load(row(), check=True)
    assert not Post.objects.exists()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"images": ["gone.jpg"]}, "file not found"),
        ({"state": "live"}, "unknown state"),
        ({"scheduled_at": "soon"}, "not an ISO date"),
        ({"links": {"Facebook": "javascript:alert(1)"}}, "not an https address"),
        ({"links": {"TikTok": "https://example.com/x"}}, "not one of the post's channels"),
        ({"id": "first"}, "used 2 times"),
    ],
)
def test_one_bad_row_stops_the_whole_file(load, change, message):
    with pytest.raises(CommandError, match=message):
        load(row(id="first"), row(id="second") | change)
    assert not Post.objects.exists()


def test_author_must_be_on_the_team(load):
    with pytest.raises(CommandError, match="not a team member"):
        load(row(), author="client@example.com")


def test_image_next_to_a_video_is_its_cover(workspace, tmp_path, monkeypatch):
    """The cover is shown as the video's thumbnail, not attached as a second slide."""
    from apps.composer import calendar_import
    from apps.composer.calendar_file import parse_rows

    picture(tmp_path / "cover.jpg")
    # The first bytes of an MP4 are all that upload validation reads.
    (tmp_path / "clip.mp4").write_bytes(b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + b"\x00" * 64)
    monkeypatch.setattr(calendar_import.process_media_asset, "now", lambda asset_id: None)
    rows = parse_rows([row(images=["cover.jpg"], video="clip.mp4")], base_dir=tmp_path, workspace=workspace)
    CalendarImporter(workspace, User.objects.get(email="team@example.com")).run(rows)
    asset = Post.objects.get().media_attachments.get().media_asset
    assert asset.media_type == "video"
    assert asset.thumbnail
