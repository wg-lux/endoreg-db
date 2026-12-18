import math
from enum import StrEnum

import pytest

from endoreg_db.config.env import (
    EnvironmentValueError,
    celery_broker_transport_error,
    celery_broker_url_uses_secure_transport,
    celery_runtime_config_strict,
    env_bool,
    env_choice,
    env_float,
    env_int,
    env_list,
    get_endoreg_deployment_role,
    get_secure_proxy_ssl_header,
    is_production_runtime,
)

pytestmark = pytest.mark.no_db


@pytest.mark.parametrize(
    ("settings_module", "environment", "expected"),
    [
        ("app.settings.test", " ProDuction ", True),
        ("\u2003app.settings.prod\u2003", "", True),
        ("app.settings_prod", "dev", True),
        ("app.settings.PROD", "dev", False),
        ("app.settings.test", "production\udc80", False),
    ],
)
def test_production_runtime_profile(
    monkeypatch: pytest.MonkeyPatch,
    settings_module: str,
    environment: str,
    expected: bool,
) -> None:
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", settings_module)
    monkeypatch.setenv("DJANGO_ENV", environment)
    assert is_production_runtime() is expected


def test_environment_list_preserves_order_and_python_separator_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = "DJANGO_CORS_ALLOWED_ORIGINS"
    monkeypatch.setenv(key, "\u2003first<> <>second\udc80<>first\u001f")
    assert env_list(key, separator="<>") == ["first", "second\udc80", "first"]
    with pytest.raises(ValueError, match="empty separator"):
        env_list(key, separator="")


@pytest.mark.parametrize(
    ("name", "value", "error"),
    [
        ("\u2003x-forwarded-proto\u2003", "HtTpS", None),
        ("x-forwarded-proto", " ", "must be set together"),
        ("untrusted-header", "https", "must be HTTP_X_FORWARDED_PROTO"),
        ("HTTP_X_FORWARDED_PROTO", "http", "must be https"),
    ],
)
def test_proxy_https_header_contract(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str, error: str | None
) -> None:
    monkeypatch.setenv("DJANGO_SECURE_PROXY_SSL_HEADER_NAME", name)
    monkeypatch.setenv("DJANGO_SECURE_PROXY_SSL_HEADER_VALUE", value)
    if error is None:
        assert get_secure_proxy_ssl_header() == ("HTTP_X_FORWARDED_PROTO", "https")
    else:
        with pytest.raises(ValueError, match=error):
            get_secure_proxy_ssl_header()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1", True),
        ("TRUE", True),
        ("yes", True),
        ("On", True),
        ("0", False),
        ("\u001cFaLsE\u001d", False),
        ("no", False),
        ("OFF", False),
    ],
)
def test_environment_boolean_tokens(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: bool
) -> None:
    monkeypatch.setenv("DJANGO_DEBUG", value)
    assert env_bool("DJANGO_DEBUG") is expected


