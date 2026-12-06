from datetime import date

from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.core import roles as R
from apps.members.models import MembershipPlan
from apps.tenants.models import OwnerGroup, Tenant


def make_tenant(name="Alpha Gym", tin="1000000001", group=None, **kw):
    group = group or OwnerGroup.objects.create(name=f"{name} group")
    return Tenant.objects.create(name=name, tin=tin, status="active", owner_group=group, **kw)


def make_user(username, role, tenant=None, group=None, password="Passw0rd!x"):
    u = User(username=username, role=role, tenant=tenant, owner_group=group)
    u.set_password(password)
    u.save()
    return u


def client_for(user):
    c = APIClient()
    c.force_authenticate(user)
    return c


def make_plan(tenant, name="Monthly", cycle="monthly", price="1500"):
    return MembershipPlan.objects.create(tenant=tenant, name=name, cycle=cycle, price=price)


def member_payload(**over):
    body = {"full_name": "Abel Tesfaye", "phone": "0911000001", "biometric_consent": True,
            "joined_on": date(2026, 3, 1).isoformat()}
    body.update(over)
    return body


class Branch:
    """A tenant with its usual staff, for tests."""

    def __init__(self, name="Alpha Gym", tin="1000000001", group=None):
        self.tenant = make_tenant(name, tin, group)
        slug = tin
        self.manager = make_user(f"mgr{slug}", R.MANAGER, self.tenant)
        self.receptionist = make_user(f"rec{slug}", R.RECEPTIONIST, self.tenant)
        self.plan = make_plan(self.tenant)


def make_member(branch, phone="0911000001", paid=True, login=True, name=None):
    """A registered member (through the API, so the instruction and machine ID exist). `paid=True` takes the
    first payment in cash, so the member is covered; `paid=False` leaves the first cycle unpaid (blocked).
    Returns (member, user_or_None)."""
    from apps.members.models import Member

    c = client_for(branch.receptionist)
    body = {"full_name": name or f"Member {phone}", "phone": phone, "biometric_consent": True,
            "plan": branch.plan.id}
    if paid:
        body["first_payment"] = {"method": "cash"}
    r = c.post("/api/members/", body, format="json")
    assert r.status_code == 201, r.content
    member = Member.objects.get(pk=r.json()["id"])
    user = None
    if login:
        cred = c.post(f"/api/members/{member.id}/issue-credentials/", {}, format="json").json()
        user = User.objects.get(username=cred["username"])
        member.refresh_from_db()
    return member, user


def walkin_plan(branch, price, hours=24):
    """A walk-in plan of the branch (made once per price and length)."""
    from apps.members.models import MembershipPlan

    plan, _ = MembershipPlan.objects.get_or_create(
        tenant=branch.tenant, name=f"Walk-in {hours}h {price}",
        defaults={"cycle": "daily", "price": price, "walkin_hours": hours})
    return plan.id
