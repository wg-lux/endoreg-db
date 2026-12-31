# endoreg_db/authz/backends.py
#
# Purpose:
#   Authenticate browser users via OIDC (Keycloak), create/update a Django User on first login,
#   and sync Keycloak *realm roles* into Django Groups so DRF permissions can check them.
#
# Flow:
#   /oidc/authenticate/ → Keycloak login → /oidc/callback/ → this backend verifies ID token
#   and returns a Django User instance. We then:
#     - create the user on first login (create_user)
#     - update profile fields on later logins (update_user)
#     - sync roles → Django groups (so request.user.groups contains "data:read", etc.)
#
# Notes:
#   - We assume you added a Keycloak mapper so roles appear either as a flat "roles" claim,
#     or the standard "realm_access": {"roles": [...]}.
#   - We *replace* the user's groups each login to match Keycloak (source of truth).
#   - Client roles are not authorization inputs unless a caller explicitly selects one
#     trusted resource through the LXDM contract.
#
# Settings that enable this backend (in config/settings/dev.py):
#   AUTHENTICATION_BACKENDS = (
#       "endoreg_db.authz.backends.KeycloakOIDCBackend",
#       "django.contrib.auth.backends.ModelBackend",
#   )

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Protocol, cast, overload

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AbstractUser, Group
from django.db import transaction
from django.db.models.query import QuerySet
from lx_dtypes.models.contracts import KeycloakClaimsPayload, validate_keycloak_claims
from lx_dtypes.models.contracts.json_types import JsonValue
from mozilla_django_oidc.auth import OIDCAuthenticationBackend  # pyright: ignore[reportMissingTypeStubs]

from endoreg_db.services.centers.access import (
    CenterAccessConfigurationError,
    synchronize_user_center_groups,
    validated_center_group_paths,
)

User = get_user_model()


class _OIDCUserInfoSource(Protocol):
    def get_userinfo(
        self, access_token: str, id_token: str, payload: Mapping[str, JsonValue]
    ) -> object: ...


class _UserGroups(Protocol):
    def set(self, groups: Iterable[Group]) -> None: ...


class _AuthenticatedUser(Protocol):
    username: str
    email: str
    first_name: str
    last_name: str
    groups: _UserGroups

    @overload
    def save(self) -> None: ...

    @overload
    def save(self, *, update_fields: list[str]) -> None: ...


class _UserManager(Protocol):
    def create_user(
        self,
        *,
        username: str,
        email: str,
        first_name: str,
        last_name: str,
    ) -> _AuthenticatedUser: ...

    def none(self) -> QuerySet[AbstractUser]: ...

    def filter(self, *, username__iexact: str) -> QuerySet[AbstractUser]: ...


class _UserModel(Protocol):
    objects: _UserManager


def _claims_payload(claims: Mapping[str, JsonValue]) -> KeycloakClaimsPayload:
    return validate_keycloak_claims(claims)


