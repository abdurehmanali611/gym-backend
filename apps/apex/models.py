import uuid

from django.conf import settings
from django.db import models

from apps.core.models import TimeStampedModel


class SignupLead(TimeStampedModel):
    """A gym that asked to join (public form) or was brought in by a sales agent."""

    class Status(models.TextChoices):
        NEW = "new", "New"
        CONTACTED = "contacted", "Contacted"
        WON = "won", "Won"
        LOST = "lost", "Lost"

    class Source(models.TextChoices):
        WEB = "web", "Website"
        AGENT = "agent", "Sales agent"
        REFERRAL = "referral", "Referral"
        OTHER = "other", "Other"

    name = models.CharField(max_length=160)
    phone = models.CharField(max_length=32)
    gym_name = models.CharField(max_length=160)
    city = models.CharField(max_length=80, blank=True)
    source = models.CharField(max_length=10, choices=Source.choices, default=Source.WEB)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.NEW)
    note = models.CharField(max_length=500, blank=True)
    assigned_agent = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                       related_name="leads")
    created_tenant = models.ForeignKey("tenants.Tenant", null=True, blank=True, on_delete=models.SET_NULL,
                                       related_name="+")

    class Meta:
        ordering = ["-created_at", "-id"]


class AgentCommissionRule(TimeStampedModel):
    """What a sales agent earns, as a percent of the setup and yearly fees of the
    tenants attributed to them, counted from approved apex payments."""

    agent = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="commission_rule")
    setup_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    yearly_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)


class AgentProfile(TimeStampedModel):
    """Contact details and notes apex keeps about a sales agent."""

    agent = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="agent_profile")
    email = models.EmailField(blank=True)
    city = models.CharField(max_length=120, blank=True, help_text="City or coverage area.")
    notes = models.TextField(blank=True)


class FeedbackItem(TimeStampedModel):
    class Kind(models.TextChoices):
        FEEDBACK = "feedback", "Feedback"
        BUG = "bug", "Bug"
        IDEA = "idea", "Idea"

    class Status(models.TextChoices):
        NEW = "new", "New"
        REVIEWED = "reviewed", "Reviewed"
        PLANNED = "planned", "Planned"
        DONE = "done", "Done"
        DISMISSED = "dismissed", "Dismissed"

    from_user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                                  related_name="feedback_items")
    tenant = models.ForeignKey("tenants.Tenant", null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="+")
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.FEEDBACK)
    body = models.TextField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.NEW)
    admin_note = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]


class SupportThread(TimeStampedModel):
    """A conversation between a tenant user (owner or manager) and apex staff."""

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        CLOSED = "closed", "Closed"

    tenant = models.ForeignKey("tenants.Tenant", null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="+")
    opened_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                                  related_name="support_threads")
    subject = models.CharField(max_length=160)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    # Apex wrote first: every owner and manager of the gym can read and answer it.
    started_by_apex = models.BooleanField(default=False)
    last_message_at = models.DateTimeField(null=True, blank=True)
    # Each side reads the thread as one: unread = the other side's messages after this time.
    tenant_read_at = models.DateTimeField(null=True, blank=True)
    apex_read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-last_message_at", "-id"]


class SupportMessage(models.Model):
    class Side(models.TextChoices):
        TENANT = "tenant", "Gym"
        APEX = "apex", "Apex"

    thread = models.ForeignKey(SupportThread, on_delete=models.CASCADE, related_name="messages")
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    side = models.CharField(max_length=10, choices=Side.choices)
    body = models.TextField(blank=True)
    images = models.JSONField(default=list, blank=True)  # up to MAX_IMAGES links to uploaded pictures
    created_at = models.DateTimeField(auto_now_add=True)

    MAX_IMAGES = 5

    class Meta:
        ordering = ["created_at", "id"]


class GymSignup(TimeStampedModel):
    """A gym that registered itself on the public form and sent its setup payment.

    Nothing exists for the gym until apex approves: approval creates the tenant, its main branch,
    the manager login and the invoices. The applicant follows the request with `token`."""

    class Status(models.TextChoices):
        PENDING = "pending", "Waiting for approval"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Payment rejected"

    class Method(models.TextChoices):
        TELEBIRR = "telebirr", "Telebirr"
        CBE = "cbe", "Commercial Bank of Ethiopia"
        OTHER = "other", "Other"

    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)

    gym_name = models.CharField(max_length=160)
    branch_name = models.CharField(max_length=160)
    is_main = models.BooleanField(default=True)
    tin = models.CharField(max_length=10)
    modules = models.JSONField(default=list)
    member_limit = models.PositiveIntegerField()
    logo_url = models.URLField(blank=True)
    manager_username = models.CharField(max_length=150)
    manager_password = models.CharField(max_length=128)  # a password hash, never the password

    # Catalog price at the time of submission, so apex can see whether the transfer covers it.
    setup_fee = models.DecimalField(max_digits=12, decimal_places=2)
    yearly_fee = models.DecimalField(max_digits=12, decimal_places=2)

    method = models.CharField(max_length=10, choices=Method.choices)
    reference = models.CharField(max_length=64)
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2)  # what was asked: the setup fee
    submitted_at = models.DateTimeField()

    rejected_reference = models.CharField(max_length=64, blank=True)
    decision_note = models.CharField(max_length=240, blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    decided_at = models.DateTimeField(null=True, blank=True)
    created_tenant = models.ForeignKey("tenants.Tenant", null=True, blank=True, on_delete=models.SET_NULL,
                                       related_name="+")

    class Meta:
        ordering = ["-submitted_at", "-id"]
        indexes = [models.Index(fields=["status", "submitted_at"])]
