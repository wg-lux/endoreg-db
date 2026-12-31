from __future__ import annotations

from abc import abstractmethod
from typing import Any

from django.db import models


class BaseValueDistribution(models.Model):
    """
    Abstract base class for value distributions.
    """

    name: models.CharField[Any, Any] = models.CharField(max_length=100)
    # German display name; NULL when the catalogue carries none.
    name_de: models.CharField[Any, Any] = models.CharField(
        max_length=255, blank=True, null=True
    )

    class Meta:
        abstract = True

    @abstractmethod
    def generate_value(self, *args: object, **kwargs: object) -> object:
        """
        Generate a value based on the distribution rules.
        Must be implemented by subclasses.
        """
        raise NotImplementedError("Subclasses must implement this method")

    def natural_key(self) -> tuple[str]:
        return (str(self.name),)
