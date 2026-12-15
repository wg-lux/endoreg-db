"""Test settings that generate the DRF OpenAPI schema the way lx-annotate does.

lx-annotate selects a drf-spectacular schema class before endoreg_db views are
imported; ``extend_schema`` binds to that class at import time, so schema
generation must run in a process that starts with these settings.
"""

from endoreg_db.config.settings.test import *  # noqa: F401,F403
from endoreg_db.config.settings.test import INSTALLED_APPS as TEST_INSTALLED_APPS
from endoreg_db.config.settings.test import REST_FRAMEWORK as TEST_REST_FRAMEWORK

globals()["INSTALLED_APPS"] = [*TEST_INSTALLED_APPS, "drf_spectacular"]
globals()["REST_FRAMEWORK"] = {
    **TEST_REST_FRAMEWORK,
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}
