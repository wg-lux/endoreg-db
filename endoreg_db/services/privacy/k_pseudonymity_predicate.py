from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations
from typing import TypeAlias

from lx_dtypes.models.contracts.json_types import JsonScalar

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.schemas.k_pseudonymity import (
    EquivalenceClassAudit,
    KPseudonymityReleaseConfig,
    ProjectionAudit,
    ReleasePredicateAudit,
    SensitiveAttributeConfig,
    SensitiveClassMetric,
    UtilityFeatureAudit,
    UtilityFeatureKind,
)

ReleaseRow: TypeAlias = dict[str, (JsonScalar | None)]
ClassKey: TypeAlias = tuple[str, ...]


class KPseudonymityInputError(ValueError):
    """Raised when a release table violates the declared typed boundary."""


@dataclass(frozen=True, slots=True)
class _SensitiveMetricResult:
    metric: SensitiveClassMetric
    violations: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _EquivalenceClassResult:
    audit: EquivalenceClassAudit
    violations: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _EquivalenceClassesResult:
    audits: tuple[EquivalenceClassAudit, ...]
    violations: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _UtilityConstraintResult:
    audits: tuple[UtilityFeatureAudit, ...]
    d_util: float
    violations: tuple[str, ...]


def _validate_predicate_tables(
    reference_rows: Sequence[ReleaseRow],
    candidate_rows: Sequence[ReleaseRow],
) -> None:
    if not reference_rows:
        raise KPseudonymityInputError("reference table must not be empty")
    if not candidate_rows:
        raise KPseudonymityInputError("candidate table must not be empty")


def _reference_sensitive_distributions(
    reference_rows: Sequence[ReleaseRow],
    config: KPseudonymityReleaseConfig,
) -> dict[str, dict[str, float]]:
    return {
        item.name: categorical_distribution(reference_rows, item.name)
        for item in config.sensitive_attributes
    }


def _evaluate_sensitive_metric(
    *,
    class_key: ClassKey,
    class_rows: Sequence[ReleaseRow],
    sensitive: SensitiveAttributeConfig,
    reference_distribution: Mapping[str, float],
) -> _SensitiveMetricResult:
    class_distribution = categorical_distribution(class_rows, sensitive.name)
    tv_distance = total_variation_distance(
        class_distribution,
        reference_distribution,
    )
    distinct_count = len(class_distribution)
    l_satisfied = (
        sensitive.l_diversity is None or distinct_count >= sensitive.l_diversity
    )
    t_satisfied = sensitive.t_closeness is None or native.privacy_constraint_satisfied(
        tv_distance, sensitive.t_closeness
    )
    violations: list[str] = []
    if not l_satisfied:
        violations.append(
            f"l:{sensitive.name}:{_class_label(class_key)}:distinct={distinct_count}"
        )
    if not t_satisfied:
        violations.append(
            f"t:{sensitive.name}:{_class_label(class_key)}:distance={tv_distance:.12g}"
        )
    return _SensitiveMetricResult(
        metric=SensitiveClassMetric(
            attribute=sensitive.name,
            distinct_value_count=distinct_count,
            l_threshold=sensitive.l_diversity,
            total_variation_distance=tv_distance,
            t_threshold=sensitive.t_closeness,
            l_satisfied=l_satisfied,
            t_satisfied=t_satisfied,
        ),
        violations=tuple(violations),
    )


def _evaluate_equivalence_class(
    *,
    class_key: ClassKey,
    class_rows: Sequence[ReleaseRow],
    reference_distributions: Mapping[str, Mapping[str, float]],
    config: KPseudonymityReleaseConfig,
) -> _EquivalenceClassResult:
    k_deficit = max(config.k - len(class_rows), 0)
    violations: list[str] = []
    if k_deficit:
        violations.append(f"k:{_class_label(class_key)}:deficit={k_deficit}")
    sensitive_metrics: list[SensitiveClassMetric] = []
    for sensitive in config.sensitive_attributes:
        result = _evaluate_sensitive_metric(
            class_key=class_key,
            class_rows=class_rows,
            sensitive=sensitive,
            reference_distribution=reference_distributions[sensitive.name],
        )
        sensitive_metrics.append(result.metric)
        violations.extend(result.violations)
    return _EquivalenceClassResult(
        audit=EquivalenceClassAudit(
            quasi_identifier_values={
                name: _display_canonical(value)
                for name, value in zip(config.quasi_identifiers, class_key, strict=True)
            },
            row_count=len(class_rows),
            k_deficit=k_deficit,
            sensitive_metrics=tuple(sensitive_metrics),
        ),
        violations=tuple(violations),
    )


