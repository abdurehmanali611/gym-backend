from django.http import JsonResponse
from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import AuditViewSet


def health(_request):
    return JsonResponse({"status": "ok"})


router = DefaultRouter()
router.register("audit", AuditViewSet, basename="audit")

urlpatterns = [path("health/", health)] + router.urls
