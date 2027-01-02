"""Record the instances a model's querysets load during a test."""

from collections.abc import Callable, Collection, Generator
from contextlib import contextmanager
from typing import Any, TypeVar
from unittest.mock import patch

from django.db.models import Model

ModelT = TypeVar("ModelT", bound=Model)


@contextmanager
def record_model_loads(
    model: type[ModelT],
    on_load: Callable[[ModelT, Collection[str]], None] | None = None,
) -> Generator[list[ModelT]]:
    """Yield a list that collects every ``model`` instance built from a row.

    ``from_db`` is replaced by a real classmethod, not a mock: Django 6.1
    inspects the method before use and passes ``fetch_mode`` by keyword.
    """
    original = model.from_db
    loaded: list[ModelT] = []

    def from_db(
        _cls: type[ModelT],
        db: str | None,
        field_names: Collection[str],
        values: Collection[Any],
        **kwargs: Any,
    ) -> ModelT:
        instance = original(db, field_names, values, **kwargs)
        if on_load is not None:
            on_load(instance, field_names)
        loaded.append(instance)
        return instance

    with patch.object(model, "from_db", classmethod(from_db)):
        yield loaded
