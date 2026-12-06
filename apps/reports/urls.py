from django.urls import path

from .detail import SectionListView, SectionView
from .views import GroupView, SummaryView

urlpatterns = [
    path("reports/summary/", SummaryView.as_view()),
    path("reports/group/", GroupView.as_view()),
    path("reports/detail/", SectionListView.as_view()),
    path("reports/detail/<str:section>/", SectionView.as_view()),
]
