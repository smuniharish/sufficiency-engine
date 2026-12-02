# Releasing

Releases are manual and performed by the maintainer; there is no publishing
workflow. The distribution is published to PyPI as `sufficiency-engine`, and the
documentation is built by Read the Docs from `.readthedocs.yaml`.

## Checklist

1. Confirm that the `main` branch passes continuous integration, including the
   PostgreSQL recovery job and, when its secrets are configured, the live model
   job. Locally, run `uv run python scripts/run_postgres_recovery.py` and
   `uv run python scripts/run_live_evaluation.py --repeats 3`.
2. Set the version in `pyproject.toml`, and `metadata.version` in both
   `SKILL.md` files, to the release version.
3. Move the `Unreleased` entries in `CHANGELOG.md` under the new version and
   state any change to the public API or stored session versions; see
   [Compatibility](compatibility.md).
4. Install every extra and group that the checks import, as continuous
   integration does, then run the full local checks:

    ```bash
    uv sync --locked --extra langgraph --extra observability --group docs --group local-integration --group live
    uv lock --check
    uv run --no-sync ruff check .
    uv run --no-sync ruff format --check .
    uv run --no-sync pyrefly check
    uv run --no-sync pytest --cov=sufficiency_engine --cov-branch --cov-report=term-missing --cov-fail-under=100
    uv run --no-sync zensical build --strict
    node scripts/render-diagrams.mjs --check
    ```

5. Build the distributions, verify them against `pyproject.toml`, and audit
   the locked dependencies:

    ```bash
    uv build
    uv run --no-sync python scripts/check_distribution.py
    uv run --no-sync python scripts/audit_dependencies.py
    ```

6. Install the wheel into a fresh environment and run the quickstart example.
7. Publish the files in `dist/` to PyPI with `uv publish`, using a credential
   that is never stored in the repository.
8. Tag the release commit with the version, for example `v2.0.0`, and push the
   tag.
9. On Read the Docs, activate the new tag; `stable` then follows it. See
   [Read the Docs versions](#read-the-docs-versions).

## Read the Docs versions

The repository's `.readthedocs.yaml` only defines how a revision is built;
version activation and the default version are dashboard settings.

Status after the 2.0.0 release (2026-12-02):

- Tag `v1.0.2` points to `790bb1ad63256c53312a32a9e1cd627dee323694`, the commit
  matching the published 1.0.2 sdist.
- Tag `v2.0.0` points to `a79dc58f80294fbdb0d081a4a00eb6bb06ad15b0`. The
  published 2.0.0 sdist matches this commit, and a wheel rebuilt from that
  sdist has the same contents as the published wheel.
- Read the Docs moved `stable` to `a79dc58`.

The remaining dashboard actions require Read the Docs project admin access:

1. In **Versions**, activate `v2.0.0` and `v1.0.2`, so each release has its
   own hosted documentation; the README and the compatibility page link to
   `v1.0.2` for 1.x users.
2. In **Settings → Default version**, choose `stable`, so the site root and
   the PyPI `Documentation` URL open the newest release rather than `main`.
   The public project API still reported `latest` as the default after the
   2.0.0 release.
3. Confirm notifications remain enabled for `latest` and non-stable versions,
   so pages built from `main` are marked as development documentation.

For later releases, step 9 of the checklist activates the new tag; `stable`
then follows it.