def _evaluate_equivalence_classes(
    *,
    candidate_rows: Sequence[ReleaseRow],
    reference_distributions: Mapping[str, Mapping[str, float]],
    config: KPseudonymityReleaseConfig,
) -> _EquivalenceClassesResult:
    classes = equivalence_classes(candidate_rows, config.quasi_identifiers)
    audits: list[EquivalenceClassAudit] = []
    violations: list[str] = []
    for class_key in sorted(classes):
        result = _evaluate_equivalence_class(
            class_key=class_key,
            class_rows=classes[class_key],
            reference_distributions=reference_distributions,
            config=config,
        )
        audits.append(result.audit)
        violations.extend(result.violations)
    return _EquivalenceClassesResult(
        audits=tuple(audits),
        violations=tuple(violations),
    )


def _evaluate_utility_constraint(
    *,
    reference_rows: Sequence[ReleaseRow],
    candidate_rows: Sequence[ReleaseRow],
    config: KPseudonymityReleaseConfig,
) -> _UtilityConstraintResult:
    audits = _utility_audits(
        reference_rows=reference_rows,
        candidate_rows=candidate_rows,
        config=config,
    )
    d_util = sum(item.weighted_discrepancy for item in audits)
    violations = (
        ()
        if native.privacy_constraint_satisfied(d_util, config.tau_max)
        else (f"utility:d_util={d_util:.12g}",)
    )
    return _UtilityConstraintResult(
        audits=audits,
        d_util=d_util,
        violations=violations,
    )


def evaluate_release_predicate(
    *,
    reference_rows: Sequence[ReleaseRow],
    candidate_rows: Sequence[ReleaseRow],
    config: KPseudonymityReleaseConfig,
) -> ReleasePredicateAudit:
    _validate_predicate_tables(reference_rows, candidate_rows)
    reference_distributions = _reference_sensitive_distributions(
        reference_rows,
        config,
    )
    class_result = _evaluate_equivalence_classes(
        candidate_rows=candidate_rows,
        reference_distributions=reference_distributions,
        config=config,
    )
    utility_result = _evaluate_utility_constraint(
        reference_rows=reference_rows,
        candidate_rows=candidate_rows,
        config=config,
    )
    violations = (*class_result.violations, *utility_result.violations)
    projections = (
        _projection_audits(candidate_rows, config)
        if config.include_projection_diagnostics
        else ()
    )
    return ReleasePredicateAudit(
        feasible=not violations,
        d_util=utility_result.d_util,
        tau_max=config.tau_max,
        equivalence_classes=class_result.audits,
        projection_diagnostics=projections,
        utility_features=utility_result.audits,
        violations=violations,
    )


def total_variation_distance(
    left: Mapping[str, float],
    right: Mapping[str, float],
) -> float:
    return native.privacy_total_variation(left, right, set(left) | set(right))


def jensen_shannon_divergence(
    left: Mapping[str, float],
    right: Mapping[str, float],
) -> float:
    return native.privacy_jensen_shannon(left, right, set(left) | set(right))


def wasserstein_1_distance(
    left: Sequence[float],
    right: Sequence[float],
) -> float:
    try:
        return native.privacy_wasserstein_samples(left, right)
    except native.NativeValidationError as exc:
        raise KPseudonymityInputError(str(exc)) from None


def _utility_audits(
    *,
    reference_rows: Sequence[ReleaseRow],
    candidate_rows: Sequence[ReleaseRow],
    config: KPseudonymityReleaseConfig,
) -> tuple[UtilityFeatureAudit, ...]:
    audits: list[UtilityFeatureAudit] = []
    for feature in config.utility_features:
        if feature.kind is UtilityFeatureKind.CATEGORICAL:
            discrepancy = jensen_shannon_divergence(
                categorical_distribution(reference_rows, feature.name),
                categorical_distribution(candidate_rows, feature.name),
            )
        else:
            assert feature.normalization_scale is not None
            discrepancy = (
                wasserstein_1_distance(
                    _numeric_values(reference_rows, feature.name),
                    _numeric_values(candidate_rows, feature.name),
                )
                / feature.normalization_scale
            )
        audits.append(
            UtilityFeatureAudit(
                name=feature.name,
                kind=feature.kind,
                discrepancy=discrepancy,
                weight=feature.weight,
                weighted_discrepancy=feature.weight * discrepancy,
            )
        )
    return tuple(audits)


