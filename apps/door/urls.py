from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import (BridgeAllowListView, BridgeEventsView, BridgeHeartbeatView, DeviceViewSet, EventViewSet,
                    IdentityViewSet)

router = DefaultRouter()
router.register("door/devices", DeviceViewSet, basename="door-device")
router.register("door/identities", IdentityViewSet, basename="door-identity")
router.register("door/events", EventViewSet, basename="door-event")

urlpatterns = [
    path("bridge/allow-list/", BridgeAllowListView.as_view()),
    path("bridge/events/", BridgeEventsView.as_view()),
    path("bridge/heartbeat/", BridgeHeartbeatView.as_view()),
] + router.urls
