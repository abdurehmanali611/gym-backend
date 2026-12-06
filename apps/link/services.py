"""Link delivery and reconcile.

* `retry_undelivered`: pushes undelivered events to the trainer system with exponential backoff and
  dead-letters an event after `LINK_MAX_ATTEMPTS` failures. Without TRAINER_LINK_URL the link is
  pull-based (the trainer calls GET /api/link/events/) and nothing is pushed.
* `reconcile`: compares what the gym holds about freelancers and their clients with what the trainer
  system last told us (its claims, client PUT/DELETE calls and the event stream), reports drift and
  repairs the safe cases. Running it twice changes nothing the second time.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.request
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from apps.core.audit import record
from apps.door import services as door
from apps.door.models import DoorIdentity
from apps.freelancers.models import FreelanceClient, FreelanceTrainer
from apps.tenants.models import Tenant

from .auth import sign
from .events import emit
from .models import LinkEvent

log = logging.getLogger(__name__)

BACKOFF_BASE_SECONDS = 60
BACKOFF_MAX_SECONDS = 6 * 3600
STALE_PENDING_DAYS = 14


def push_configured() -> bool:
    return bool(settings.TRAINER_LINK_URL and settings.LINK_SHARED_SECRET)


def backoff_seconds(attempts: int) -> int:
    """Wait after the Nth failed attempt: 1 min, 2, 4, ... capped at 6 hours."""
    return min(BACKOFF_BASE_SECONDS * (2 ** max(attempts - 1, 0)), BACKOFF_MAX_SECONDS)


def send_event(ev: LinkEvent) -> None:
    """POST one signed event to the trainer system. Raises on any failure."""
    url, secret = settings.TRAINER_LINK_URL, settings.LINK_SHARED_SECRET
    body = json.dumps({"id": ev.id, "kind": ev.kind, "trainer_ref": ev.trainer_ref, "payload": ev.payload}).encode()
    ts = str(int(time.time()))
    path = "/" + url.split("/", 3)[3] if url.count("/") >= 3 else "/"
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "X-Link-Timestamp": ts,
        "X-Link-Signature": sign(secret, ts, "POST", path, body)})
    with urllib.request.urlopen(req, timeout=10) as resp:
        if not 200 <= resp.status < 300:
            raise RuntimeError(f"trainer system answered {resp.status}")


def retry_undelivered(now=None, limit: int = 200) -> dict:
    now = now or timezone.now()
    out = {"configured": push_configured(), "sent": 0, "failed": 0, "dead": 0, "waiting": 0}
    if not out["configured"]:
        return out
    pending = LinkEvent.objects.filter(delivered_at__isnull=True, dead_at__isnull=True).order_by("id")
    for ev in pending[:limit]:
        if ev.next_attempt_at and ev.next_attempt_at > now:
            out["waiting"] += 1
            continue
        ev.attempts += 1
        try:
            send_event(ev)
        except Exception as exc:
            ev.last_error = str(exc)[:240]
            if ev.attempts >= settings.LINK_MAX_ATTEMPTS:
                ev.dead_at = now
                out["dead"] += 1
                record(None, "link_event.dead_lettered", tenant=ev.tenant, entity="link_event", entity_id=ev.id,
                       kind=ev.kind, attempts=ev.attempts)
            else:
                ev.next_attempt_at = now + timedelta(seconds=backoff_seconds(ev.attempts))
            out["failed"] += 1
        else:
            ev.delivered_at, ev.last_error, ev.next_attempt_at = now, "", None
            out["sent"] += 1
        ev.save(update_fields=["attempts", "delivered_at", "last_error", "next_attempt_at", "dead_at"])
    return out


def revive_dead_events() -> int:
    """Give dead-lettered events another full round of attempts (manual, after the trainer system is fixed)."""
    return LinkEvent.objects.filter(dead_at__isnull=False, delivered_at__isnull=True).update(
        dead_at=None, attempts=0, next_attempt_at=None)


# --- drift -------------------------------------------------------------------------------------


def _latest_link_kind(trainer: FreelanceTrainer) -> str | None:
    ev = LinkEvent.objects.filter(tenant=trainer.tenant, trainer_ref=trainer.trainer_ref,
                                  kind__in=["link_activated", "link_removed"]).order_by("-id").first()
    return ev.kind if ev else None


def _item(code, severity, entity, obj, detail, **extra):
    return {"code": code, "severity": severity, "entity": entity, "id": obj.id, "tenant": obj.tenant_id,
            "detail": detail, "repaired": False, "action": None, **extra}


def find_drift(tenant=None) -> list[dict]:
    trainers = FreelanceTrainer.objects.select_related("tenant")
    clients = FreelanceClient.objects.select_related("tenant", "trainer")
    if tenant is not None:
        trainers, clients = trainers.filter(tenant=tenant), clients.filter(tenant=tenant)
    items = []
    now = timezone.now()

    for t in trainers:
        if t.link_status == "active":
            if not t.trainer_ref:
                items.append(_item("active_without_trainer_ref", "warning", "freelancer", t,
                                   "Active at the gym but the trainer system never claimed it; nobody receives its events."))
            elif _latest_link_kind(t) != "link_activated":
                items.append(_item("link_event_missing", "repairable", "freelancer", t,
                                   "The trainer system was never told this trainer is active.",
                                   fix="emit_link_activated"))
            if t.machine_id is None:
                items.append(_item("missing_machine_id", "warning", "freelancer", t,
                                   "Active trainer without a machine ID: the door cannot admit them."))
        elif t.link_status == "removed" and t.trainer_ref and _latest_link_kind(t) != "link_removed":
            items.append(_item("link_event_missing", "repairable", "freelancer", t,
                               "The trainer system was never told this trainer was removed.",
                               fix="emit_link_removed"))
        elif t.link_status == "pending" and now - t.created_at > timedelta(days=STALE_PENDING_DAYS):
            items.append(_item("stale_pending_claim", "warning", "freelancer", t,
                               f"Waiting for the receptionist for more than {STALE_PENDING_DAYS} days."))
        if t.machine_id is not None and not DoorIdentity.objects.filter(freelancer=t).exists():
            items.append(_item("door_identity_missing", "repairable", "freelancer", t,
                               "No door identity for this trainer.", fix="sync_identity"))
        elif t.machine_id is not None:
            allowed, _until, _reason = door.compute_access(t)
            ident = DoorIdentity.objects.get(freelancer=t)
            if ident.allowed != allowed:
                items.append(_item("door_identity_stale", "repairable", "freelancer", t,
                                   f"Door says allowed={ident.allowed}, payment state says {allowed}.",
                                   fix="sync_identity"))

    for c in clients:
        trainer = c.trainer
        if trainer.tenant_id != c.tenant_id:
            items.append(_item("client_trainer_branch_mismatch", "warning", "freelance_client", c,
                               "The client belongs to a different branch than their trainer."))
            continue
        if c.status == "active" and trainer.link_status != "active":
            items.append(_item("client_active_trainer_not_linked", "repairable", "freelance_client", c,
                               f"Client is active but their trainer is {trainer.link_status}; the trainer system "
                               "removed the link, so the client must not be admitted.", fix="deactivate_client"))
        if c.machine_id is None and c.status == "active":
            items.append(_item("missing_machine_id", "warning", "freelance_client", c,
                               "Active client without a machine ID."))
        elif c.machine_id is not None:
            ident = DoorIdentity.objects.filter(client=c).first()
            allowed, _until, _reason = door.compute_access(c)
            if ident is None:
                items.append(_item("door_identity_missing", "repairable", "freelance_client", c,
                                   "No door identity for this client.", fix="sync_identity"))
            elif ident.allowed != allowed:
                items.append(_item("door_identity_stale", "repairable", "freelance_client", c,
                                   f"Door says allowed={ident.allowed}, payment state says {allowed}.",
                                   fix="sync_identity"))

    dead = LinkEvent.objects.filter(delivered_at__isnull=True, dead_at__isnull=False)
    if tenant is not None:
        dead = dead.filter(tenant=tenant)
    for ev in dead:
        items.append({"code": "dead_event", "severity": "warning", "entity": "link_event", "id": ev.id,
                      "tenant": ev.tenant_id, "repaired": False, "action": None,
                      "detail": f"{ev.kind} for {ev.trainer_ref} failed {ev.attempts} times: {ev.last_error}"})
    return items


def _repair(item: dict) -> bool:
    fix = item.get("fix")
    if item["entity"] == "freelancer":
        trainer = FreelanceTrainer.objects.select_related("tenant").get(pk=item["id"])
        if fix == "emit_link_activated":
            emit(trainer.tenant, "link_activated", trainer.trainer_ref, status="active", reconciled=True)
        elif fix == "emit_link_removed":
            emit(trainer.tenant, "link_removed", trainer.trainer_ref, status="removed", reconciled=True)
        elif fix == "sync_identity":
            door.refresh_subject(trainer)
        else:
            return False
        return True
    if item["entity"] == "freelance_client":
        client = FreelanceClient.objects.select_related("tenant", "trainer").get(pk=item["id"])
        if fix == "deactivate_client":
            client.status = "inactive"
            client.save(update_fields=["status", "updated_at"])
        elif fix != "sync_identity":
            return False
        door.sync_identity(client)
        return True
    return False


def reconcile(tenant=None, *, repair: bool = True, retry: bool = True, now=None) -> dict:
    """Retry deliveries, find drift and (unless `repair` is False) fix the safe cases."""
    report = {"retry": retry_undelivered(now) if retry else None}
    items = find_drift(tenant)
    if repair:
        for item in items:
            if item["severity"] == "repairable" and item.get("fix"):
                try:
                    item["repaired"] = _repair(item)
                except Exception:
                    log.exception("reconcile repair failed for %s", item)
                if item["repaired"]:
                    item["action"] = item["fix"]
                    record(None, "link.reconciled", tenant=Tenant.objects.filter(pk=item["tenant"]).first(),
                           entity=item["entity"],
                           entity_id=item["id"], code=item["code"], repair=item["fix"])
    for item in items:
        item.pop("fix", None)
    report["drift"] = items
    report["summary"] = {"found": len(items), "repaired": sum(i["repaired"] for i in items),
                         "needs_attention": sum(not i["repaired"] for i in items)}
    return report
