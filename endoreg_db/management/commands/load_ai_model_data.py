"""Compatibility entry point for the versioned lx-dtypes catalogue."""

from lx_dtypes.models.contracts.reference_catalog import ReferenceKind

from endoreg_db.management.reference_catalog_command import ReferenceCatalogCommand


class Command(ReferenceCatalogCommand):
    record_types = (
        ReferenceKind.MODEL_TYPE,
        ReferenceKind.VIDEO_SEGMENTATION_LABEL,
        ReferenceKind.VIDEO_SEGMENTATION_LABEL_SET,
        ReferenceKind.AI_MODEL,
    )
