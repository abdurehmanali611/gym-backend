from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import (BookingViewSet, MyBookingsView, MyClassViewSet, SessionViewSet, TemplateViewSet,
                    TrainerScheduleView)

router = DefaultRouter()
router.register("class-templates", TemplateViewSet, basename="class-template")
router.register("class-sessions", SessionViewSet, basename="class-session")
router.register("class-bookings", BookingViewSet, basename="class-booking")
router.register("me/classes", MyClassViewSet, basename="my-class")

urlpatterns = [
    path("trainer/schedule/", TrainerScheduleView.as_view()),
    path("me/bookings/", MyBookingsView.as_view()),
] + router.urls