def _parse_numeric_string(value: str, *, index: int, field: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise KPseudonymityInputError(
            f"row {index} utility feature {field} must be numeric"
        ) from exc
    if not math.isfinite(parsed):
        raise KPseudonymityInputError(
            f"row {index} utility feature {field} must be finite numeric data"
        )
    return parsed


def _numeric_value(value: (JsonScalar | None), *, index: int, field: str) -> float:
    if isinstance(value, bool):
        raise KPseudonymityInputError(
            f"row {index} utility feature {field} must be finite numeric data"
        )
    if isinstance(value, str):
        return _parse_numeric_string(value, index=index, field=field)
    if isinstance(value, int | float):
        parsed = float(value)
        if math.isfinite(parsed):
            return parsed
    raise KPseudonymityInputError(
        f"row {index} utility feature {field} must be finite numeric data"
    )


def _numeric_values(
    rows: Sequence[ReleaseRow],
    field: str,
) -> tuple[float, ...]:
    return tuple(
        _numeric_value(row[field], index=index, field=field)
        for index, row in enumerate(rows)
    )


def categorical_distribution(
    rows: Sequence[ReleaseRow],
    field: str,
) -> dict[str, float]:
    return native.privacy_categorical_distribution(
        canonical_value(row[field]) for row in rows
    )


def _canonical_class_keys(
    rows: Sequence[ReleaseRow], fields: Sequence[str]
) -> list[ClassKey]:
    return [tuple(canonical_value(row[field]) for field in fields) for row in rows]


def _intern_class_keys(keys: Sequence[ClassKey]) -> list[list[int]]:
    atom_ids: dict[str, int] = {}
    return [[atom_ids.setdefault(atom, len(atom_ids)) for atom in key] for key in keys]


def equivalence_classes(
    rows: Sequence[ReleaseRow],
    fields: Sequence[str],
) -> dict[ClassKey, list[ReleaseRow]]:
    indexed_rows = tuple(rows)
    keys = _canonical_class_keys(indexed_rows, fields)
    groups = native.group_privacy_release_rows(_intern_class_keys(keys))
    return {
        keys[group[0]]: [indexed_rows[index] for index in group] for group in groups
    }


def _projection_audits(
    rows: Sequence[ReleaseRow],
    config: KPseudonymityReleaseConfig,
) -> tuple[ProjectionAudit, ...]:
    fields = config.quasi_identifiers
    columns = range(len(fields))
    projections = [
        projection
        for size in range(1, len(fields) + 1)
        for projection in combinations(columns, size)
    ]
    keys = _canonical_class_keys(rows, fields)
    audits = native.audit_privacy_release_projections(
        _intern_class_keys(keys),
        projections,
        min(config.k, len(keys) + 1),
    )
    return tuple(
        ProjectionAudit(
            quasi_identifiers=tuple(fields[index] for index in projection),
            class_count=class_count,
            minimum_class_size=minimum_class_size,
            underprotected_class_count=underprotected_class_count,
        )
        for projection, (
            class_count,
            minimum_class_size,
            underprotected_class_count,
        ) in zip(projections, audits, strict=True)
    )


def canonical_value(value: (JsonScalar | None)) -> str:
    if value is None:
        return "none:"
    if isinstance(value, bool):
        return f"bool:{str(value).lower()}"
    if isinstance(value, int):
        return f"int:{value}"
    if isinstance(value, float):
        return f"float:{value.hex()}"
    return f"str:{value}"


def _display_canonical(value: str) -> str:
    _, _, display = value.partition(":")
    return display


def _class_label(key: ClassKey) -> str:
    return "|".join(key)


__all__ = [
    "ClassKey",
    "KPseudonymityInputError",
    "ReleaseRow",
    "canonical_value",
    "categorical_distribution",
    "equivalence_classes",
    "evaluate_release_predicate",
    "jensen_shannon_divergence",
    "total_variation_distance",
    "wasserstein_1_distance",
]
