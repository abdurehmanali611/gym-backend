from rest_framework.routers import DefaultRouter

from apps.accounts.views import RoleViewSet, StaffViewSet

from django.urls import path

from .views import (ApexTenantViewSet, BranchInfoView, BranchRequestViewSet, MyBranchesViewSet, MyGroupView,
                    MyManagersView, PricingRuleViewSet)

router = DefaultRouter()
router.register("apex/tenants", ApexTenantViewSet, basename="apex-tenant")
router.register("apex/pricing-rules", PricingRuleViewSet, basename="apex-pricing-rule")
router.register("my/branches", MyBranchesViewSet, basename="my-branch")
router.register("branch-requests", BranchRequestViewSet, basename="branch-request")
router.register("staff", StaffViewSet, basename="staff")
router.register("roles", RoleViewSet, basename="role")

urlpatterns = [
    path("branch/", BranchInfoView.as_view()),
    path("my/group/", MyGroupView.as_view()),
    path("my/managers/", MyManagersView.as_view()),
] + router.urls
