from django.db import transaction
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from apps.core.audit import record
from apps.core.permissions import ModulePermission
from apps.core.tenancy import TenantContextMixin
from apps.door import services as door
from apps.members.views import evaluation_json
from apps.payments import services as pay
from apps.payments.models import PaymentInstruction

from . import services
from .models import FreelanceClient, FreelanceTrainer
from .serializers import (AcceptFreelancerSerializer, FreelanceClientSerializer, FreelancerSerializer,
                          RegisterFreelancerSerializer, UpdateFreelancerSerializer)


class FreelancerViewSet(TenantContextMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin,
                        mixins.CreateModelMixin, mixins.UpdateModelMixin, mixins.DestroyModelMixin,
                        viewsets.GenericViewSet):
    """Freelance trainers who rent this branch's space. Registered by the
    receptionist, who also approves their space payments."""

    module = "freelancers"
    permission_classes = [ModulePermission]
    serializer_class = FreelancerSerializer
    queryset = FreelanceTrainer.objects.select_related("instruction")
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    action_map = {"accept": "edit", "remove": "edit", "payment_status": "view"}

    def get_queryset(self):
        qs = super().get_queryset()
        p = self.request.query_params
        if p.get("link_status"):
            qs = qs.filter(link_status=p["link_status"])
        if p.get("status"):
            qs = qs.filter(status=p["status"])
        if p.get("q"):
            qs = qs.filter(full_name__icontains=p["q"]) | qs.filter(phone__icontains=p["q"])
        return qs

    def create(self, request, *args, **kwargs):
        ser = RegisterFreelancerSerializer(data=request.data, context=self.get_serializer_context())
        ser.is_valid(raise_exception=True)
        trainer = services.register(self.get_request_tenant(), dict(ser.validated_data), request.user)
        return Response(FreelancerSerializer(trainer).data, status=status.HTTP_201_CREATED)

    @transaction.atomic
    def partial_update(self, request, *args, **kwargs):
        trainer = self.get_object()
        ser = UpdateFreelancerSerializer(data=request.data, partial=True, context={"trainer": trainer})
        ser.is_valid(raise_exception=True)
        d = dict(ser.validated_data)
        was = trainer.status
        if d.get("status", was) != was and trainer.link_status != "active":
            raise ValidationError({"status": "Only an active trainer can be frozen or reactivated."})
        for f in ("full_name", "phone", "status"):
            if f in d:
                setattr(trainer, f, d[f])
        trainer.save()
        fields = {k: d[k] for k in ("billing_cycle", "amount", "is_prepayment", "start_ask_days", "grace_days")
                  if k in d}
        if fields:
            instr = pay.get_instruction(trainer)
            if instr is None:
                raise ValidationError("This trainer has no payment instruction yet; accept them first.")
            for k, v in fields.items():
                setattr(instr, k, v)
            instr.save()
        door.refresh_subject(trainer)
        action_name = "freelancer.updated"
        if trainer.status != was:
            action_name = "freelancer.frozen" if trainer.status == "inactive" else "freelancer.reactivated"
        record(request.user, action_name, tenant=trainer.tenant, entity="freelancer",
               entity_id=trainer.id, **d)
        return Response(FreelancerSerializer(trainer).data)

    def perform_destroy(self, instance):
        services.delete(instance, self.request.user)

    @action(detail=True, methods=["post"])
    def accept(self, request, pk=None):
        trainer = self.get_object()
        if trainer.link_status != "pending":
            raise ValidationError("Only a pending request can be accepted.")
        ser = AcceptFreelancerSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        services.activate(trainer, dict(ser.validated_data), request.user)
        return Response(FreelancerSerializer(trainer).data)

    @action(detail=True, methods=["post"])
    def remove(self, request, pk=None):
        trainer = self.get_object()
        services.remove(trainer, request.user)
        return Response(FreelancerSerializer(trainer).data)

    @action(detail=True, methods=["get"], url_path="payment-status")
    def payment_status(self, request, pk=None):
        trainer = self.get_object()
        ev, req = pay.sync_request(trainer)
        return Response({"status": evaluation_json(ev), "request_id": req.id if req else None})


class FreelanceClientViewSet(TenantContextMixin, mixins.ListModelMixin, viewsets.GenericViewSet):
    """Read-only: trainer clients mirrored for the door, with their door status."""

    module = "freelancers"
    permission_classes = [ModulePermission]
    serializer_class = FreelanceClientSerializer
    queryset = FreelanceClient.objects.select_related("trainer", "door_identity")

    def get_queryset(self):
        qs = super().get_queryset().filter(trainer__deleted_at__isnull=True)
        if self.request.query_params.get("trainer"):
            qs = qs.filter(trainer_id=self.request.query_params["trainer"])
        return qs
