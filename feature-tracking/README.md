# Feature Tracking for Production Readiness

Feature YAML records scope, acceptance criteria, and verification evidence for
major EndoReg-DB features. Production readiness requires every required criterion
to be `verified` with traceable evidence. Percentages summarize progress.

To choose an area to explore, see the
[project development guide](../docs/README.md#project-development).

## Choose an outcome

Lead the feature description with who benefits and what they can finish.
When choosing between improvements, consider how often the problem occurs,
how much work it costs and whether it blocks the next step. Prefer the
smallest change that delivers a usable result.

Use an existing acceptance criterion where possible. Measure a delay or
manual step before and after the change, or reproduce a blocked workflow
and show it succeeds. For playback recovery, verify that the reviewer can
open the recording and that a late worker cannot replace the repaired copy.
Record the evidence in the owning YAML. A readiness percentage measures
criteria verified, not the benefit to users.

## Recall before work

`recall` searches every feature, lock and message at once. Give it the files you
intend to change, or terms from the problem:

```bash
./feature-tracking/tracker.py recall endoreg_db/services/imports/recovery.py
./feature-tracking/tracker.py recall torch cuDNN --limit 3
./feature-tracking/tracker.py show storage_security
./feature-tracking/tracker.py show storage_security storage_contract
```

Matches in identifiers and titles, and rare terms, rank first. A path is
shortened from the left until the registry mentions it. Recall includes
messages to other owners, so findings survive the session that received them
until they expire. No match exits `1`.

Agents connected to the `wg-lux` Model Context Protocol (MCP) server can recall
across repositories, for example `recall_features(repo="lx-annotate",
query="hls lease")`, then `get_committed_requirement` for one criterion. These
tools read YAML committed at HEAD. Uncommitted assessments, locks and messages
appear only in this command. Commit assessments to share them through MCP. See
the [LuxNix server](https://github.com/wg-lux/luxnix), `wg-lux-mcp/README.md`.

`show <feature>` lists criteria and blockers. Add a criterion for its
acceptance, evidence and notes, or `--full` for everything; large features
exceed 100 KB. Bullet numbers match `update --acceptance-bullet`. Feature names
accept the identifier or YAML file name.

## Quick start

Run commands from the repository root:

```bash
./feature-tracking/tracker.py
./feature-tracking/tracker.py show dicom
./feature-tracking/tracker.py validate
./feature-tracking/tracker.py check dicom fhir
./feature-tracking/tracker.py overview --all
```

The default overview marks features as evaluated when their structure and policy
checks pass. Criteria show their verification state. `check` exits `1` when a
selected feature has unmet readiness criteria. Invalid YAML, policy violations,
or unsafe commands exit `2`.

Historical test commands preserve the environment used at the time. When
repeating them, omit `TEST_DB_*`. Today's pytest fixture starts an isolated
PostgreSQL server and ignores those variables. See the [configuration guide](../setup/CONFIGURATION_GUIDE.md#settings-modules)
for development and test database selection.

## Feature locks and messages

Local coordination messages live in `feature-tracking/.messages/`. Record
readiness evidence in feature YAML. Feature discovery skips the navigation map
`structure.yml` in both the working tree and Git index.

Before changing a file, acquire a time-limited lock. Omitting `--criterion` and
`--file` locks the whole feature; narrower scopes allow independent work.

```bash
./feature-tracking/tracker.py lock acquire standard \
  --criterion terminal_commands \
  --file feature-tracking/tracker.py \
  --owner "codex/session-42" --ttl-minutes 240
./feature-tracking/tracker.py lock status standard
./feature-tracking/tracker.py lock renew <lock_id> \
  --owner "codex/session-42" --ttl-minutes 240
./feature-tracking/tracker.py lock release <lock_id> --owner "codex/session-42"
```

Feature-wide locks conflict with every lock for that feature. Identical
criteria and overlapping files also conflict, including across features. The
default lifetime is four hours and the maximum is 24 hours. Expired locks are
removed by the next lock operation. Runtime locks are not versioned.

Use the same stable owner identifier for owner-private messages. Read the inbox
before changes; lock acquisition also shows unread messages.

```bash
./feature-tracking/tracker.py message inbox --owner "codex/session-42"
./feature-tracking/tracker.py message send \
  --from "codex/manager" --to "codex/session-42" --severity blocking \
  --subject "Correct evidence" --body "Run tracker.py validate." \
  --feature standard --criterion terminal_commands
./feature-tracking/tracker.py message ack <message_id> --owner "codex/session-42"
./feature-tracking/tracker.py message reply <message_id> \
  --from "codex/session-42" --body "Corrected; validation passes."
```

Messages expire and reject terminal control characters. Keep secrets, patient
data, and sensitive payloads out of them.

### Message alarm for running agents

Every tracker command run with `--owner` or `--from` from inside a Claude Code
or Codex session binds that owner to the session (`CLAUDE_CODE_SESSION_ID` or
`CODEX_THREAD_ID`, stored in `.messages/sessions/` for up to 24 hours). The
project hooks in `.claude/settings.json` and `.codex/hooks.json` run
`tracker.py message alarm --runtime <claude_code|codex>` after every tool call
and on every user prompt. Unread messages for a bound owner are injected into
the agent's context as an `ALARM`: new messages immediately, unacknowledged
ones again every five minutes until `message ack`. Hook errors exit `1` and
never block the agent. Codex asks for a one-time trust review of project
hooks (`/hooks`).

## Typed multi-agent orchestration

Use multiple workers only for independently executable branches. A strict JSON
contract selects `single_agent` or `centralized_multi_agent`, names one
orchestrator, limits workers to four and turns to one or two, and caps the total
token budget at 50,000. Each work unit has one responsibility and returns a
schema-valid result with `task_status`, evidenced `findings`, confidence, and
explicit `gaps`. Workers report to the orchestrator, not to a peer mesh.

Centralized plans select `native_subagent` or `external_codex_exec`. Native
subagents inherit the parent permission boundary. External workers permit only
`read-only` or `workspace-write` with approval policy `never`. Both backends use
the same locks, owners, structured results, budgets, and checkpoints.

```bash
./feature-tracking/tracker.py orchestration validate run-contract.json
./feature-tracking/tracker.py orchestration checkpoint run-contract.json audit_api \
  --status in_progress
./feature-tracking/tracker.py orchestration checkpoint run-contract.json audit_api \
  --status complete --result-file audit-api-result.json
```

Valid transitions are `pending` to `in_progress`, then `complete` or `blocked`.
Transitions are atomic and idempotent; invalid transitions fail loudly.

## Commit gate

The `commit-msg` hook requires every criterion of a feature named in the commit
message to be verified in staged YAML. Feature names are normalized for case,
underscores, hyphens, and spaces; template comments are ignored.

```bash
pre-commit install --hook-type pre-commit --hook-type commit-msg
./feature-tracking/tracker.py guard-commit-message .git/COMMIT_EDITMSG
```

The guard reads the Git index, so unstaged assessments cannot bypass it.

## Assessments, completion, and evidence

```bash
./feature-tracking/tracker.py update dicom security_controls \
  --status verified --assessed-by "name@example.org" \
  --acceptance-bullet 1 --acceptance-bullet 2 \
  --note "Both acceptance points are satisfied; no required work remains." \
  --evidence review "security-review-2026-07-17" \
  --evidence test "tests/services/test_dicom_interoperability.py"
./feature-tracking/tracker.py verify dicom automated_tests \
  --update --assessed-by "name@example.org"
./feature-tracking/tracker.py done dicom \
  --assessed-by "name@example.org" --note "Production approval 2026-07"
./feature-tracking/tracker.py reopen dicom documented_scope \
  --assessed-by "name@example.org" --note "A new DICOM profile is supported"
```

Review every acceptance bullet against evidence before marking it `verified`.
Describe the fulfilled state in the assessment note. `validate` rejects verified
criteria with outstanding work. `verify --update` records successful commands as
`in_progress` and failures as `blocked`. A review is required to mark a criterion
`verified`. Updates use atomic, structured-logging file-operation wrappers.

`done` records assessor, time, and rationale and moves YAML atomically into
`feature-tracking/done/`. Reopening moves it back and sets the named criterion
to `in_progress`. Completed assessments are otherwise immutable.

Each feature has a stable identifier, name, description, owners, and required
categories.
Each criterion has acceptance statements, a verification method, and an assessment.
Allowed states are `not_assessed`, `in_progress`, `blocked`, and `verified`.
Mark optional criteria with `required: false`. Clinical and security criteria
require the same explicit assessment.

Evidence is a durable, reviewable test, command, review identifier, runbook,
dashboard, approved document, or reproducible demonstration. “Works locally”
and percentages are insufficient.
Commands are argument lists executed without a shell.
Multi-repository checks use ordered commands with absolute working
directories. A criterion may define `command` or `commands`, never both.

## Maintenance workflow

1. Sharpen acceptance criteria before or with implementation.
2. Implement and test.
3. Run the verification or complete the manual review.
4. Update the assessment with durable evidence.
5. Run `validate`, then `check <feature>`.
6. Review definition, assessment, and evidence changes together.

Consolidate scope, acceptance criteria, and readiness assessments into the owning
feature YAML. Keep useful design history, operational instructions, and executable
contracts in Markdown. Link those pages from the feature’s `source_documents`
with `disposition: reference` and link back to the owning feature YAML.
See [AGENTS.md](../AGENTS.md) for the tracking rules.
