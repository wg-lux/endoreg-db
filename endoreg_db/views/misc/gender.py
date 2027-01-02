from django.db.models import Case, QuerySet, Value, When
from rest_framework.permissions import IsAuthenticatedOrReadOnly
from rest_framework.viewsets import ReadOnlyModelViewSet

from endoreg_db.models.other.gender import Gender
from endoreg_db.services.studies.vocabulary import (
    request_study_vocabulary,
    selectable_genders,
)

from ...serializers.administration import GenderSerializer


class GenderViewSet(ReadOnlyModelViewSet[Gender]):
    """
    API endpoint for Gender options.
    Provides read-only access to gender choices for patient forms.
    """

    queryset = Gender.objects.all()
    serializer_class = GenderSerializer
    permission_classes = [IsAuthenticatedOrReadOnly]

    def get_queryset(self) -> QuerySet[Gender]:
        vocabulary = request_study_vocabulary(self.request)
        options = vocabulary.groups["gender"]
        return (
            selectable_genders(vocabulary)
            .annotate(
                localized_name=Case(
                    *(When(name=entry.value, then=Value(entry.de)) for entry in options)
                )
            )
            .order_by(
                Case(
                    *(
                        When(name=entry.value, then=Value(index))
                        for index, entry in enumerate(options)
                    )
                )
            )
        )
