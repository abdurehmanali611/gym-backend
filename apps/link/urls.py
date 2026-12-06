from django.urls import path

from . import views

urlpatterns = [
    path("tenants/by-tin/<str:tin>/", views.TenantByTinView.as_view()),
    path("tenants/<str:tin>/bank-accounts/", views.TenantBankAccountsView.as_view()),
    path("freelancers/claim/", views.ClaimView.as_view()),
    path("freelancers/<str:trainer_ref>/payments/", views.TrainerPaymentsView.as_view()),
    path("freelancers/<str:trainer_ref>/payments/<int:request_id>/submit/", views.TrainerSubmitView.as_view()),
    path("freelance-clients/<str:source_ref>/", views.FreelanceClientView.as_view()),
    path("events/", views.EventsView.as_view()),
    path("events/ack/", views.EventsAckView.as_view()),
]
