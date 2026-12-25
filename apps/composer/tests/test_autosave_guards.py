"""Autosave applies the same tenant and edit checks whichever way it is told the post.

The post can arrive in the URL (``autosave_edit``) or, before the client has
switched URLs, as ``_autosave_post_id`` in the body of the create endpoint.
"""

import uuid

from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

from .test_readonly_composer import ReadonlyComposerTestsBase


class AutosaveGuardTests(ReadonlyComposerTestsBase):
    def setUp(self):
        super().setUp()
        other_org = Organization.objects.create(name="Other org")
        other_ws = Workspace.objects.create(organization=other_org, name="Other WS")
        self.foreign_account = SocialAccount.objects.create(
            workspace=other_ws,
            platform="linkedin_personal",
            account_platform_id="li-foreign",
            account_name="Foreign",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        self.create_url = reverse("composer:autosave", kwargs={"workspace_id": self.ws.id})

    def _login_contributor(self):
        user = User.objects.create_user(email="c@example.com", password="testpass123", tos_accepted_at=timezone.now())
        OrgMembership.objects.filter(user=user).delete()
        OrgMembership.objects.create(user=user, organization=self.org, org_role=OrgMembership.OrgRole.MEMBER)
        WorkspaceMembership.objects.create(user=user, workspace=self.ws, workspace_role="contributor")
        self.client.force_login(user)

    def test_an_account_from_another_workspace_is_not_attached(self):
        resp = self.client.post(
            self.create_url,
            {"caption": "x", "selected_accounts": f"{self.primary.id},{self.foreign_account.id}"},
        )

        self.assertEqual(resp.status_code, 200)
        self.assertEqual([pp.social_account_id for pp in PlatformPost.objects.all()], [self.primary.id])

    def test_body_post_id_needs_edit_rights_on_someone_elses_post(self):
        post = self._make_post(PlatformPost.Status.DRAFT)
        self._login_contributor()

        resp = self.client.post(self.create_url, {"_autosave_post_id": str(post.id), "caption": "overwritten"})

        self.assertEqual(resp.status_code, 403)
        post.refresh_from_db()
        self.assertEqual(post.caption, "original caption")

    def test_body_post_id_does_not_rewrite_a_published_post(self):
        post = self._make_post(PlatformPost.Status.PUBLISHED)

        resp = self.client.post(
            self.create_url,
            {"_autosave_post_id": str(post.id), "caption": "overwritten", "selected_accounts": str(self.primary.id)},
        )

        self.assertContains(resp, "Read-only")
        post.refresh_from_db()
        self.assertEqual(post.caption, "original caption")

    def test_body_post_id_sends_an_edited_approved_post_back_to_review(self):
        self.ws.approval_workflow_mode = "required_internal"
        self.ws.save()
        post = self._make_post(PlatformPost.Status.APPROVED)

        self.client.post(
            self.create_url,
            {"_autosave_post_id": str(post.id), "caption": "edited", "selected_accounts": str(self.primary.id)},
        )

        self.assertEqual(post.platform_posts.get().status, PlatformPost.Status.PENDING_REVIEW)

    def test_an_unknown_or_malformed_body_post_id_starts_a_new_draft(self):
        for value in ("not-a-uuid", str(uuid.uuid4())):
            with self.subTest(value=value):
                before = Post.objects.count()
                resp = self.client.post(self.create_url, {"_autosave_post_id": value, "caption": "new"})
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(Post.objects.count(), before + 1)

    def test_the_author_keeps_saving_through_the_body_post_id(self):
        post = self._make_post(PlatformPost.Status.DRAFT)

        self.client.post(
            self.create_url,
            {"_autosave_post_id": str(post.id), "caption": "mine", "selected_accounts": str(self.primary.id)},
        )

        post.refresh_from_db()
        self.assertEqual(post.caption, "mine")
        self.assertEqual(Post.objects.count(), 1)
