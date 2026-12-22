# Releasing

A release is published to PyPI by `.github/workflows/release.yml`, with **Trusted
Publishing** (the workflow proves its identity to PyPI, so no API token is stored in
the repository or anywhere else) and **signed build-provenance attestations**
(PEP 740), which are uploaded with the files.

## One-time setup

1. **PyPI.** Open `https://pypi.org/manage/project/kedis-python/settings/publishing/`
   and add a trusted publisher (GitHub) with exactly:
   - Owner: `Hogwarts-coder10`
   - Repository name: `kedis-python`
   - Workflow name: `release.yml`
   - Environment name: `pypi`

   A mismatch in any of the four means PyPI refuses the upload.
2. **TestPyPI**, to try the whole path without publishing for real. It is a separate
   site with a separate account: add the same publisher at
   `https://test.pypi.org/manage/project/kedis-python/settings/publishing/` with the
   environment name `testpypi`. If the project does not exist there yet, add it as a
   pending publisher from your account's publishing page.
3. **GitHub.** In the repository's Settings, Environments, create `pypi` and
   `testpypi`. On `pypi`, add yourself as a required reviewer, so every release waits
   for one click of approval before anything is uploaded.

`release.yml` must stay a normal workflow: Trusted Publishing cannot be used from
inside a reusable workflow.

## Trying it first (TestPyPI)

Actions, `release`, Run workflow. It builds the files, runs the checks and uploads them
to TestPyPI with their attestations. TestPyPI does not accept a file it already has, so
a second run skips the files that are there; bump the version to upload new ones.

## Releasing

1. Set the new version in `pyproject.toml`, `kedis_python/main.py` and
   `kedis_python/ui.py`, and date the CHANGELOG heading.
2. Commit, push, and wait for the `tests` workflow to pass.
3. On GitHub, create a release with the tag `vX.Y.Z` on that commit, and publish it.
4. The `release` workflow builds the files, checks that the tag matches the version in
   `pyproject.toml` (a mismatch stops it before anything is uploaded), installs the wheel
   and starts the server, then waits for your approval on `pypi` and publishes.
5. Check the new version on PyPI, and install it in a clean environment.

## What the provenance says, and does not

The attestation says the files were published by this repository's `release.yml`
workflow, through the `pypi` environment. It does not say the code is free of bugs, and
anyone who can create a release or approve the environment can publish: keep that list
short. See <https://docs.pypi.org/attestations/> for how PyPI verifies and shows them.

## Pinned actions

Every action in `release.yml` is pinned to a full commit SHA, with the version it is in
a comment, because this workflow holds the permission to publish. To update one,
resolve the new tag to its commit (for an annotated tag, the commit it points to, not
the tag object) and change the SHA and the comment together. A test fails if an action
in `release.yml` is pinned to anything else.
