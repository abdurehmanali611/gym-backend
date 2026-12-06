from .models import LinkEvent


def emit(tenant, kind: str, trainer_ref: str | None, **payload):
    """Queue an event for the trainer system. Skipped when the trainer is not
    linked yet (there is nobody to tell)."""
    if not trainer_ref:
        return None
    return LinkEvent.objects.create(tenant=tenant, kind=kind, trainer_ref=trainer_ref,
                                    payload={"tin": tenant.tin, **{k: _plain(v) for k, v in payload.items()}})


def _plain(v):
    return v if isinstance(v, (int, float, bool, str, type(None), list, dict)) else str(v)
