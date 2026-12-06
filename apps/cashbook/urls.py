from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import ClosingViewSet, DailyView, ExpenseViewSet

router = DefaultRouter()
router.register("expenses", ExpenseViewSet, basename="expense")
router.register("cash-closings", ClosingViewSet, basename="cash-closing")

urlpatterns = [path("cashbook/daily/", DailyView.as_view())] + router.urls
