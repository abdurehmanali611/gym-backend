from datetime import timedelta

from django.db import migrations
from django.utils import timezone

OLD_REASON = "The yearly fee is overdue"


def forward(apps, schema_editor):
    """Unpaid yearly fees move to the end of their year, and branches locked only for that are reopened."""
    ApexInvoice = apps.get_model("billing", "ApexInvoice")
    Tenant = apps.get_model("tenants", "Tenant")
    today = timezone.localdate()
    unpaid = ApexInvoice.objects.filter(kind="yearly", status__in=["due", "overdue"], period_end__isnull=False)
    for inv in unpaid:
        if inv.due_date < inv.period_end:
            inv.due_date = inv.period_end
            if inv.period_end >= today:
                inv.status = "due"
            inv.save(update_fields=["due_date", "status", "updated_at"])
    for tenant in Tenant.objects.filter(status="locked", status_reason=OLD_REASON):
        late = ApexInvoice.objects.filter(tenant=tenant, status__in=["due", "overdue"],
                                          due_date__lt=today - timedelta(days=15))
        if not late.exists():
            tenant.status, tenant.status_reason = "active", ""
            tenant.save(update_fields=["status", "status_reason", "updated_at"])


class Migration(migrations.Migration):

    dependencies = [
        ("billing", "0002_alter_apexpayment_method"),
        ("tenants", "__first__"),
    ]

    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
