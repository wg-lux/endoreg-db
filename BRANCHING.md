# Branching strategy

This policy is shared by the repositories that produce LuxNix wheels:
`lx-annotate`, `endoreg-db`, `lx-ai-core`, `lx-anonymizer`, `lx-data-models`
and `lx-terminology-editor`. Keep the copies identical.

## Branches

| Branch | Purpose | Starts from | Merges into |
| --- | --- | --- | --- |
| `main` | Released, deployable code | - | - |
| `develop` | Integration of finished work | `main` | `main`, by release pull request |
| `feature/<topic>`, `fix/<topic>`, `docs/<topic>`, `chore/<topic>` | One focused change | `develop` | `develop` |
| `release/<X.Y.Z>` | Optional stabilization while `develop` moves on | `develop` | `main`, then `develop` |
| `hotfix/<topic>` | Urgent correction of a released version | `main` | `main`, then `develop` |

`main` and `develop` are permanent. Delete all other branches after merging.
Do not push directly to `main`, and never force-push `main` or `develop`.

## Everyday changes

```bash
git fetch origin
git switch -c feature/<topic> origin/develop
# commit, then:
git push -u origin feature/<topic>
```

Open a pull request against `develop`. Merge it when the checks pass and a
maintainer has reviewed it. Prefer squash merges here. Keep branches short-lived
and update them from `develop` often.

## Releases

1. On `develop` or `release/<X.Y.Z>`, set the version and update the changelog,
   if the repository has one.
2. Open a pull request against `main`. Use a **merge commit**, not a squash or
   rebase, so that `main` and `develop` keep a shared history.
3. Tag the resulting commit on `main` as `v<X.Y.Z>`. The tag must match the
   package version. Never move or reuse a published tag.
4. Build and publish the wheel from that tag, following the repository's
   release instructions.
5. Merge `main` back into `develop`.

Release dependencies before the packages that use them. Consumers pin published
versions, not branches.

## Hotfixes

Branch from `main`, raise the patch version, and open a pull request against
`main`. Release it as above, then merge `main` back into `develop` so that the
next release keeps the correction.

## Enforcement

The `Branch policy` workflow rejects pull requests to `main` unless they come
from `develop`, `release/*` or `hotfix/*` in this repository. Dependabot
branches are also accepted, because security updates target the default branch.

The workflow cannot block direct pushes. Maintainers must also protect `main`
and `develop` in the GitHub repository settings: require a pull request and
passing checks, and disallow force pushes and deletion.
