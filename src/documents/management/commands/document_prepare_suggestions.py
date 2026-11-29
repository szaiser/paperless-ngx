"""Queue the first Inbox suggestions as a configured human reviewer, without saving fields."""

import json
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand
from django.core.management.base import CommandError
from django.utils import timezone

from documents.models import Document
from documents.permissions import has_perms_owner_aware
from documents.permissions import restrict_queryset_to_visible
from paperless.config import AIConfig
from paperless_ai.ai_classifier import get_llm_output_language
from paperless_ai.suggestion_provider import post_provider
from paperless_ai.suggestion_provider import provider_request


class Command(BaseCommand):
    help = "Prepare Inbox suggestions once; existing attempts are never automatically recalculated."

    def add_arguments(self, parser):
        parser.add_argument("--username", required=True)
        parser.add_argument("--limit", type=int, default=5)
        parser.add_argument("--minimum-age", type=int, default=120)

    def handle(self, *args, **options):
        if not settings.AI_SUGGESTIONS_ENDPOINT or not AIConfig().ai_enabled:
            raise CommandError("An enabled external suggestion provider is required")
        if options["limit"] < 1 or options["minimum_age"] < 0:
            raise CommandError("Invalid limit or minimum age")
        user = User.objects.get(username=options["username"], is_active=True)
        if not user.has_perm("documents.change_document"):
            raise CommandError("Reviewer cannot change documents")
        documents = restrict_queryset_to_visible(
            Document.objects.filter(
                root_document__isnull=True,
                tags__is_inbox_tag=True,
                modified__lte=timezone.now()
                - timedelta(seconds=options["minimum_age"]),
            )
            .distinct()
            .order_by("pk"),
            user,
            "change_document",
        )
        language = get_llm_output_language(ai_config=AIConfig(), user=user)
        prepared = 0
        failed = 0
        # Provider calls release DB connections; never keep a server-side cursor
        # open across them. Snapshot only IDs and reload each document below.
        for document_id in list(documents.values_list("pk", flat=True)):
            # Recheck immediately before requesting, including object permissions.
            try:
                document = Document.objects.get(pk=document_id)
            except Document.DoesNotExist:
                continue
            if not document.tags.filter(is_inbox_tag=True).exists():
                continue
            if not has_perms_owner_aware(user, "change_document", document):
                continue
            try:
                payload = provider_request(document, user, language)
                payload["operation"] = "prepare"
                result = post_provider(payload)
                prepared += bool(result.get("prepared"))
                self.stdout.write(json.dumps({"document_id": document.pk, **result}))
            except Exception as exc:
                failed += 1
                self.stderr.write(f"Document {document.pk}: {type(exc).__name__}")
            if prepared >= options["limit"]:
                break
        self.stdout.write(json.dumps({"prepared": prepared, "failed": failed}))
        if failed:
            raise CommandError("Some Inbox preparation requests failed")