@pytest.mark.parametrize("value", ["", "2", "FALSÉ", "\udc80"])
def test_invalid_environment_boolean_has_safe_operator_error(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("DJANGO_DEBUG", value)
    with pytest.raises(EnvironmentValueError) as error:
        env_bool("DJANGO_DEBUG", True)
    assert str(error.value) == "DJANGO_DEBUG must be a boolean"


class ConfigMode(StrEnum):
    FIRST = "Straße"
    SECOND = "STRAßE"


def test_environment_choice_preserves_first_configured_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = "MODEL_TRAINING_JOB_MODE"
    choices = tuple(ConfigMode)
    monkeypatch.delenv(key, raising=False)
    assert env_choice(key, choices, ConfigMode.SECOND) is ConfigMode.SECOND
    assert env_bool(key, True) is True

    monkeypatch.setenv(key, "\u2003STRaßE\u2003")
    assert env_choice(key, choices, ConfigMode.SECOND) is ConfigMode.FIRST

    monkeypatch.setenv(key, "STRASSE")
    with pytest.raises(EnvironmentValueError) as error:
        env_choice(key, choices, ConfigMode.SECOND)
    assert str(error.value) == "MODEL_TRAINING_JOB_MODE must be one of: Straße, STRAßE"


@pytest.mark.parametrize(
    ("choices", "message"),
    [
        ((), "environment choices must not be empty"),
        (("celery",), "environment default must be one of the configured choices"),
    ],
)
def test_environment_choice_rejects_invalid_configured_defaults(
    choices: tuple[str, ...], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        env_choice("MODEL_TRAINING_JOB_MODE", choices, "inline")


def test_environment_integer_preserves_python_grammar_and_precision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = "ENDOREG_HUB_TRANSFER_MAX_UPLOAD_BYTES"
    monkeypatch.setenv(key, "\u2003+١_٢\u2003")
    assert env_int(key, minimum=12) == 12

    large = 10**100
    monkeypatch.setenv(key, str(large))
    assert env_int(key, minimum=large) == large

    monkeypatch.setenv(key, "12.5")
    with pytest.raises(EnvironmentValueError) as malformed:
        env_int(key, minimum=12)
    assert malformed.value.expected == "an integer"
    assert type(malformed.value.__cause__) is ValueError

    monkeypatch.delenv(key)
    with pytest.raises(EnvironmentValueError) as bounded:
        env_int(key, 11, minimum=12)
    assert bounded.value.expected == "an integer greater than or equal to 12"
    assert bounded.value.__cause__ is None


def test_environment_float_preserves_python_grammar_and_signed_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = "WATCHER_POLL_INTERVAL_SECONDS"
    monkeypatch.delenv(key, raising=False)
    assert env_float(key, 3.0) == 3.0

    monkeypatch.setenv(key, "\u2003١_٢.٥e-١\u2003")
    assert env_float(key) == 1.25

    monkeypatch.setenv(key, "-0")
    assert math.copysign(1, env_float(key)) == -1


@pytest.mark.parametrize(
    ("value", "has_cause"),
    [("nan", False), ("-inf", False), ("1e999", False), ("", True)],
)
def test_invalid_environment_float_preserves_cause_and_operator_error(
    monkeypatch: pytest.MonkeyPatch, value: str, has_cause: bool
) -> None:
    key = "WATCHER_POLL_INTERVAL_SECONDS"
    monkeypatch.setenv(key, value)
    with pytest.raises(EnvironmentValueError) as error:
        env_float(key, 3.0)
    assert str(error.value) == "WATCHER_POLL_INTERVAL_SECONDS must be a finite number"
    assert isinstance(error.value.__cause__, ValueError) is has_cause


def test_deployment_role_preserves_default_normalization_and_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = "ENDOREG_DEPLOYMENT_ROLE"
    monkeypatch.delenv(key, raising=False)
    assert get_endoreg_deployment_role() == "standalone"

    monkeypatch.setenv(key, "\u001c CENTRAL_HUB\u001d")
    assert get_endoreg_deployment_role() == "central_hub"

    monkeypatch.setenv(key, "\udc80")
    with pytest.raises(ValueError) as error:
        get_endoreg_deployment_role()
    assert str(error.value) == (
        "ENDOREG_DEPLOYMENT_ROLE must be one of: "
        "standalone, site_node, local_study_server, central_hub"
    )


@pytest.mark.parametrize(
    ("settings_module", "deployment_role", "expected"),
    [
        ("endoreg_db.config.settings.prod", "site_node", True),
        ("endoreg_db.config.settings.settings_prod", "site_node", False),
        ("endoreg_db.config.settings.dev", "\u2003LOCAL_STUDY_SERVER\u2003", True),
        ("endoreg_db.config.settings.dev", " \t ", False),
        ("endoreg_db.config.settings.dev", "", True),
        ("endoreg_db.config.settings.dev", None, True),
    ],
)
def test_celery_runtime_strict_default_preserves_profile_rules(
    monkeypatch: pytest.MonkeyPatch,
    settings_module: str,
    deployment_role: str | None,
    expected: bool,
) -> None:
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", settings_module)
    monkeypatch.setenv("ENDOREG_DEPLOYMENT_ROLE", "central_hub")
    monkeypatch.delenv("CELERY_RUNTIME_CONFIG_STRICT", raising=False)
    assert celery_runtime_config_strict(deployment_role=deployment_role) is expected


@pytest.mark.parametrize(
    ("broker_url", "is_secure"),
    [("\u001cReDiSS:\udc80", True), ("AMQPS", True), ("redis://broker", False)],
)
def test_celery_broker_scheme_uses_python_whitespace_and_ignores_authority(
    broker_url: str, is_secure: bool
) -> None:
    assert celery_broker_url_uses_secure_transport(broker_url) is is_secure


@pytest.mark.parametrize(
    ("broker_url", "required", "secure", "confirmation", "expected"),
    [
        (" ", True, True, "invalid", "missing"),
        (" ", False, True, "invalid", None),
        ("redis://broker", True, False, "invalid", None),
        ("redis://broker", True, True, None, "insecure"),
        ("redis://broker", True, True, "1", None),
        ("rediss://broker", True, True, "0", None),
        ("rediss://broker", True, True, "invalid", "invalid"),
    ],
)
def test_celery_broker_admission_preserves_failure_precedence(
    monkeypatch: pytest.MonkeyPatch,
    broker_url: str,
    required: bool,
    secure: bool,
    confirmation: str | None,
    expected: str | None,
) -> None:
    key = "CELERY_BROKER_SECURE_TRANSPORT_CONFIRMED"
    if confirmation is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, confirmation)

    def transport_error() -> str | None:
        return celery_broker_transport_error(
            broker_url=broker_url,
            require_broker=required,
            require_secure_transport=secure,
            workload="Batch",
        )

    if expected == "invalid":
        with pytest.raises(EnvironmentValueError) as error:
            transport_error()
        assert str(error.value) == f"{key} must be a boolean"
    else:
        expected_message = {
            None: None,
            "missing": "Batch dispatch requires CELERY_BROKER_URL.",
            "insecure": (
                "Batch dispatch requires secure broker transport "
                "or CELERY_BROKER_SECURE_TRANSPORT_CONFIRMED=1."
            ),
        }
        assert transport_error() == expected_message[expected]


@pytest.mark.parametrize("port", [None, "1", "65535"])
def test_development_database(
    monkeypatch: pytest.MonkeyPatch, port: str | None
) -> None:
    from django.conf import settings

    original = settings.DATABASES["default"].copy()
    defaults = {"NAME": "endoreg_dev", "USER": "", "PASSWORD": "", "HOST": "127.0.0.1"}
    configured: dict[str, str] = (
        {}
        if port is None
        else {
            "NAME": "local",
            "USER": "developer",
            "PASSWORD": " a b ",
            "HOST": "/tmp",
            "PORT": port,
        }
    )
    monkeypatch.setenv("DB_NAME", "production")
    monkeypatch.setenv("TEST_DB_NAME", "test")
    database = _development_database(monkeypatch, configured)
    assert database == {
        **defaults,
        "PORT": "5432",
        **configured,
        "ENGINE": "django.db.backends.postgresql",
        "CONN_MAX_AGE": 0,
        "OPTIONS": {"connect_timeout": 5},
    }
    assert settings.DATABASES["default"] == original


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("PORT", "0"),
        ("PORT", "65536"),
        ("PORT", "bad-port"),
        ("NAME", " "),
        ("ENGINE", "sqlite"),
    ],
)
def test_invalid_development_database(
    monkeypatch: pytest.MonkeyPatch, key: str, value: str
) -> None:
    with pytest.raises(EnvironmentValueError, match=f"DEV_DB_{key}"):
        _development_database(monkeypatch, {key: value})


