"""A publish whose outcome is unknown is never sent a second time."""

from datetime import timedelta
from unittest.mock import patch

from django.db import DatabaseError
from django.test import TestCase
from django.utils import timezone

from apps.composer.models import PlatformPost, Post
from apps.organizations.models import Organization
from apps.publisher.engine import PublishEngine
from apps.publisher.models import PublishLog
from apps.social_accounts.error_messages import PUBLISH_UNCONFIRMED_MESSAGE
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers.exceptions import PublishOutcomeUnknownError

ACCEPTED = {"success": True, "platform_post_id": "live-1", "response": {}, "async_publish": False}


class EngineBase(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Org")
        self.workspace = Workspace.objects.create(organization=self.org, name="WS")
        self.account = self._account(self.workspace)
        self.post = Post.objects.create(workspace=self.workspace, caption="hi")
        self.pp = PlatformPost.objects.create(
            post=self.post, social_account=self.account, status=PlatformPost.Status.PUBLISHING
        )

    def _account(self, workspace):
        return SocialAccount.objects.create(
            workspace=workspace,
            platform="facebook",
            account_platform_id=f"fb-{workspace.id}",
            account_name="acct",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )

    def _publish(self, **dispatch):
        with patch.object(PublishEngine, "_dispatch_to_provider", **dispatch) as mocked:
            result = PublishEngine()._publish_platform_post(self.pp)
        self.pp.refresh_from_db()
        return result, mocked


class UnknownOutcomeTests(EngineBase):
    def test_an_unknown_outcome_is_settled_without_a_retry(self):
        self._publish(side_effect=PublishOutcomeUnknownError("no response", platform="Facebook"))

        self.assertEqual(self.pp.status, PlatformPost.Status.FAILED)
        self.assertEqual(self.pp.retry_count, 0)
        self.assertIsNone(self.pp.next_retry_at)
        self.assertEqual(self.pp.publish_error, PUBLISH_UNCONFIRMED_MESSAGE)
        self.assertEqual(PublishLog.objects.filter(platform_post=self.pp).count(), 1)

    def test_a_log_failure_after_publishing_leaves_the_post_published(self):
        with patch.object(PublishLog.objects, "create", side_effect=DatabaseError("gone")):
            result, _ = self._publish(return_value=dict(ACCEPTED))

        self.assertTrue(result["success"])
        self.assertEqual(self.pp.status, PlatformPost.Status.PUBLISHED)
        self.assertEqual(self.pp.platform_post_id, "live-1")
        self.assertEqual(self.pp.retry_count, 0)

    def test_a_log_failure_after_an_async_handoff_leaves_it_for_confirmation(self):
        with patch.object(PublishLog.objects, "create", side_effect=DatabaseError("gone")):
            self._publish(return_value={**ACCEPTED, "async_publish": True})

        self.assertEqual(self.pp.status, PlatformPost.Status.PUBLISHING)
        self.assertEqual(self.pp.platform_post_id, "live-1")

    def test_failing_to_save_an_accepted_post_does_not_queue_a_retry(self):
        with patch.object(PlatformPost, "save", side_effect=DatabaseError("value too long")):
            self._publish(return_value=dict(ACCEPTED))

        self.assertEqual(self.pp.status, PlatformPost.Status.FAILED)
        self.assertEqual(self.pp.retry_count, 0)
        self.assertEqual(self.pp.publish_error, PUBLISH_UNCONFIRMED_MESSAGE)
        self.assertEqual(self.pp.platform_post_id, "live-1")

    def test_failing_to_save_an_async_handoff_leaves_it_for_confirmation(self):
        with patch.object(PlatformPost, "save", side_effect=DatabaseError("gone")):
            self._publish(return_value={**ACCEPTED, "async_publish": True})

        self.assertEqual(self.pp.status, PlatformPost.Status.PUBLISHING)
        self.assertEqual(self.pp.platform_post_id, "live-1")


class WorkspaceBoundaryTests(EngineBase):
    def setUp(self):
        super().setUp()
        other = Workspace.objects.create(organization=self.org, name="Other")
        self.pp.social_account = self._account(other)
        self.pp.save()

    def test_a_row_pointing_at_another_workspaces_account_is_refused(self):
        _, dispatch = self._publish(return_value=dict(ACCEPTED))

        dispatch.assert_not_called()
        self.assertEqual(self.pp.status, PlatformPost.Status.FAILED)
        self.assertEqual(self.pp.retry_count, 0)

    def test_the_retry_sweep_refuses_it_too(self):
        PlatformPost.objects.filter(pk=self.pp.pk).update(
            status=PlatformPost.Status.SCHEDULED, retry_count=1, next_retry_at=timezone.now() - timedelta(minutes=1)
        )
        with patch.object(PublishEngine, "_dispatch_to_provider", return_value=dict(ACCEPTED)) as dispatch:
            PublishEngine()._process_retries()

        dispatch.assert_not_called()
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.status, PlatformPost.Status.FAILED)
