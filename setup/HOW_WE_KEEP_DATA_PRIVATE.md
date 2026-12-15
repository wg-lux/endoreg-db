# How EndoReg-DB keeps data private

This page explains, in plain language, how the repository handles patient data.
It describes what the code does. It is not a privacy or security sign-off for
any particular hospital or server: that needs the operator's own review and the
evidence recorded in the feature tracker, for example
[Anonymization.yml](../feature-tracking/Anonymization.yml) and
[StorageSecurity.yml](../feature-tracking/StorageSecurity.yml).

## What counts as sensitive, and where it enters

Sensitive data includes patient and examiner names, date of birth, examination
date and time, case numbers, device serial numbers, other external identifiers,
file paths, and free text that could identify someone. In videos, identifiers
are often burned into the image as text overlays; in reports they appear in the
Portable Document Format (PDF) content and extracted text. Unprocessed ("raw")
videos, frames, and reports are always treated as sensitive. The full list is in
the [anonymization contract](../docs/anonymization_contract.md#protection-scope).

Data enters a site in three ways, all described in the
[import and transfer runbook](../docs/hub_ingest_operations.md):

- **Watched folders** on the local machine (reports, videos, already
  anonymized files with a metadata file, and SAP export archives).
- **Upload through the application programming interface (API)**, subject to
  the API's permission checks.
- **Hub transfer**, where a central hub receives already processed media from a
  site. Raw media are neither sent nor accepted on this path.

## Anonymization

Every imported report and video is anonymized locally with the `lx-anonymizer`
package. For reports, it removes identifiers from the PDF and its extracted text.
For videos, it reads on-screen text with optical character recognition (OCR) and
masks identifying regions in the frames. The identifying values found this way
are stored separately (see below), not in the anonymized file.

Anonymization software can miss things, so a person must check the result. A
reviewer confirms the patient identity against the source and inspects the
published anonymized document or video for remaining identifiers. Only a
`validated` item may be released for clinical use, export, or hub transfer. See
the [human validation workflow](../docs/human_validation_workflow.md) and the
[anonymization contract](../docs/anonymization_contract.md#state-and-release-model).

## Pseudonymization: linking records without names

To recognize that two examinations belong to the same patient, the system stores
the identifying values in a `SensitiveMeta` record and derives two keyed hashes:
a patient hash from first name, last name, date of birth, center, and a secret
site salt, and an examination hash that also includes the examination date.
Because the center and the salt are inputs, identical names and birth dates at
two centers do not produce the same hash, and nobody without the salt can
recompute it. Such a hash is a pseudonym, not proof of anonymity. Details:

- [Sensitive metadata lifecycle](../docs/sensitive_meta_lifecycle.md): when the
  record is created and updated and how the hashes are recalculated.
- [Patient identity and cross-center matching](../docs/source_patient_matching.md).
- [Controlled (k, l, t) release view](../docs/guides/k_pseudonymity_release.md):
  an optional check that a de-identified research table meets configured group
  size and diversity thresholds before it is released.

## Encryption at rest

All application files live under one runtime directory (`LX_RUNTIME_ROOT`),
which deployments place on an encrypted filesystem. On top of that, canonical
raw and processed videos, imported reports, and model weights are written in
the application's own encrypted format (LXENC, chunked AES-GCM authenticated
encryption). Streaming segments are encrypted with keys stored wrapped in the
database. Some files, such as upload copies, extracted frames, and temporary
working files, rely only on the encrypted filesystem. The
[storage and cleanup guide](../docs/storage_lifecycle.md#what-is-stored-and-how-it-is-protected)
lists each kind of file and its protection. Key handling is described in
[secret rotation](../docs/secret_rotation.md) and
[key rotation](../docs/key_rotation.md). The long-lived master key stays on
the local machine; it is never placed in payloads, application configuration,
the database, or version control.

## Encryption in transit

Network links between sites and the hub are treated as hostile. The project
plans three phases:

1. **Transport (phase 1)** uses mutual Transport Layer Security (mTLS) to
   encrypt the connection and authenticate both nodes. A per-node shared
   secret authenticates requests only.
2. **Envelope encryption (phase 2)** protects each standalone file with its own
   key, wrapped with the receiving hub's public key. The [hub intake gateway](../docs/hub_intake_gateway.md)
   supports this over mTLS. Local tests do not establish that a site has deployed it.
   See the [transfer runbook](../docs/hub_ingest_operations.md#scope-and-security-phase).
3. **Key management service (phase 3):** key storage and rotation move to a
   managed service once the deployment platform provides one.

## Who can see what

Users sign in through Keycloak. Access to patients, examinations, and media is
limited to the centers a user is assigned to; requests for records of other
centers return "not found". Roles and assignments are explained in
[center access operations](../docs/center_access_operations.md). Selected
events, such as identity confirmations, annotations, and export approval, are
recorded in a tamper-evident audit ledger, in which each entry hashes the
previous one; see [audit ledger operations](../docs/audit_ledger_operations.md).
The ledger detects changes but is not digitally signed, so the database and its
backups must still be protected.

## What leaves a site, and what never does

- **Never leaves:** raw videos, raw frames, raw reports, the master key, and the
  identity salt.
- **May leave, after human validation:** anonymized, processed videos and
  reports sent to a hub over mTLS, and research exports. The validation
  workflow does not yet claim enforcement on every export path. Exports may contain
  pseudonymous hashes; the [threat model](../docs/endoreg-db-threat-model.md)
  explains what a recipient could still infer.

Upload copies are kept by default after a successful import; they are deleted
only when a workflow explicitly opts in. Quarantined files are never deleted by
age alone. Freeing local space after a confirmed hub transfer follows a separate
policy. See the [storage and cleanup guide](../docs/storage_lifecycle.md) and
[hub transfer storage freeing](../docs/hub_transfer_storage_freeing.md). Audit
ledger entries have no automatic deletion.

## Honest limits

- This page describes repository behavior, not a deployment's approval.
  Deployment readiness lives in the feature-tracking YAML files.
- When a date of birth or examination date cannot be extracted, the code
  currently fills in a random placeholder date, and missing names become
  `"unknown"`. These placeholders are not real patient data and must never be
  presented as such; see the
  [sensitive metadata lifecycle](../docs/sensitive_meta_lifecycle.md#creation-invariants).
- Pseudonymous hashes can be linked by anyone holding the salt, and a research
  recipient who already knows a patient's details may still recognize records.
  Read the [threat model](../docs/endoreg-db-threat-model.md) before sharing
  exports.
