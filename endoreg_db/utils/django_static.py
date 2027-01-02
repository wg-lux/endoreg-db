"""Compatibility wrapper for Django's DEBUG-only static URL helper."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

try:
    from django.conf.urls.static import static as _django_static
except ImportError:
    from django.core.exceptions import ImproperlyConfigured
    from django.http import HttpResponse, StreamingHttpResponse
    from django.urls import URLPattern, re_path
    from django.views.static import serve

    def static(
        prefix: str,
        view: Callable[..., HttpResponse | StreamingHttpResponse] = serve,
        **kwargs: Any,
    ) -> list[URLPattern]:
        if not prefix:
            raise ImproperlyConfigured("Empty static prefix not permitted")

        if urlsplit(prefix).netloc:
            return []

        return [
            re_path(
                r"^{}(?P<path>.*)$".format(re.escape(prefix.lstrip("/"))),
                view,
                kwargs=kwargs,
            ),
        ]
else:
    static = _django_static
