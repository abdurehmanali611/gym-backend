from django.utils import timezone
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.generics import ListAPIView
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from django.db.models import Q

from apps.core import roles as R
from apps.core.audit import record
from apps.core.permissions import ModulePermission
from apps.core.tenancy import TenantContextMixin

from . import services
from .models import Announcement, Notification, PushToken


class AnnouncementSerializer(serializers.ModelSerializer):
    created_by_name = serializers.CharField(source="created_by.display_name", read_only=True, default=None)

    class Meta:
        model = Announcement
        fields = ["id", "title", "body", "audience", "published_at", "expires_at", "created_by",
                  "created_by_name", "created_at", "updated_at"]
        read_only_fields = ["id", "created_by", "created_at", "updated_at"]
        extra_kwargs = {"published_at": {"required": False}}

    def validate(self, attrs):
        pub = attrs.get("published_at") or getattr(self.instance, "published_at", None)
        exp = attrs.get("expires_at", getattr(self.instance, "expires_at", None))
        if pub and exp and exp <= pub:
            raise serializers.ValidationError({"expires_at": "Must be after the publish time."})
        return attrs


class MyAnnouncementSerializer(serializers.ModelSerializer):
    class Meta:
        model = Announcement
        fields = ["id", "title", "body", "published_at", "expires_at"]


class FeedSerializer(serializers.ModelSerializer):
    created_by_name = serializers.CharField(source="created_by.display_name", read_only=True, default=None)
    is_expired = serializers.SerializerMethodField()

    class Meta:
        model = Announcement
        fields = ["id", "title", "body", "audience", "published_at", "expires_at", "updated_at",
                  "created_by_name", "is_expired"]

    def get_is_expired(self, obj):
        return obj.expires_at is not None and obj.expires_at <= timezone.now()


class FeedPagination(PageNumberPagination):
    page_size = 200
    page_size_query_param = "page_size"
    max_page_size = 500


# Which audiences each role reads. Staff means receptionists and employee trainers only.
FEED_AUDIENCES = {
    R.MEMBER: ["member", "all"],
    R.RECEPTIONIST: ["staff", "all"],
    R.EMPLOYEE_TRAINER: ["staff", "all"],
    R.MANAGER: ["member", "staff", "all"],
}


class AnnouncementFeedView(ListAPIView):
    """Read-only feed for the signed-in user: published announcements of their own branch whose
    audience fits their role, newest first, expired ones included (`is_expired`). Dismissing is
    per device on the client, so there is nothing to write here."""

    permission_classes = [IsAuthenticated]
    serializer_class = FeedSerializer
    pagination_class = FeedPagination

    def get_queryset(self):
        user = self.request.user
        audiences = FEED_AUDIENCES.get(user.role)
        if not audiences or not user.tenant_id:
            return Announcement.objects.none()
        return (Announcement.objects.filter(tenant_id=user.tenant_id, audience__in=audiences,
                                            published_at__lte=timezone.now())
                .select_related("created_by").order_by("-published_at", "-id"))


class AnnouncementViewSet(TenantContextMixin, viewsets.ModelViewSet):
    """The manager manages announcements for the branch; everyone else reads (see the feed)."""

    module = "announcements"
    permission_classes = [ModulePermission]
    serializer_class = AnnouncementSerializer
    queryset = Announcement.objects.select_related("created_by")

    def get_queryset(self):
        qs = super().get_queryset()
        p = self.request.query_params
        if p.get("audience"):
            qs = qs.filter(audience=p["audience"])
        if p.get("active") == "1":
            now = timezone.now()
            qs = qs.filter(published_at__lte=now).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        return qs

    def perform_create(self, serializer):
        obj = serializer.save(tenant=self.get_request_tenant(), created_by=self.request.user,
                              published_at=serializer.validated_data.get("published_at") or timezone.now())
        record(self.request.user, "announcement.created", tenant=obj.tenant, entity="announcement",
               entity_id=obj.id, audience=obj.audience)
        services.announce(obj)

    def perform_update(self, serializer):
        obj = serializer.save()
        record(self.request.user, "announcement.updated", tenant=obj.tenant, entity="announcement",
               entity_id=obj.id)

    def perform_destroy(self, instance):
        record(self.request.user, "announcement.deleted", tenant=instance.tenant, entity="announcement",
               entity_id=instance.id)
        instance.delete()


class MyAnnouncementsView(ListAPIView):
    """gym-client: published, unexpired announcements for the member's branch."""

    permission_classes = [IsAuthenticated]
    serializer_class = MyAnnouncementSerializer

    def get_queryset(self):
        user = self.request.user
        if user.role != R.MEMBER or not user.tenant_id:
            return Announcement.objects.none()
        now = timezone.now()
        return Announcement.objects.filter(tenant_id=user.tenant_id, audience__in=["member", "all"],
                                           published_at__lte=now).filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=now))


class NotificationSerializer(serializers.ModelSerializer):
    is_read = serializers.SerializerMethodField()

    class Meta:
        model = Notification
        fields = ["id", "kind", "title", "body", "data", "is_read", "read_at", "created_at"]

    def get_is_read(self, obj):
        return obj.read_at is not None


class NotificationViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """The signed-in user's own notifications. `?unread=1` filters."""

    module = "notifications"
    permission_classes = [ModulePermission]
    serializer_class = NotificationSerializer
    allow_when_locked = True  # a locked branch still has to be told why
    perm_map = {"read": "edit", "read_all": "edit", "unread_count": "view"}

    def get_queryset(self):
        qs = Notification.objects.filter(user=self.request.user)
        if self.request.query_params.get("unread") in ("1", "true"):
            qs = qs.filter(read_at__isnull=True)
        return qs

    @action(detail=True, methods=["post"])
    def read(self, request, pk=None):
        n = self.get_object()
        if n.read_at is None:
            n.read_at = timezone.now()
            n.save(update_fields=["read_at", "updated_at"])
        return Response(NotificationSerializer(n).data)

    @action(detail=False, methods=["post"], url_path="read-all")
    def read_all(self, request):
        n = Notification.objects.filter(user=request.user, read_at__isnull=True).update(
            read_at=timezone.now())
        return Response({"marked": n, "unread": 0})

    @action(detail=False, methods=["get"], url_path="unread-count")
    def unread_count(self, request):
        return Response({"unread": Notification.objects.filter(user=request.user, read_at__isnull=True).count()})


class MyNotificationViewSet(NotificationViewSet):
    """Same data for gym-client, which has no module permissions."""

    permission_classes = [IsAuthenticated]


class PushTokenView(APIView):
    """POST {token, platform} registers (or moves) a device token to the caller;
    DELETE {token} (or ?token=) removes it, e.g. on sign-out."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        token = str(request.data.get("token", "")).strip()
        platform = request.data.get("platform", "android")
        if not token:
            raise ValidationError({"token": "This field is required."})
        if len(token) > 200:
            raise ValidationError({"token": "Too long."})
        if platform not in ("ios", "android", "web"):
            raise ValidationError({"platform": "Use ios, android or web."})
        services.register_push_token(request.user, token, platform)
        return Response({"registered": True}, status=status.HTTP_201_CREATED)

    def delete(self, request):
        token = str(request.data.get("token") or request.query_params.get("token") or "").strip()
        if not token:
            raise ValidationError({"token": "This field is required."})
        PushToken.objects.filter(user=request.user, token=token).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
