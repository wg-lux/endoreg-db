from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from lx_dtypes.models.interface.KnowledgeBase import KnowledgeBase
from lx_dtypes.models.interface.KnowledgeBaseConfig import KnowledgeBaseConfig
from lx_dtypes.terminology.terminology_service import TerminologyService


def test_missing_schema_is_a_failure_without_import() -> None:
    with (
        patch.object(
            TerminologyService,
            "load",
            return_value=KnowledgeBase(
                config=KnowledgeBaseConfig(name="endoreg_reference", version="2.0.0")
            ),
        ),
        patch(
            "endoreg_db.management.commands.import_reference_catalog.catalog_snapshot"
        ),
        patch("endoreg_db.management.commands.import_reference_catalog.select_catalog"),
        patch(
            "endoreg_db.management.commands.import_reference_catalog.reuse_current_catalog",
            return_value=None,
        ),
        patch(
            "endoreg_db.management.commands.import_reference_catalog.plan_reference_catalog",
            side_effect=OperationalError("missing table"),
        ),
        patch(
            "endoreg_db.management.commands.import_reference_catalog.import_reference_catalog"
        ) as importer,
    ):
        with pytest.raises(CommandError, match="database migrations"):
            call_command(
                "import_reference_catalog",
                module="endoreg_reference",
                module_version="2.0.0",
                stdout=StringIO(),
            )
    importer.assert_not_called()
