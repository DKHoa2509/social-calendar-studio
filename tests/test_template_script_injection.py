"""Values from the URL or the database stay data inside Alpine expressions.

Alpine evaluates an attribute after the browser has decoded its HTML entities,
so autoescaping alone lets a quote close the JS string. These tests read each
attribute the way the browser does and look for the payload's raw quote.
"""

import re
from html.parser import HTMLParser

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import IdeaGroup
from apps.media_library.models import MediaFolder
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.workspaces.models import Workspace

PAYLOAD = "x'+alert(1)+'"


class _ScriptAttributes(HTMLParser):
    def __init__(self):
        super().__init__()
        self.values = []

    def handle_starttag(self, tag, attrs):
        self.values += [v for k, v in attrs if v and k.startswith(("x-", "@", ":", "on"))]


def _script_attributes(response):
    assert response.status_code == 200
    parser = _ScriptAttributes()
    parser.feed(response.content.decode())
    assert parser.values
    return parser.values


@pytest.fixture
def workspace(client, db):
    user = User.objects.create_user(email="o@example.com", password="testpass123", tos_accepted_at=timezone.now())
    OrgMembership.objects.filter(user=user).delete()
    org = Organization.objects.create(name="Org")
    ws = Workspace.objects.create(organization=org, name="WS")
    OrgMembership.objects.create(user=user, organization=org, org_role="owner")
    WorkspaceMembership.objects.create(user=user, workspace=ws, workspace_role="owner")
    client.force_login(user)
    return ws


@pytest.mark.parametrize("param", ["mode", "view", "tab"])
def test_calendar_query_values_stay_data(client, workspace, param):
    url = reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})
    assert not [v for v in _script_attributes(client.get(url, {param: PAYLOAD})) if "'+alert" in v]


@pytest.mark.parametrize("param", ["view", "tag", "status"])
def test_cross_calendar_query_values_stay_data(client, workspace, param):
    url = reverse("organizations:cross_workspace_calendar")
    assert not [v for v in _script_attributes(client.get(url, {param: PAYLOAD})) if "'+alert" in v]


def _scripts(response):
    return "".join(re.findall(r"<script\b[^>]*>(.*?)</script>", response.content.decode(), re.S))


@pytest.mark.parametrize("param", ["view", "tab", "status", "tag"])
def test_a_backslash_in_the_query_cannot_break_the_calendar_script(client, workspace, param):
    url = reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})
    response = client.get(url, {param: "zz\\"})
    assert response.status_code == 200
    assert "zz\\'" not in _scripts(response)


def test_a_backslash_in_an_idea_group_name_cannot_break_the_page_script(client, workspace):
    IdeaGroup.objects.create(workspace=workspace, name="zz\\")
    scripts = _scripts(client.get(reverse("calendar:calendar", kwargs={"workspace_id": workspace.id})))
    assert "zz\\u005C" in scripts
    assert "zz\\'" not in scripts


def test_folder_names_stay_data(client, workspace):
    parent = MediaFolder.objects.create(organization=workspace.organization, workspace=workspace, name=PAYLOAD)
    MediaFolder.objects.create(
        organization=workspace.organization, workspace=workspace, name=PAYLOAD + "2", parent_folder=parent
    )
    url = reverse("media_library:index", kwargs={"workspace_id": workspace.id})
    values = _script_attributes(client.get(url))
    assert [v for v in values if "folderDeleteName = '" in v]
    assert not [v for v in values if "'+alert" in v]


def test_a_backslash_in_the_query_cannot_break_the_create_page_script(client, workspace):
    url = reverse("composer:create_landing", kwargs={"workspace_id": workspace.id})
    response = client.get(url, {"tab": "zz\\"})
    assert response.status_code == 200
    assert "zz\\'" not in _scripts(response)
