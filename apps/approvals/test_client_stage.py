"""A client decides at the client stage only; the internal review is the team's."""

from django.urls import reverse

from apps.approvals import services
from apps.composer.models import PlatformPost
from apps.members.models import WorkspaceMembership
from apps.notifications.models import Notification
from apps.social_accounts.models import SocialAccount

from .test_workflow import ApprovalWorkflowBase, _make_user


class ClientStageTests(ApprovalWorkflowBase):
    def setUp(self):
        super().setUp()
        self.ws.approval_workflow_mode = "required_internal_and_client"
        self.ws.save()
        self.client_user = _make_user("client@example.com")
        WorkspaceMembership.objects.create(user=self.client_user, workspace=self.ws, workspace_role="client")
        self.client.force_login(self.client_user)

    def _act(self, name, post, **data):
        url = reverse(f"approvals:{name}", kwargs={"workspace_id": self.ws.id, "post_id": post.id})
        return self.client.post(url, data)

    def test_client_cannot_decide_a_post_the_team_has_not_passed(self):
        for name in ("approve", "request_changes", "reject"):
            for status in ("draft", "pending_review", "changes_requested", "rejected"):
                with self.subTest(action=name, status=status):
                    post = self._post(status)
                    self._act(name, post, comment="because")
                    self.assertEqual(post.platform_posts.get().status, status)

    def test_client_bulk_action_skips_internal_review(self):
        url = reverse("approvals:bulk_action", kwargs={"workspace_id": self.ws.id})
        for action in ("approve", "reject"):
            with self.subTest(action=action):
                internal, ready = self._post("pending_review"), self._post("pending_client")
                self.client.post(url, {"action": action, "post_ids": [internal.id, ready.id], "comment": "because"})
                self.assertEqual(internal.platform_posts.get().status, "pending_review")
                self.assertEqual(ready.platform_posts.get().status, "approved" if action == "approve" else "rejected")

    def test_client_cannot_lift_a_hold(self):
        post = self._post("on_hold")
        self._act("resume", post)
        self.assertEqual(post.platform_posts.get().status, "on_hold")

    def test_client_can_send_back_or_reject_at_their_own_stage(self):
        for name, expected in (("request_changes", "changes_requested"), ("reject", "rejected")):
            with self.subTest(action=name):
                post = self._post("pending_client")
                self._act(name, post, comment="because")
                self.assertEqual(post.platform_posts.get().status, expected)

    def _portal(self, name, post):
        session = self.client.session
        session.update({"is_portal_session": True, "portal_workspace_id": str(self.ws.id)})
        session.save()
        return self.client.post(reverse(f"client_portal:{name}", kwargs={"post_id": post.id}), {"comment": "because"})

    def test_portal_actions_work_at_the_client_stage(self):
        for name, start, expected in (
            ("approve", "pending_client", "approved"),
            ("request_changes", "pending_client", "changes_requested"),
            ("reject", "pending_client", "rejected"),
            ("request_hold", "approved", "on_hold"),
        ):
            with self.subTest(action=name):
                post = self._post(start)
                self.assertEqual(self._portal(name, post).status_code, 302)
                self.assertEqual(post.platform_posts.get().status, expected)

    def test_internal_review_notices_go_to_the_team_only(self):
        from apps.approvals.tasks import _remind_reviewers

        post = self._post("draft")
        services.submit_for_review(post, self.author, self.ws)
        _remind_reviewers(post)

        self.assertFalse(Notification.objects.filter(user=self.client_user).exists())
        self.assertEqual(Notification.objects.filter(user=self.reviewer).count(), 2)

    def test_client_still_decides_and_holds_at_their_own_stage(self):
        post = self._post("pending_client")
        self._act("approve", post)
        self.assertEqual(post.platform_posts.get().status, "approved")
        services.request_hold(post, self.client_user, self.ws, "wait")
        self.assertEqual(post.platform_posts.get().status, "on_hold")

    def test_client_approval_leaves_a_sibling_still_in_internal_review(self):
        post = self._post("pending_client")
        second = SocialAccount.objects.create(
            workspace=self.ws, platform="facebook", account_platform_id="fb-1", account_name="FB"
        )
        sibling = PlatformPost.objects.create(post=post, social_account=second, status="pending_review")

        services.approve_post(post, self.client_user, self.ws)
        services.approve_post(sibling, self.client_user, self.ws)

        sibling.refresh_from_db()
        self.assertEqual(sibling.status, "pending_review")
        self.assertEqual(post.platform_posts.get(social_account=self.account).status, "approved")

    def test_approvals_tab_offers_a_client_only_what_they_can_do(self):
        url = reverse("calendar:publish_tab_approvals", kwargs={"workspace_id": self.ws.id})
        internal, held, ready = self._post("pending_review"), self._post("on_hold"), self._post("pending_client")

        body = self.client.get(url).content.decode()

        def action_url(name, post):
            return reverse(f"approvals:{name}", kwargs={"workspace_id": self.ws.id, "post_id": post.id})

        self.assertNotIn(action_url("approve", internal), body)
        self.assertNotIn(action_url("resume", held), body)
        self.assertIn(action_url("approve", ready), body)

        self.client.force_login(self.reviewer)
        body = self.client.get(url).content.decode()
        self.assertIn(action_url("approve", internal), body)
        self.assertIn(action_url("resume", held), body)
