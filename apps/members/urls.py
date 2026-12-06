from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import MemberViewSet, MyMemberView, PlanViewSet, TrainerListView

router = DefaultRouter()
router.register("plans", PlanViewSet, basename="plan")
router.register("members", MemberViewSet, basename="member")

urlpatterns = [path("me/member/", MyMemberView.as_view()), path("trainers/", TrainerListView.as_view())] + router.urls
