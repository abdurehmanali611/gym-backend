from rest_framework.routers import DefaultRouter

from .views import FreelanceClientViewSet, FreelancerViewSet

router = DefaultRouter()
router.register("freelancers", FreelancerViewSet, basename="freelancer")
router.register("freelance-clients", FreelanceClientViewSet, basename="freelance-client")

urlpatterns = router.urls
