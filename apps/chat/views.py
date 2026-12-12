from django.db.models import Count, Max, Q
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.generics import get_object_or_404
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core import roles as R
from apps.core.permissions import ModulePermission, effective_base_role
from apps.members.models import Member
from apps.notifications.services import notify, notify_many

from .models import ChatMessage

# The newest messages of a conversation that are sent to a screen.
HISTORY = 200


class MessageSerializer(serializers.ModelSerializer):
    """A message is text, pictures, or both."""

    images = serializers.ListField(
        child=serializers.URLField(max_length=500), required=False, max_length=ChatMessage.MAX_IMAGES,
        error_messages={"max_length": f"Attach up to {ChatMessage.MAX_IMAGES} images."})

    class Meta:
        model = ChatMessage
        fields = ["id", "body", "images", "from_member", "created_at"]
        read_only_fields = ["id", "from_member", "created_at"]

    def validate(self, attrs):
        attrs.setdefault("body", "")
        attrs.setdefault("images", [])
        if not attrs["body"] and not attrs["images"]:
            raise serializers.ValidationError({"body": "Write a message or add a picture."})
        return attrs


class AudienceSerializer(serializers.Serializer):
    """Who a broadcast goes to; leaving it out means every assigned member."""

    members = serializers.ListField(child=serializers.IntegerField(), allow_empty=False, required=False)


def _content(request) -> dict:
    """`{body, images}` as sent."""
    serializer = MessageSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


def _preview(body: str, images) -> str:
    """The line a list or a notification shows for a message."""
    if body:
        return body
    return "Sent an image" if len(images) == 1 else f"Sent {len(images)} images"


def _history(member, trainer):
    newest = ChatMessage.objects.filter(member=member, trainer=trainer).order_by("-created_at", "-id")[:HISTORY]
    return MessageSerializer(reversed(list(newest)), many=True).data


def _mark_read(member, trainer, *, from_member: bool) -> int:
    return ChatMessage.objects.filter(member=member, trainer=trainer, from_member=from_member,
                                      read_at__isnull=True).update(read_at=timezone.now())


# --- trainer ------------------------------------------------------------------------


class _TrainerView(APIView):
    """Employee trainers only, and only for members assigned to them."""

    permission_classes = [ModulePermission]
    module = "workouts"

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if effective_base_role(request.user) != R.EMPLOYEE_TRAINER:
            raise PermissionDenied("Only trainers have client chats.")

    def mine(self):
        return Member.objects.filter(tenant_id=self.request.user.tenant_id, assigned_trainer=self.request.user)

    def member(self, pk):
        member = get_object_or_404(Member.objects.filter(tenant_id=self.request.user.tenant_id), pk=pk)
        if member.assigned_trainer_id != self.request.user.id:
            raise PermissionDenied("This member is not assigned to you.")
        return member


class TrainerChatsView(_TrainerView):
    """`GET /trainer/chats/` - unread count and latest line of each conversation."""

    def get(self, request):
        messages = ChatMessage.objects.filter(trainer=request.user, member__in=self.mine())
        rows = list(messages.order_by().values("member_id").annotate(
            last_id=Max("id"), unread=Count("id", filter=Q(from_member=True, read_at__isnull=True))))
        last = ChatMessage.objects.in_bulk([r["last_id"] for r in rows])
        out = []
        for r in sorted(rows, key=lambda r: r["last_id"], reverse=True):
            m = last[r["last_id"]]
            out.append({"member": r["member_id"], "unread": r["unread"],
                        "last_message": {"body": _preview(m.body, m.images), "created_at": m.created_at, "from_member": m.from_member}})
        return Response(out)


class TrainerMessagesView(_TrainerView):
    """`GET|POST /trainer/chats/{member}/messages/`."""

    def get(self, request, member_id):
        return Response(_history(self.member(member_id), request.user))

    def post(self, request, member_id):
        member = self.member(member_id)
        message = ChatMessage.objects.create(tenant=member.tenant, member=member, trainer=request.user,
                                             from_member=False, **_content(request))
        if member.user is not None:
            notify(member.user, "chat_message", request.user.display_name, _preview(message.body, message.images),
                   data={"trainer_id": request.user.id}, tenant=member.tenant)
        return Response(MessageSerializer(message).data, status=status.HTTP_201_CREATED)


class TrainerReadView(_TrainerView):
    def post(self, request, member_id):
        _mark_read(self.member(member_id), request.user, from_member=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


class TrainerBroadcastView(_TrainerView):
    """`POST /trainer/chats/broadcast/` - the same message into the own chat of each assigned member,
    or of those listed in `members`."""

    def post(self, request):
        content = _content(request)
        audience = AudienceSerializer(data=request.data)
        audience.is_valid(raise_exception=True)
        chosen = audience.validated_data.get("members")
        mine = self.mine().select_related("user", "tenant")
        if chosen is not None:
            mine = mine.filter(pk__in=chosen)
        members = list(mine)
        # One stranger in the list stops the whole send, so nothing goes out half as intended.
        if chosen is not None and len(members) != len(set(chosen)):
            raise PermissionDenied("Some of these members are not assigned to you.")
        ChatMessage.objects.bulk_create([
            ChatMessage(tenant=m.tenant, member=m, trainer=request.user, from_member=False, **content)
            for m in members])
        users = [m.user for m in members if m.user is not None]
        if users:
            notify_many(users, "chat_message", request.user.display_name, _preview(content["body"], content["images"]),
                        data={"trainer_id": request.user.id}, tenant=members[0].tenant)
        return Response({"sent": len(members)}, status=status.HTTP_201_CREATED)


# --- member (gym-client) ------------------------------------------------------------


class _MyView(APIView):
    permission_classes = [IsAuthenticated]

    def me(self):
        member = getattr(self.request.user, "member_profile", None)
        if member is None or self.request.user.role != R.MEMBER:
            raise NotFound("No member profile is linked to this login.")
        return member


class MyChatView(_MyView):
    """`GET /me/chat/` - who the member can write to, and how much is unread."""

    def get(self, request):
        member = self.me()
        trainer = member.assigned_trainer
        if trainer is None:
            return Response({"trainer": None, "unread": 0})
        unread = ChatMessage.objects.filter(member=member, trainer=trainer, from_member=False,
                                            read_at__isnull=True).count()
        return Response({"trainer": {"id": trainer.id, "name": trainer.display_name,
                                     "photo_url": trainer.photo_url}, "unread": unread})


class MyMessagesView(_MyView):
    """`GET|POST /me/chat/messages/` - the conversation with the current trainer."""

    def get(self, request):
        member = self.me()
        if member.assigned_trainer is None:
            return Response([])
        return Response(_history(member, member.assigned_trainer))

    def post(self, request):
        member = self.me()
        trainer = member.assigned_trainer
        if trainer is None:
            raise PermissionDenied("No trainer is assigned to you yet.")
        message = ChatMessage.objects.create(tenant=member.tenant, member=member, trainer=trainer,
                                             from_member=True, **_content(request))
        notify(trainer, "chat_message", member.full_name, _preview(message.body, message.images), data={"member_id": member.id},
               tenant=member.tenant)
        return Response(MessageSerializer(message).data, status=status.HTTP_201_CREATED)


class MyReadView(_MyView):
    def post(self, request):
        member = self.me()
        if member.assigned_trainer is not None:
            _mark_read(member, member.assigned_trainer, from_member=False)
        return Response(status=status.HTTP_204_NO_CONTENT)
