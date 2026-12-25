"""Load a content calendar from JSON into a workspace, for the client to review.

Every row keeps an ``id`` of the caller's choosing. Primary keys are derived from
it, so running the same file again updates the posts it made and never adds
duplicates. Nothing imported can be published: posts hang on placeholder accounts
with no credentials, and are never put in the ``scheduled`` state.
"""

import hashlib
import uuid
from collections import Counter

from django.core.files import File
from django.db import transaction

from apps.composer.models import ContentCategory, PlatformPost, Post, PostMedia
from apps.media_library.models import MediaAsset
from apps.media_library.services import create_asset, generate_image_thumbnail
from apps.media_library.tasks import process_media_asset
from apps.social_accounts.models import SocialAccount

Status = PlatformPost.Status
PLACEHOLDER_PREFIX = "calendar-import:"
# A decision these stand for was made about the old text or media.
DECIDED = (Status.APPROVED, Status.CHANGES_REQUESTED, Status.REJECTED)
LOCKED = (Status.SCHEDULED, Status.PUBLISHING, Status.PUBLISHED)


class CalendarImporter:
    def __init__(self, workspace, author):
        self.workspace = workspace
        self.author = author
        self.accounts = {}
        self.counts = Counter()

    def run(self, rows):
        for row in rows:
            # Media first: files are written to storage, which a rollback cannot undo.
            assets = self._assets(row)
            with transaction.atomic():
                self.counts[self._save(row, assets)] += 1
        return self.counts

    def _assets(self, row):
        if not row.video:
            assets = [self._asset(path) for path in row.images]
        else:
            # An image that comes with a video is its cover, not a second slide.
            assets = [self._asset(row.video, cover=row.images[0] if row.images else None)]
        return list(dict.fromkeys(assets))

    def _asset(self, path, cover=None):
        digest = hashlib.sha256(path.read_bytes())
        if cover:
            digest.update(cover.read_bytes())
        asset_id = uuid.uuid5(self.workspace.id, f"media:{digest.hexdigest()}")
        asset = MediaAsset.objects.filter(pk=asset_id).first()
        if asset:
            return asset
        with path.open("rb") as handle:
            create_asset(
                self.workspace.organization,
                self.workspace,
                File(handle, name=path.name),
                self.author,
                source="calendar-import",
                asset_id=asset_id,
            )
        process_media_asset.now(str(asset_id))
        asset = MediaAsset.objects.get(pk=asset_id)
        thumbnail = generate_image_thumbnail(cover) if cover else None
        if thumbnail:
            asset.thumbnail.save(f"thumb_{asset.id}.jpg", thumbnail)
        self.counts["media"] += 1
        return asset

    def _account(self, platform):
        if platform not in self.accounts:
            # Always a placeholder, never a connected account, so an import can
            # not put a post one click away from a real page.
            self.accounts[platform], _ = SocialAccount.objects.get_or_create(
                workspace=self.workspace,
                platform=platform,
                account_platform_id=f"{PLACEHOLDER_PREFIX}{platform}",
                defaults={
                    "account_name": "Imported calendar (not connected)",
                    "connection_status": SocialAccount.ConnectionStatus.DISCONNECTED,
                },
            )
        return self.accounts[platform]

    def _save(self, row, assets):
        post_id = uuid.uuid5(self.workspace.id, f"post:{row.id}")
        post = Post.objects.select_for_update().filter(pk=post_id).first()
        created = post is None
        if created:
            post = Post(id=post_id, workspace=self.workspace, author=self.author, client_visible=True)
        current = {pp.social_account_id: pp for pp in post.platform_posts.all()} if not created else {}
        if any(pp.status in LOCKED for pp in current.values()):
            return self._add_links(row, current)

        old_media = [] if created else list(post.media_attachments.values_list("media_asset_id", flat=True))
        new_media = [asset.id for asset in assets]
        content_changed = not created and (post.caption != row.caption or old_media != new_media)

        category = None
        if row.category:
            category, _ = ContentCategory.objects.get_or_create(workspace=self.workspace, name=row.category)
        values = {
            "title": row.title,
            "caption": row.caption,
            "scheduled_at": row.scheduled_at,
            "category": category,
            "client_label": row.label,
        }
        if row.status == Status.PUBLISHED:
            values["published_at"] = row.scheduled_at
        details_changed = any(getattr(post, name) != value for name, value in values.items())
        for name, value in values.items():
            setattr(post, name, value)
        if created or details_changed:
            post.save()
        if old_media != new_media:
            post.media_attachments.all().delete()
            PostMedia.objects.bulk_create(
                PostMedia(post=post, media_asset=asset, position=i) for i, asset in enumerate(assets)
            )
        channels_changed = self._save_channels(post, row, current, content_changed)
        if created:
            return "created"
        return "updated" if details_changed or content_changed or channels_changed else "unchanged"

    def _save_channels(self, post, row, current, content_changed):
        changed = False
        wanted = {self._account(platform).id: platform for platform in row.platforms}
        for account_id, pp in current.items():
            if account_id not in wanted and pp.social_account.account_platform_id.startswith(PLACEHOLDER_PREFIX):
                pp.delete()
                changed = True
        for account_id, platform in wanted.items():
            pp = current.get(account_id) or PlatformPost(post=post, social_account_id=account_id, status=row.status)
            status = self._next_status(pp, row.status, content_changed)
            if pp._state.adding or status != pp.status:
                # Set directly: the row states where the post stands, it is not a
                # step someone took through the approval workflow.
                pp.status = status
                if status == Status.PUBLISHED:
                    pp.published_at = row.scheduled_at
                    pp.permalink = row.links.get(platform, "")
                pp.save()
                changed = True
        return changed

    @staticmethod
    def _next_status(pp, wanted, content_changed):
        """The client's decision outlives a re-import unless what they decided on has changed."""
        if wanted == Status.PUBLISHED or pp._state.adding:
            return wanted
        if wanted == Status.PENDING_CLIENT:
            if pp.status == Status.DRAFT or (content_changed and pp.status in DECIDED):
                return wanted
        elif pp.status == Status.PENDING_CLIENT:
            return wanted
        return pp.status

    def _add_links(self, row, current):
        """A post that went out is history; only its links can still arrive."""
        changed = False
        for pp in current.values():
            link = row.links.get(pp.social_account.platform)
            if link and pp.status == Status.PUBLISHED and pp.permalink != link:
                pp.permalink = link
                pp.save(update_fields=["permalink", "updated_at"])
                changed = True
        return "updated" if changed else "unchanged"
