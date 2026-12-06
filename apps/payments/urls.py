from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import (BankAccountViewSet, InstructionViewSet, MyBankAccountsView, MyPaymentRequestViewSet,
                    PaymentRequestViewSet, WalkInViewSet)

router = DefaultRouter()
router.register("bank-accounts", BankAccountViewSet, basename="bank-account")
router.register("payment-instructions", InstructionViewSet, basename="instruction")
router.register("walk-ins", WalkInViewSet, basename="walk-in")
router.register("payment-requests", PaymentRequestViewSet, basename="payment-request")
router.register("me/payment-requests", MyPaymentRequestViewSet, basename="my-payment-request")

urlpatterns = [path("me/bank-accounts/", MyBankAccountsView.as_view())] + router.urls
