from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from lx_dtypes.models.contracts.json_types import JsonScalar

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.schemas.k_pseudonymity import (
    KPseudonymityAuditManifest,
    KPseudonymityReleaseConfig,
    ReleasePredicateAudit,
)
from endoreg_db.services.privacy.k_pseudonymity_predicate import (
    KPseudonymityInputError,
    ReleaseRow,
    evaluate_release_predicate,
    jensen_shannon_divergence,
    total_variation_distance,
    wasserstein_1_distance,
)
from endoreg_db.services.privacy.k_pseudonymity_predicate import (
    canonical_value as _canonical_value,
)
from endoreg_db.services.privacy.k_pseudonymity_predicate import (
    equivalence_classes as _equivalence_classes,
)


@dataclass(frozen=True)
class KPseudonymityReleaseResult:
    released_rows: tuple[ReleaseRow, ...] | None
    manifest: KPseudonymityAuditManifest


def build_k_pseudonymous_release(
    rows: Sequence[Mapping[str, object]],
    config: KPseudonymityReleaseConfig,
) -> KPseudonymityReleaseResult:
    """
    Construct a bounded synthetic augmentation and release only a feasible table.

    Real input rows are normalized into a new table and never modified. Synthetic
    provenance is retained only in the protected manifest, not in released rows.
    """

    try:
        original_rows = native.prepare_k_pseudonymity_rows(
            rows,
            config.release_columns,
            config.missing_value_token,
            config.max_input_rows,
            [
                (sensitive.name, sensitive.allowed_values)
                for sensitive in config.sensitive_attributes
            ],
            config.max_candidate_combinations,
        )
    except native.NativeValidationError as exc:
        raise KPseudonymityInputError(str(exc)) from None
    initial_audit = evaluate_release_predicate(
        reference_rows=original_rows,
        candidate_rows=original_rows,
        config=config,
    )
    if initial_audit.feasible:
        return _result(
            rows=original_rows,
            config=config,
            initial_audit=initial_audit,
            final_audit=initial_audit,
            synthetic_indices=(),
            state_evaluations=1,
            reason="initial_table_satisfies_release_predicate",
        )

    classes = _equivalence_classes(original_rows, config.quasi_identifiers)

    def assess_candidate(
        candidate_rows: tuple[ReleaseRow, ...],
    ) -> tuple[bool, float, ReleasePredicateAudit]:
        audit = evaluate_release_predicate(
            reference_rows=original_rows, candidate_rows=candidate_rows, config=config
        )
        return audit.feasible, audit.d_util, audit

    def canonical_row_key(row: ReleaseRow) -> bytes:
        # UTF-8 byte order preserves Python's lexical order, including lone
        # surrogates, while the persisted manifest keeps strict UTF-8 encoding.
        return _canonical_row(row, config.release_columns).encode(
            "utf-8", "surrogatepass"
        )

    weights = config.repair_cost_weights
    release_rows, final_audit, state_evaluations, reason = (
        native.search_k_pseudonymous_release(
            original_rows,
            [classes[key] for key in sorted(classes)],
            [
                (
                    sensitive.name,
                    sensitive.allowed_values,
                    sensitive.l_diversity,
                    sensitive.t_closeness,
                )
                for sensitive in config.sensitive_attributes
            ],
            config.max_synthetic_rows,
            config.max_state_evaluations,
            config.k,
            (weights.size, weights.sensitive_changes, weights.distribution),
            assess_candidate,
            _canonical_value,
            canonical_row_key,
        )
    )
    if final_audit is None:
        final_audit = initial_audit
    if not isinstance(final_audit, ReleasePredicateAudit):
        raise TypeError("Native privacy search returned an invalid release audit")

    return _result(
        rows=release_rows,
        config=config,
        initial_audit=initial_audit,
        final_audit=final_audit,
        synthetic_indices=tuple(range(len(original_rows), len(release_rows))),
        state_evaluations=state_evaluations,
        reason=reason,
    )


def _result(
    *,
    rows: tuple[ReleaseRow, ...],
    config: KPseudonymityReleaseConfig,
    initial_audit: ReleasePredicateAudit,
    final_audit: ReleasePredicateAudit,
    synthetic_indices: tuple[int, ...],
    state_evaluations: int,
    reason: str,
) -> KPseudonymityReleaseResult:
    released = final_audit.feasible
    synthetic_count = len(synthetic_indices)
    manifest = KPseudonymityAuditManifest(
        status="released" if released else "no_release",
        reason=reason,
        configuration=config,
        original_row_count=len(rows) - synthetic_count,
        release_row_count=len(rows),
        synthetic_row_count=synthetic_count,
        synthetic_row_proportion=synthetic_count / len(rows),
        synthetic_row_indices=synthetic_indices,
        state_evaluations=state_evaluations,
        source_table_sha256=_ordered_table_sha256(
            rows[: len(rows) - synthetic_count], config.release_columns
        ),
        release_table_sha256=_ordered_table_sha256(rows, config.release_columns),
        initial_predicate=initial_audit,
        final_predicate=final_audit,
    )
    return KPseudonymityReleaseResult(
        released_rows=tuple(_copy_row(row) for row in rows) if released else None,
        manifest=manifest,
    )


def _copy_row(row: Mapping[str, (JsonScalar | None)]) -> ReleaseRow:
    return dict(row)


def _canonical_row(row: ReleaseRow, columns: Sequence[str]) -> str:
    return json.dumps(
        [_canonical_value(row[column]) for column in columns],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _ordered_table_sha256(rows: Sequence[ReleaseRow], columns: Sequence[str]) -> str:
    digest = hashlib.sha256()
    for row in rows:
        encoded = _canonical_row(row, columns).encode("utf-8")
        digest.update(len(encoded).to_bytes(8, byteorder="big"))
        digest.update(encoded)
    return digest.hexdigest()


__all__ = [
    "KPseudonymityInputError",
    "KPseudonymityReleaseResult",
    "ReleaseRow",
    "build_k_pseudonymous_release",
    "evaluate_release_predicate",
    "jensen_shannon_divergence",
    "total_variation_distance",
    "wasserstein_1_distance",
]
