"""Load a content calendar from a JSON file into a workspace."""

import json
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from apps.composer.calendar_file import DEFAULT_KEYS, CalendarImportError, parse_rows
from apps.composer.calendar_import import CalendarImporter
from apps.members.models import WorkspaceMembership
from apps.workspaces.models import Workspace


class Command(BaseCommand):
    help = (
        "Load a content calendar from a JSON list of posts so clients can review it in the portal. "
        "Safe to run again: posts are matched by id, and client decisions are kept. "
        "Needs no connected social account and never schedules anything for publishing."
    )

    def add_arguments(self, parser):
        parser.add_argument("file", type=Path)
        parser.add_argument("--workspace", required=True, help="Workspace ID.")
        parser.add_argument("--author", required=True, help="Email of the team member the posts belong to.")
        parser.add_argument(
            "--map",
            action="append",
            default=[],
            metavar="FIELD=KEY",
            help=f"Read FIELD from another JSON key. Fields: {', '.join(DEFAULT_KEYS)}.",
        )
        parser.add_argument("--check", action="store_true", help="Validate the file without importing it.")

    def handle(self, *args, **options):
        keys = {}
        for pair in options["map"]:
            name, _, key = pair.partition("=")
            if name not in DEFAULT_KEYS or not key:
                raise CommandError(f"--map {pair}: expected FIELD=KEY with FIELD one of {', '.join(DEFAULT_KEYS)}")
            keys[name] = key

        try:
            workspace = Workspace.objects.select_related("organization").get(pk=options["workspace"])
        except (Workspace.DoesNotExist, ValidationError) as exc:
            raise CommandError("No workspace with that ID.") from exc
        membership = (
            WorkspaceMembership.objects.filter(workspace=workspace, user__email__iexact=options["author"])
            .exclude(workspace_role=WorkspaceMembership.WorkspaceRole.CLIENT)
            .select_related("user")
            .first()
        )
        if membership is None:
            raise CommandError("--author is not a team member of that workspace.")

        path = options["file"]
        try:
            items = json.loads(path.read_text(encoding="utf-8"))
            rows = parse_rows(items, base_dir=path.resolve().parent, workspace=workspace, keys=keys)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, CalendarImportError) as exc:
            raise CommandError(f"{path.name} cannot be imported:\n{exc}") from exc

        ignored = sorted({key for item in items for key in item} - set((DEFAULT_KEYS | keys).values()))
        if ignored:
            self.stdout.write(f"Ignored keys: {', '.join(ignored)}")
        if options["check"]:
            self.stdout.write(self.style.SUCCESS(f"{len(rows)} posts are ready to import."))
            return
        counts = CalendarImporter(workspace, membership.user).run(rows)
        self.stdout.write(
            self.style.SUCCESS(
                f"{counts['created']} created, {counts['updated']} updated, "
                f"{counts['unchanged']} unchanged, {counts['media']} media files added."
            )
        )
