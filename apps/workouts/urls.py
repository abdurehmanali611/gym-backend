from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import MyPlanViewSet, MyProgressViewSet, PlanViewSet, ProgressViewSet, TrainerClientsView

router = DefaultRouter()
router.register("workout-plans", PlanViewSet, basename="workout-plan")
router.register("progress", ProgressViewSet, basename="progress")
router.register("me/workout-plans", MyPlanViewSet, basename="my-workout-plan")
router.register("me/progress", MyProgressViewSet, basename="my-progress")

urlpatterns = [path("trainer/clients/", TrainerClientsView.as_view())] + router.urls
