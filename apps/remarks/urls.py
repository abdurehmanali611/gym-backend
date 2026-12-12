from django.urls import path

from . import views

urlpatterns = [
    path("remarks/outcomes/", views.Outcomes.as_view()),
    path("remarks/outcomes/<int:session_id>/", views.MarkOutcome.as_view()),
    path("remarks/reviews/", views.Reviews.as_view()),
    path("remarks/reviews/<str:kind>/<int:pk>/", views.Decide.as_view()),
    path("remarks/feedback/", views.Feedback.as_view()),
    path("remarks/activity/", views.Activity.as_view()),
    path("remarks/report/", views.Report.as_view()),
    path("trainer/remarks/", views.MyRemarks.as_view()),
    path("trainer/remarks/<str:what>/<int:pk>/acknowledge/", views.Acknowledge.as_view()),
    path("trainer/day/", views.MyDay.as_view()),
]
