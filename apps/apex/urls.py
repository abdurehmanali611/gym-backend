from django.urls import path
from rest_framework.routers import DefaultRouter

from .gym_signup import (GymSignupViewSet, PublicGymSignupPaymentView, PublicGymSignupStatusView,
                         PublicGymSignupView, PublicQuoteView)

from .views import (AgentViewSet, FeedbackViewSet, LeadViewSet, OwnerGroupViewSet, OwnerViewSet,
                    PublicSignupView, SummaryView, SupportThreadViewSet)

router = DefaultRouter()
router.register("apex/leads", LeadViewSet, basename="apex-lead")
router.register("apex/gym-signups", GymSignupViewSet, basename="apex-gym-signup")
router.register("apex/agents", AgentViewSet, basename="apex-agent")
router.register("apex/owners", OwnerViewSet, basename="apex-owner")
router.register("apex/owner-groups", OwnerGroupViewSet, basename="apex-owner-group")
router.register("feedback", FeedbackViewSet, basename="feedback")
router.register("support/threads", SupportThreadViewSet, basename="support-thread")

urlpatterns = [
    path("public/signups/", PublicSignupView.as_view()),
    path("public/pricing/quote/", PublicQuoteView.as_view()),
    path("public/gym-signups/", PublicGymSignupView.as_view()),
    path("public/gym-signups/<uuid:token>/", PublicGymSignupStatusView.as_view()),
    path("public/gym-signups/<uuid:token>/payment/", PublicGymSignupPaymentView.as_view()),
    path("apex/summary/", SummaryView.as_view()),
] + router.urls