def _development_database(
    monkeypatch: pytest.MonkeyPatch, configured: dict[str, str]
) -> object:
    from runpy import run_module

    from endoreg_db.config.settings import base

    for key in ("NAME", "USER", "PASSWORD", "HOST", "PORT", "ENGINE"):
        monkeypatch.delenv(f"DEV_DB_{key}", raising=False)
    for key, value in configured.items():
        monkeypatch.setenv(f"DEV_DB_{key}", value)
    monkeypatch.setattr(base, "REST_FRAMEWORK", base.REST_FRAMEWORK.copy())
    return run_module("endoreg_db.config.settings.dev")["DATABASES"]["default"]


def test_base_settings_use_typed_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from runpy import run_path

    from endoreg_db.config.settings import base

    overrides = {
        "TIME_ZONE": "UTC",
        "STATIC_URL": "/assets/",
        "CACHE_TIMEOUT": "123",
        "DRF_THROTTLE_USER": "10/minute",
        "MODEL_TRAINING_JOB_MODE": "inline",
        "ENDOREG_HUB_TRANSFER_MAX_UPLOAD_BYTES": "4096",
        "CELERY_BEAT_AUDIT_LEDGER_INTEGRITY_ENABLED": "false",
    }
    for key, value in overrides.items():
        monkeypatch.setenv(key, value)
    settings = run_path(base.__file__)
    assert settings["TIME_ZONE"] == settings["CELERY_TIMEZONE"] == "UTC"
    assert settings["STATIC_URL"] == "/assets/"
    assert settings["CACHES"]["default"]["TIMEOUT"] == 123
    assert settings["REST_FRAMEWORK"]["DEFAULT_THROTTLE_RATES"]["user"] == "10/minute"
    assert settings["MODEL_TRAINING_JOB_MODE"] == "inline"
    assert settings["ENDOREG_HUB_TRANSFER_MAX_UPLOAD_BYTES"] == 4096
    assert "audit-ledger-integrity-refresh" not in settings["CELERY_BEAT_SCHEDULE"]
    monkeypatch.setenv("ENDOREG_HUB_TRANSFER_MAX_UPLOAD_BYTES", "0")
    with pytest.raises(
        EnvironmentValueError, match="ENDOREG_HUB_TRANSFER_MAX_UPLOAD_BYTES"
    ):
        run_path(base.__file__)
