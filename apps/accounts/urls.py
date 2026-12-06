from django.urls import path
from rest_framework_simplejwt.views import TokenRefreshView

from .access import BranchAwareRefreshSerializer
from .views import ChangePasswordView, LoginView, MeView

urlpatterns = [
    path("login/", LoginView.as_view()),
    path("refresh/", TokenRefreshView.as_view(serializer_class=BranchAwareRefreshSerializer)),
    path("me/", MeView.as_view()),
    path("change-password/", ChangePasswordView.as_view()),
]