class KeycloakOIDCBackend(OIDCAuthenticationBackend):
    """
    OIDC backend used by mozilla-django-oidc during login.

    Responsibilities:
      - Parse OIDC claims from Keycloak
      - Create a new Django user on first login (create_user)
      - Update the user on subsequent logins (update_user)
      - Sync Keycloak roles → Django Groups so your PolicyPermission can check them
    """

    def get_userinfo(
        self, access_token: str, id_token: str, payload: Mapping[str, JsonValue]
    ) -> dict[str, JsonValue]:
        """Keep center claims from the ID token already verified by OIDC.

        UserInfo is authoritative when it explicitly supplies groups, including
        an empty list. Never decode an unverified token or combine identities.
        """
        userinfo = cast(_OIDCUserInfoSource, super()).get_userinfo(
            access_token, id_token, payload
        )
        if not isinstance(userinfo, dict):
            raise CenterAccessConfigurationError("Keycloak UserInfo must be an object")
        claims = dict(cast(Mapping[str, JsonValue], userinfo))
        subject = payload.get("sub")
        if not isinstance(subject, str) or not subject or claims.get("sub") != subject:
            raise CenterAccessConfigurationError(
                "Keycloak UserInfo subject does not match the verified ID token"
            )
        if "groups" not in claims and "groups" in payload:
            claims["groups"] = payload["groups"]
        validated_center_group_paths(claims)
        return claims

    # Called by the base class when no existing user matches the claims.
    @transaction.atomic
    def create_user(self, claims: Mapping[str, JsonValue]) -> AbstractUser:
        """
        Create a new Django user on first OIDC login.

        Args:
            claims (dict): verified ID token claims (e.g., sub, email, names, roles...)

        Returns:
            User: the newly created Django user
        """
        # Preferred username is the most human-friendly identifier in Keycloak.
        # Fallback to 'sub' (the stable subject identifier) if needed.
        claims_payload = _claims_payload(claims)
        center_group_paths = validated_center_group_paths(claims)
        username = claims_payload.username

        # Create a minimal user; no password is set (OIDC will handle auth).
        user_model = cast(_UserModel, User)
        user = cast(
            AbstractUser,
            user_model.objects.create_user(
                username=username,
                email=claims_payload.email,
                first_name=claims_payload.given_name[:150],
                last_name=claims_payload.family_name[:150],
            ),
        )

        # Ensure Django groups mirror Keycloak roles immediately.
        self._sync_groups(
            cast(_AuthenticatedUser, user),
            claims_payload,
            center_group_paths=center_group_paths,
        )
        return user

    # Called by the base class when a matching user already exists.
    @transaction.atomic
    def update_user(
        self, user: _AuthenticatedUser, claims: Mapping[str, JsonValue]
    ) -> _AuthenticatedUser:
        """
        Update existing Django user profile fields and resync groups.

        Args:
            user (User): existing Django user matched from claims
            claims (dict): verified ID token claims

        Returns:
            User: the updated user
        """
        # Keep user profile in sync with IdP data (safe truncation to field max length)
        claims_payload = _claims_payload(claims)
        center_group_paths = validated_center_group_paths(claims)
        user.email = claims_payload.email or user.email
        user.first_name = (claims_payload.given_name or user.first_name)[:150]
        user.last_name = (claims_payload.family_name or user.last_name)[:150]
        user.save(update_fields=["email", "first_name", "last_name"])

        # Keep roles (groups) in sync on every login
        self._sync_groups(
            user,
            claims_payload,
            center_group_paths=center_group_paths,
        )
        return user

    def _sync_groups(
        self,
        user: _AuthenticatedUser,
        claims: KeycloakClaimsPayload,
        *,
        center_group_paths: tuple[str, ...],
    ) -> None:
        """
        Make Django Groups *exactly* match the roles coming from Keycloak.

        Behavior:
          - For each incoming role, ensure a Django Group exists (get_or_create).
          - Replace the user's groups with that exact set (source-of-truth = Keycloak).
          - This means if a role is removed in Keycloak, it disappears in Django at next login.

        If you prefer "additive only" behavior (never remove), change user.groups.set(...)
        to a union/update pattern instead.
        """
        kc_roles = claims.role_names

        groups: list[Group] = []
        for r in kc_roles:
            grp, _ = Group.objects.get_or_create(name=r)
            groups.append(grp)

        # Replace membership to exactly match Keycloak roles
        user.groups.set(groups)
        user.save()
        synchronize_user_center_groups(user=user, group_paths=center_group_paths)

        # OPTIONAL — map specific roles to Django staff/superuser:
        # if "admin" in kc_roles or "realm-admin" in kc_roles:
        #     user.is_staff = True
        #     # user.is_superuser = True  # if you truly want full Django superuser
        # else:
        #     user.is_staff = False
        # user.save(update_fields=["is_staff", "is_superuser"])

    def filter_users_by_claims(self, claims: Mapping[str, JsonValue]) -> Any:
        """
        Return the queryset of users matching the incoming claims.

        The base class will use this to decide if create_user or update_user should run.

        We match on preferred_username (case-insensitive). If not present, fall back to 'sub'.
        """
        username = _claims_payload(claims).username
        if not username:
            # No usable identifier → no match
            return cast(_UserModel, self.UserModel).objects.none()
        return cast(_UserModel, self.UserModel).objects.filter(
            username__iexact=username
        )
