from django.contrib.auth.models import AbstractUser, UserManager as DjangoUserManager
from django.db import models

from apps.core import roles as R
from apps.core.models import TimeStampedModel


class Role(TimeStampedModel):
    """A custom, tenant-level role a manager builds on a staff base role."""

    tenant = models.ForeignKey("tenants.Tenant", on_delete=models.CASCADE, related_name="custom_roles")
    name = models.CharField(max_length=80)
    base_role = models.CharField(
        max_length=20, choices=[(r, r) for r in sorted(R.CUSTOM_ROLE_BASES)], default=R.RECEPTIONIST
    )

    class Meta:
        unique_together = [("tenant", "name")]
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.tenant_id})"


class RolePermission(models.Model):
    role = models.ForeignKey(Role, on_delete=models.CASCADE, related_name="permissions")
    module = models.CharField(max_length=30)
    action = models.CharField(max_length=10)

    class Meta:
        unique_together = [("role", "module", "action")]


class UserManager(DjangoUserManager):
    """`manage.py createsuperuser` makes a platform apex admin: the superuser
    can sign in to gym-admin without anyone typing a role."""

    def create_superuser(self, username, email=None, password=None, **extra_fields):
        extra_fields.setdefault("role", R.APEX_ADMIN)
        return super().create_superuser(username, email, password, **extra_fields)


class User(AbstractUser):
    """Platform, owner, staff and member logins. Credentials are issued, not
    self-registered (apex issues owners, the owner or manager issues staff, the
    receptionist issues members)."""

    role = models.CharField(max_length=20, choices=R.ROLE_CHOICES)
    phone = models.CharField(max_length=32, blank=True)
    tenant = models.ForeignKey("tenants.Tenant", null=True, blank=True, on_delete=models.PROTECT,
                               related_name="users")
    owner_group = models.ForeignKey("tenants.OwnerGroup", null=True, blank=True, on_delete=models.PROTECT,
                                    related_name="owners")
    custom_role = models.ForeignKey(Role, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="users")
    must_change_password = models.BooleanField(default=False)
    # Staff profile. `email` comes from AbstractUser.
    gender = models.CharField(max_length=6, blank=True, choices=[("male", "Male"), ("female", "Female")])
    specialty = models.CharField(max_length=120, blank=True)
    years_experience = models.PositiveSmallIntegerField(null=True, blank=True)
    photo_url = models.URLField(max_length=500, blank=True)
    certifications = models.JSONField(default=list, blank=True)  # image addresses
    # Reception staff and employee trainers scan at the door too, so their attendance is recorded.
    biometric_consent = models.BooleanField(default=False)
    machine_id = models.PositiveIntegerField(null=True, blank=True)

    objects = UserManager()

    # createsuperuser no longer asks for a role: UserManager sets apex_admin.
    REQUIRED_FIELDS = []

    def save(self, *args, **kwargs):
        # A Django superuser is always the platform operator (never tenant-scoped).
        if self.is_superuser:
            self.role = R.APEX_ADMIN
            self.tenant = None
            self.owner_group = None
        super().save(*args, **kwargs)

    @property
    def display_name(self):
        return self.get_full_name() or self.username

    @property
    def full_name(self):
        """The name the door shows, as members and freelancers have."""
        return self.display_name
