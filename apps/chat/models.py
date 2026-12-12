from django.conf import settings
from django.db import models

from apps.core.models import TenantScopedModel


class ChatMessage(TenantScopedModel):
    """One line of a conversation between a member and their assigned trainer.

    A conversation is the pair (member, trainer): a newly assigned trainer starts
    with an empty one and never reads what the member told the last trainer."""

    member = models.ForeignKey("members.Member", on_delete=models.CASCADE, related_name="chat_messages")
    trainer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    from_member = models.BooleanField()
    body = models.TextField(max_length=2000, blank=True)
    images = models.JSONField(default=list, blank=True)  # up to MAX_IMAGES links to uploaded pictures
    # When the other side saw it.
    read_at = models.DateTimeField(null=True, blank=True)

    MAX_IMAGES = 5

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [models.Index(fields=["trainer", "member", "created_at"])]
