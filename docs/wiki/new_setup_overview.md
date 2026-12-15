# New Setup Overview

## Purpose
This page explains the new setup at a high level:
- what gets installed/configured
- what data must be loaded
- which parts are runtime dependencies vs seed data
- how frontend/backend contracts fit together

## Scope
The new setup covers:
- backend application runtime (`endoreg_db`)
- base database seed data
- report/lookup workflow support
- media/report handling under `/api/media/...`
- optional external tools (for example report PDF renderer)

## Core Components
- `endoreg_db` Django backend (REST API)
- seeded reference data (loaded via management commands)
- YAML-based source files for dataloader-managed entities
- frontend clients consuming API contracts (snake_case)
- media/report endpoints (streaming/report artifacts)

## Setup Layers

### 1. Application Runtime
Install Python dependencies and configure environment for Django runtime.

Typical concerns:
- database connection
- storage/media paths
- auth configuration
- proxy deployment (`/api/` prefix added by proxy/project routing)

### 2. Site and reference data

Follow the [data loading guide](dataloader_yaml_authoring.md) to plan site
provisioning with `setup_deployment`. The compatibility command
`load_base_db_data` imports the pinned application catalogue and its dependencies.
Python callers use `endoreg_db.helpers.data_load_orchestrator.load_base_db_data`.

### 3. Clinical packages and study choices

Select the clinical terminology module and version for examinations, findings
and indications. Configure translated dropdowns through the shared study
vocabulary and reviewed overrides. A selectable database reference also needs
a matching provisioned row.

### 4. Reporting Workflow Integration
The new reporting flow depends on:
- lookup session endpoints (`/api/lookup/...`)
- report persistence (`/api/patient-examination-reports/save-submission`)
- history context (`/api/patient-examination-reports/history-context`)
- media artifacts (`/api/media/pdfs/...`, `/api/media/patients/.../timeline/`)

## Setup Order (Recommended)
1. Configure backend runtime and database.
2. Run migrations.
3. Validate, plan and apply the reviewed site and package configuration.
4. Verify the clinical terminology selection and effective study choices.
5. Start backend and verify health/API access.
6. Validate reporting flow (lookup init, recompute, draft save, final save).

## Validation Checklist
- Base data loads without dataloader errors.
- Required reference models exist (gender, examination, findings, etc.).
- Lookup init works for a created `patient_examination`.
- Report save returns `warnings`/`requirement_guidance` (advisory, not blocking).
- PDF/media artifact endpoints resolve after final report save.

## Documentation Boundaries
- Use this page for architecture/setup flow.
- Use `docs/wiki/new_setup_general_purpose.md` for why the setup exists and operational intent.
- Use the [data loading guide](dataloader_yaml_authoring.md) for YAML authoring rules and examples.
