import pytest
from pytest import MonkeyPatch

from endoreg_db.authz import policy
from endoreg_db.authz.policy import get_needed_role, satisfies


def test_case_routes_use_patient_roles() -> None:
    assert get_needed_role("case-list", "GET") == "patient:read"
    assert get_needed_role("case-detail", "PATCH") == "patient:write"
    assert get_needed_role("case-close", "POST") == "patient:write"
    assert get_needed_role("case-reopen", "POST") == "patient:write"
    assert get_needed_role("case-create-with-examination", "POST") == "patient:write"
    assert get_needed_role("case-attach-document", "POST") == "patient:write"


def test_route_role_precedence_uses_live_policy_and_normalized_request(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        policy.REQUIRED_ROLES, "case-detail", {"GET": "special", "POST": ""}
    )
    assert get_needed_role(" ns:case-detail ", " get ") == "special"
    assert get_needed_role("case-detail", "HEAD") == "patient:read"
    assert get_needed_role("case-detail", "OPTIONS") == "patient:read"
    assert get_needed_role("case-detail", "POST") == "patient:write"
    assert get_needed_role("case-detail", "unknown") == "patient:write"
    assert get_needed_role("unmapped", "GET") == "data:read"
    assert get_needed_role("unmapped", "unknown") == ""

    monkeypatch.setitem(policy.RESOURCE_ROLES["patient"], "read", "")
    assert get_needed_role("case-detail", "HEAD") == "data:read"


@pytest.mark.parametrize(
    ("roles", "needed", "allowed"),
    [
        ({"endoregdb_user"}, "", False),
        ({"endoregdb_user"}, "custom_role", True),
        ({"custom_role"}, "custom_role", True),
        ({"data:read"}, "patient:read", True),
        ({"data:read"}, "patient:write", False),
        ({"data:write"}, "patient:read", True),
        ({"data:write"}, "patient:write", True),
        ({"data:write"}, "custom_role", False),
        ({"nested:name:write"}, "nested:name:read", True),
        ({"nested:name:read"}, "nested:name:write", False),
        ({"opaque\ud800:write"}, "opaque\ud800:read", True),
    ],
)
def test_role_entitlement_rules(roles: set[str], needed: str, allowed: bool) -> None:
    assert satisfies(roles, needed) is allowed
