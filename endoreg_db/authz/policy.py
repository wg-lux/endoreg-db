"""
Authorization policy for DRF routes, backed by Keycloak realm roles.

Concepts
========

- Keycloak holds *roles* (realm roles) like "patient:read", "patient:write",
  "video:read", "video:write", "admin", etc.
- At login, those roles are synced to Django Groups with the *same* names.
- This file defines how DRF *routes* map to those roles.

Goals
=====

1) Be DYNAMIC:
   - By default, we assume:
       GET/HEAD/OPTIONS → "<resource>:read"
       POST/PUT/PATCH/DELETE → "<resource>:write"
   - You only override special cases.

2) Be EXPLICIT where needed:
   - Some routes may require a specific role (e.g. "admin").

3) Keep the “write ⇒ read” convention:
   - If a user has "patient:write", they automatically satisfy "patient:read".
"""

# ------------------------------------------------------------
# Types
# ------------------------------------------------------------

type ResourceRoles = dict[str, dict[str, str]]
type RouteResourceMap = dict[str, str]
type RouteRoles = dict[str, dict[str, str]]
from lx_dtypes.models.contracts.authz import validate_authz_route_lookup

from endoreg_db import endoreg_rust_backend as native

type MethodRoles = dict[str, str]

# ------------------------------------------------------------
# Resource → roles (technical roles in Keycloak)
# ------------------------------------------------------------
# These are the "technical" roles you create in Keycloak
# and assign to users/groups (directly or via composite roles).
#
# For each resource, define which role is used for read & write.
RESOURCE_ROLES: ResourceRoles = {
    "patient": {
        "read": "patient:read",
        "write": "patient:write",
    },
    "video": {
        "read": "video:read",
        "write": "video:write",
    },
    # anonymization resource
    "anonymization": {
        "read": "anonymization:read",
        "write": "anonymization:write",
    },
    "maintenance": {
        "read": "maintenance:read",
        "write": "maintenance:write",
    },
    # Add more resources as needed:
    # "report": {"read": "report:read", "write": "report:write"},
}

