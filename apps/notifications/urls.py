from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import (AnnouncementFeedView, AnnouncementViewSet, MyAnnouncementsView, MyNotificationViewSet, NotificationViewSet,
                    PushTokenView)

router = DefaultRouter()
router.register("announcements", AnnouncementViewSet, basename="announcement")
router.register("notifications", NotificationViewSet, basename="notification")
router.register("me/notifications", MyNotificationViewSet, basename="my-notification")

urlpatterns = [
    path("announcements/feed/", AnnouncementFeedView.as_view()),
    path("me/announcements/", MyAnnouncementsView.as_view()),
    path("push-tokens/", PushTokenView.as_view()),
] + router.urls
