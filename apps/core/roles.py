"""Roles, modules and the default permission templates.

Permissions are module x action. Templates ship with the platform; a manager can
create custom roles per tenant (see accounts.Role) built on one of the staff base
roles. Approving a payment request is never delegable: it requires the effective
base role to be `receptionist`.
"""

APEX_ADMIN = "apex_admin"
SALES_AGENT = "sales_agent"
OWNER = "owner"
MANAGER = "manager"
RECEPTIONIST = "receptionist"
EMPLOYEE_TRAINER = "employee_trainer"
MEMBER = "member"

ROLE_CHOICES = [
    (APEX_ADMIN, "Apex admin"),
    (SALES_AGENT, "Sales agent"),
    (OWNER, "Owner"),
    (MANAGER, "Manager"),
    (RECEPTIONIST, "Receptionist"),
    (EMPLOYEE_TRAINER, "Employee trainer"),
    (MEMBER, "Member"),
]

PLATFORM_ROLES = {APEX_ADMIN, SALES_AGENT}
STAFF_ROLES = {MANAGER, RECEPTIONIST, EMPLOYEE_TRAINER}
# Roles a custom (tenant) role can be built on.
CUSTOM_ROLE_BASES = {RECEPTIONIST, EMPLOYEE_TRAINER}

VIEW, CREATE, EDIT, DELETE, APPROVE = "view", "create", "edit", "delete", "approve"
ACTIONS = [VIEW, CREATE, EDIT, DELETE, APPROVE]

MODULES = [
    "members", "plans", "instructions", "payments", "bank_accounts", "staff", "roles",
    "reports", "audit", "settings", "apex", "tenants", "branches", "walkins", "door", "freelancers",
    # phase 2
    "classes", "workouts", "announcements", "cashbook", "notifications", "group",
    "platform", "leads", "agents", "support", "feedback",
    # what the front desk records about trainers
    "remarks",
]

_ALL = {VIEW, CREATE, EDIT, DELETE}

TEMPLATES: dict[str, dict[str, set[str]]] = {
    APEX_ADMIN: {m: set(ACTIONS) for m in MODULES},
    SALES_AGENT: {"tenants": {VIEW}, "leads": {VIEW, CREATE, EDIT}, "agents": {VIEW},
                  "notifications": {VIEW, EDIT}},
    OWNER: {
        "members": {VIEW}, "plans": {VIEW}, "instructions": {VIEW}, "payments": {VIEW},
        "bank_accounts": {VIEW}, "staff": {VIEW, CREATE, EDIT}, "reports": {VIEW}, "audit": {VIEW},
        "apex": {VIEW, CREATE}, "branches": {VIEW, CREATE},
        "walkins": {VIEW}, "door": {VIEW}, "freelancers": {VIEW},
        "classes": {VIEW}, "workouts": {VIEW}, "announcements": {VIEW}, "cashbook": {VIEW},
        "notifications": {VIEW, EDIT}, "group": {VIEW, EDIT}, "support": {VIEW, CREATE},
        "feedback": {VIEW, CREATE},
    },
    # Manager: branch admin. Everything operational except approving payments and registering members.
    MANAGER: {
        "members": {VIEW, EDIT, DELETE},  # registering members is the receptionist's job
        "plans": _ALL, "instructions": _ALL, "payments": {VIEW},
        "bank_accounts": _ALL, "staff": _ALL, "roles": _ALL, "reports": {VIEW},
        "audit": {VIEW}, "settings": {VIEW, EDIT}, "apex": {VIEW, CREATE},
        "walkins": {VIEW}, "door": _ALL, "freelancers": {VIEW, EDIT, DELETE},
        "classes": _ALL, "workouts": {VIEW}, "announcements": _ALL, "cashbook": _ALL | {APPROVE},
        "notifications": {VIEW, EDIT}, "support": {VIEW, CREATE}, "feedback": {VIEW, CREATE},
        "remarks": {VIEW},
    },
    RECEPTIONIST: {
        "members": {VIEW, CREATE, EDIT, DELETE}, "plans": {VIEW}, "instructions": {VIEW, CREATE, EDIT},
        "payments": {VIEW, CREATE, EDIT, APPROVE}, "bank_accounts": {VIEW},
        "walkins": {VIEW, CREATE, EDIT, DELETE}, "door": {VIEW}, "freelancers": {VIEW, CREATE, EDIT, DELETE},
        "classes": {VIEW, EDIT}, "workouts": {VIEW}, "announcements": {VIEW},  # the manager makes the classes
        "cashbook": {VIEW, CREATE}, "notifications": {VIEW, EDIT}, "feedback": {VIEW, CREATE},
        "remarks": {VIEW, CREATE, EDIT},
    },
    EMPLOYEE_TRAINER: {"members": {VIEW}, "plans": {VIEW}, "classes": {VIEW, EDIT}, "workouts": _ALL,
                       "announcements": {VIEW}, "notifications": {VIEW, EDIT}},
    MEMBER: {},
}
