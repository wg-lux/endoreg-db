from collections.abc import Callable
from typing import Protocol, cast

from django.http import HttpResponse
from django.urls import include, path
from rest_framework.routers import DefaultRouter
from rest_framework.viewsets import ViewSetMixin

from endoreg_db.views import (
    CenterViewSet,
    GenderViewSet,
    PatientViewSet,
)
from endoreg_db.views.case import CaseViewSet
from endoreg_db.views.examination_revision import ExaminationRevisionViewSet


class _ViewSetAsViewLike(Protocol):
    def as_view(self, actions: dict[str, str]) -> Callable[..., HttpResponse]: ...


router = DefaultRouter()
router.register(r"patients", PatientViewSet)
router.register(r"cases", CaseViewSet, basename="case")
router.register(
    r"examination-revisions",
    ExaminationRevisionViewSet,
    basename="examination-revision",
)
router.register(r"centers", CenterViewSet)
router.register(r"genders", GenderViewSet)

urlpatterns = [
    path("", include(router.urls)),
    path(
        "check_pe_exist/<int:pk>/",
        cast(_ViewSetAsViewLike, cast(ViewSetMixin, PatientViewSet)).as_view(
            {"get": "check_pe_exist"}
        ),
        name="check_pe_exist",
    ),
]