# ------------------------------------------------------------
# Route → resource mapping
# ------------------------------------------------------------
# Map DRF route names to a resource key above.
#
# Route names:
#   - ViewSet via DefaultRouter:
#       basename="patient"  → "patient-list", "patient-detail"
#   - @action on a ViewSet:
#       "<basename>-<action_name>"
#   - path(..., name="..."):
#       exactly that "name"
ROUTE_RESOURCE: RouteResourceMap = {
    # Patients
    "patient-list": "patient",  # /api/patients/
    "patient-detail": "patient",  # /api/patients/{id}/
    "patient_examination_detail": "patient",
    "patient_examination_list": "patient",
    "patientexamination-list": "patient",
    "patientexamination-detail": "patient",
    "patientexamination-recent": "patient",
    "patientexamination-finding-recommendations": "patient",
    "patientexamination-details": "patient",
    "patientexamination-patients-dropdown": "patient",
    "patient-medical-ledger": "patient",
    "patient-medical-terminology": "patient",
    "patient-create-medication": "patient",
    "patient-update-medication": "patient",
    "patient-create-medication-schedule": "patient",
    "patient-update-medication-schedule": "patient",
    # Read-only FHIR R4 API: pseudonymized patient-level clinical resources.
    "fhir-r4-metadata": "patient",
    "fhir-r4-search": "patient",
    "fhir-r4-read": "patient",
    "fhir-r4-patient-everything": "patient",
    # Clinical cases are patient-owned resources.
    "case-list": "patient",
    "case-detail": "patient",
    "case-close": "patient",
    "case-reopen": "patient",
    "case-select-examination": "patient",
    "case-research-export": "patient",
    "case-research-study-export": "patient",
    "examination-revision-list": "patient",
    "examination-revision-detail": "patient",
    "examination-revision-finalize": "patient",
    "case-create-with-examination": "patient",
    "case-attach-document": "patient",
    # Custom patient helper
    "check_pe_exist": "patient",
    # Example for videos (if you have these ViewSets registered)
    "videos-list": "video",
    "videos-detail": "video",
    # Media video endpoints
    "video-list": "video",
    "video-detail": "video",
    "video-detail-stream": "video",
    "video-stream": "video",
    "video-hls-playlist-m3u8": "video",
    "video-hls-playlist": "video",
    "video-hls-key": "video",
    "video-hls-segment": "video",
    "video-frame-stream": "video",
    "video-frame-decoded-stream": "video",
    "video-reimport": "video",
    "video-correction": "video",
    "video-anonymization-correction": "video",
    "video-processing-history": "video",
    "video-metadata": "video",
    "video-apply-mask": "video",
    "video-remove-frames": "video",
    "video-segments-blacken-outside": "video",
    "video-segments-rerun-predictions": "video",
    "video-segments-normalize-fps": "video",
    "video-segments-import-predictions": "video",
    "video-segment-ensure-annotations": "video",
    "video-segments-ensure-annotations": "video",
    "video-segment-ensure-prediction-annotations": "video",
    "video-segments-ensure-prediction-annotations": "video",
    "video-segments-stats": "video",
    "video-annotated-export-job-list": "video",
    "video-annotated-export-job-start": "video",
    "video-annotated-export-job-validate": "video",
    "video-annotated-export-job-detail": "video",
    "video-segments-by-video": "video",
    "video-segments-bulk-mutation": "video",
    "video-segment-detail": "video",
    "video-segment-validate": "video",
    "video-segments-validate-bulk": "video",
    "video-segments-validation-status": "video",
    "video-annotated-export": "video",
    "video-download": "video",
    "video-download-name": "video",
    "video-annotations-download": "video",
    "video-timestamps-download": "video",
    "video-mark-ready-for-export": "video",
    "video-clinical-workflow": "video",
    "video-identity-revalidation": "anonymization",
    "media-recovery-run-list": "maintenance",
    "media_management_status": "maintenance",
    "media_management_cleanup": "maintenance",
    "force_remove_typed_media": "maintenance",
    "force_remove_media": "maintenance",
    "reset_processing_status": "maintenance",
    "media-recovery-run-detail": "maintenance",
    "media-recovery-run-decisions": "maintenance",
    "media-recovery-run-apply": "maintenance",
    "media-recovery-run-cancel": "maintenance",
    "media-recovery-quarantine-list": "maintenance",
    "media-recovery-quarantine-purge": "maintenance",
    "media-recovery-dismiss-notice": "maintenance",
    "media-recovery-display-label": "maintenance",
    # Aggregate counts over videos and reports, like the anonymization overview.
    "media-workflow-stages": "video",
    "video_upload": "patient",
    "get_lvs_list": "video",
    # report + sensitive metadata endpoints expose patient-linked data.
    "pdf-list": "patient",
    "pdf-detail": "patient",
    "pdf-clinical-workflow": "patient",
    "pdf-stream": "patient",
    "report-reimport": "patient",
    "report-llm-job-status": "patient",
    "patient-media-timeline": "patient",
    "study-cohort-preview": "patient",
    "sm-pk": "patient",
    "video-sensitive-metadata": "patient",
    "video-sensitive-metadata-verify": "patient",
    "pdf-sensitive-metadata": "patient",
    "pdf-sensitive-metadata-verify": "patient",
    "set_current_for_validation": "patient",
    "get_anonymization_status": "anonymization",
    "polling_coordinator_info": "anonymization",
    "start_anonymization": "anonymization",
    "has_raw_video_file": "video",
    "clear_processing_locks": "maintenance",
    "sensitive-metadata-list": "patient",
    "pdf-sensitive-metadata-list": "patient",
    "media-anonymization-metrics": "anonymization",
    "quarantine-item-list": "anonymization",
    "quarantine-sync": "anonymization",
    "quarantine-reap-approved": "anonymization",
    "quarantine-approve-deletion": "anonymization",
    "quarantine-retain": "anonymization",
    "anonymization_items_overview": "anonymization",
    "upload_status": "patient",
    # Add more mappings as your API grows
}

