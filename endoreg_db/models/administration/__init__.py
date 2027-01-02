from __future__ import annotations

from ..hub import NetworkNode

# AI
from .ai import (
    ActiveModel,
    AiModel,
    ModelType,
)
from .app_settings import ApplicationSettings

# Case
from .case import (
    Case,
)

# Center
from .center import (
    Center,
    CenterProduct,
    CenterResource,
    CenterShift,
    CenterWaste,
)

# TODO Review module
# from .permissions import ()
# Person
from .person import (
    Employee,
    EmployeeQualification,
    EmployeeType,
    Examiner,
    FirstName,
    LastName,
    Patient,
    PatientExternalID,
    Person,
    PortalUserInfo,
    Profession,
)

# Product
from .product import (
    Product,
    ProductGroup,
    ProductMaterial,
    ProductWeight,
    ReferenceProduct,
)
from .qualification import (
    Qualification,
    QualificationType,
)
from .shift import (
    ScheduledDays,
    Shift,
    ShiftType,
)

__all__ = [
    # AI
    "AiModel",
    "ActiveModel",
    "ModelType",
    "ApplicationSettings",
    "NetworkNode",
    # Case
    "Case",
    # Center
    "Center",
    "CenterProduct",
    "CenterResource",
    "CenterWaste",
    "CenterShift",
    # Person
    "Person",
    "Patient",
    "PatientExternalID",
    "Examiner",
    "PortalUserInfo",
    "FirstName",
    "LastName",
    "Profession",
    "Employee",
    "EmployeeType",
    "EmployeeQualification",
    # Product
    "Product",
    "ProductMaterial",
    "ProductGroup",
    "ReferenceProduct",
    "ProductWeight",
    # Qualification
    "Qualification",
    "QualificationType",
    # Shift
    "Shift",
    "ShiftType",
    "ScheduledDays",
]
