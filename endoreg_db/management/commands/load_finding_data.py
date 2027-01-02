"""Compatibility entry point for the versioned lx-dtypes catalogue."""

from lx_dtypes.models.contracts.reference_catalog import ReferenceKind

from endoreg_db.management.reference_catalog_command import ReferenceCatalogCommand


class Command(ReferenceCatalogCommand):
    record_types = (
        ReferenceKind.FINDING_INTERVENTION_TYPE,
        ReferenceKind.FINDING_INTERVENTION,
        ReferenceKind.FINDING_TYPE,
        ReferenceKind.FINDING_CLASSIFICATION_CHOICE,
        ReferenceKind.FINDING_CLASSIFICATION_TYPE,
        ReferenceKind.FINDING_CLASSIFICATION,
        ReferenceKind.FINDING,
    )