# ------------------------------------------------------------
# Explicit overrides by route
# ------------------------------------------------------------
# ONLY put something here if it deviates from the normal pattern.
#
# Example use cases:
#   - admin-only DELETE
#   - public GET that doesn't require login
#
# If a route is NOT in REQUIRED_ROLES, the policy falls back to:
#   1) ROUTE_RESOURCE + RESOURCE_ROLES
#   2) DEFAULT_ROLE_BY_METHOD
REQUIRED_ROLES: RouteRoles = {
    "media-recovery-display-label": {
        "GET": "maintenance:write",
        "HEAD": "maintenance:write",
    },
    "anonymization_items_overview": {
        "GET": "video:read",
    },
    # Example: make patient DELETE admin-only (optional)
    # "patient-detail": {
    #     "DELETE": "admin",  # admin role in Keycloak
    # },
    # Example: special helper route that should always require read:
    # "check_pe_exist": {
    #     "GET": "patient:read",
    # },
}

# ------------------------------------------------------------
# Fallback by HTTP method (used when no per-route override)
# ------------------------------------------------------------
# This is the last fallback if a route is not in REQUIRED_ROLES
# *and* not in ROUTE_RESOURCE.
#
# If you want global "data:read"/"data:write" roles to stay valid,
# you can leave this as "data:read"/"data:write".
#
# If you move fully to resource-based roles, you can leave this as None
# or a generic "data:read"/"data:write" depending on your preference.
DEFAULT_ROLE_BY_METHOD: MethodRoles = {
    "GET": "data:read",
    "HEAD": "data:read",
    "OPTIONS": "data:read",
    "POST": "data:write",
    "PUT": "data:write",
    "PATCH": "data:write",
    "DELETE": "data:write",
}


# ------------------------------------------------------------
# Role satisfaction rule
# ------------------------------------------------------------


def requires_explicit_role(route_name: str) -> bool:
    return (
        ROUTE_RESOURCE.get(route_name) == "maintenance"
        or route_name == "video-identity-revalidation"
    )


def satisfies(user_roles: set[str], needed: str, *, allow_generic: bool = True) -> bool:
    """
    Return True if user_roles satisfy the needed role.

    Rules:
      - Exact match → allow
      - "write ⇒ read":
          If needed ends with ':read', having '<base>:write' also counts.

    Examples:
      user_roles = {"patient:read"}:
        satisfies(..., "patient:read")  → True
        satisfies(..., "patient:write") → False

      user_roles = {"patient:write"}:
        satisfies(..., "patient:write") → True
        satisfies(..., "patient:read")  → True (write ⇒ read)
    """
    if allow_generic:
        return native.authz_role_satisfies(user_roles, needed)
    return native.authz_role_satisfies(user_roles, needed, allow_generic=False)


# ------------------------------------------------------------
# Helper: compute which role is needed for a given route + method
# ------------------------------------------------------------


def get_needed_role(route_name: str, method: str) -> str:
    """
    Compute the required role for a given route + HTTP method.

    Priority:
      1) REQUIRED_ROLES[route_name] if present
         - use per-method role if defined
      2) ROUTE_RESOURCE + RESOURCE_ROLES (resource-based policy)
         - e.g. route "patient-list" with GET → "patient:read"
      3) DEFAULT_ROLE_BY_METHOD[method] as final fallback
         - e.g. "data:read"/"data:write" if you keep those as global roles.
    """
    lookup = validate_authz_route_lookup(
        {
            "route_name": route_name,
            "method": method,
        }
    )
    return native.authz_select_needed_role(
        lookup.route_name,
        lookup.method,
        REQUIRED_ROLES,
        ROUTE_RESOURCE,
        RESOURCE_ROLES,
        DEFAULT_ROLE_BY_METHOD,
    )
