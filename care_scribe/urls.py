from django.urls import path
from rest_framework.routers import SimpleRouter

from care_scribe.api.scribe import ScribeViewSet
from care_scribe.api.vaarta_return import VaartaReturnView

router = SimpleRouter()
router.register(
    r"encounters/(?P<encounter_external_id>[^/.]+)/scribe",
    ScribeViewSet,
    basename="care_scribe_scribe",
)

urlpatterns = [
    *router.urls,
    path(
        "scribe/return/",
        VaartaReturnView.as_view(),
        name="care_scribe_vaarta_return",
    ),
]
