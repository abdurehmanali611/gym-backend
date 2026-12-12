from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/auth/", include("apps.accounts.urls")),
    path("api/", include("apps.tenants.urls")),
    path("api/", include("apps.members.urls")),
    path("api/", include("apps.payments.urls")),
    path("api/", include("apps.billing.urls")),
    path("api/", include("apps.door.urls")),
    path("api/", include("apps.freelancers.urls")),
    path("api/link/", include("apps.link.urls")),
    path("api/", include("apps.reports.urls")),
    path("api/", include("apps.notifications.urls")),
    path("api/", include("apps.classes.urls")),
    path("api/", include("apps.workouts.urls")),
    path("api/", include("apps.chat.urls")),
    path("api/", include("apps.cashbook.urls")),
    path("api/", include("apps.apex.urls")),
    path("api/", include("apps.remarks.urls")),
    path("api/", include("apps.core.urls")),
]
