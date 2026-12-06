from django.urls import path
from rest_framework.routers import DefaultRouter

from .renewal import BlockedRenewalPayView, BlockedRenewalView, RenewalView
from .views import InvoiceViewSet, PaymentViewSet

router = DefaultRouter()
router.register("apex/invoices", InvoiceViewSet, basename="apex-invoice")
router.register("apex/payments", PaymentViewSet, basename="apex-payment")

urlpatterns = [
    path("apex/renewal/", RenewalView.as_view()),
    path("public/renewal/", BlockedRenewalView.as_view()),
    path("public/renewal/pay/", BlockedRenewalPayView.as_view()),
] + router.urls
