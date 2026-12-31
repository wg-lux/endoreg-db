"""Compatibility entry point for an optional versioned reference catalogue."""

from lx_dtypes.models.contracts.reference_catalog import ReferenceKind

from endoreg_db.management.reference_catalog_command import ReferenceCatalogCommand


class Command(ReferenceCatalogCommand):
    default_version = "1.0.0"
    default_module = "endoreg_workforce"
    record_types = (
        ReferenceKind.QUALIFICATION_TYPE,
        ReferenceKind.QUALIFICATION,
    )
