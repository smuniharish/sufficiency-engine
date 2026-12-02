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
4. Run the full local checks:

    ```bash
    uv lock --check
    uv run ruff check .
    uv run ruff format --check .
    uv run pyrefly check
    uv run pytest
    uv run zensical build --strict
    node scripts/render-diagrams.mjs --check
    ```

5. Build the distributions, verify them against `pyproject.toml`, and audit
   the locked dependencies:

    ```bash
    uv build
    uv run python scripts/check_distribution.py
    uv run python scripts/audit_dependencies.py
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
version activation and the default version are dashboard settings. On
2026-12-02, tag `v1.0.2` was pushed to the commit matching the published 1.0.2
sdist (`790bb1ad63256c53312a32a9e1cd627dee323694`). Read the Docs activated it
as `stable`, and build 36318911 completed successfully. The public project API
still reports `latest` as the default, so the root URL continues to open the
development documentation until the default is changed.

The remaining dashboard action requires Read the Docs project admin access:

1. In **Settings → Default version**, choose `stable`, so the site root opens
   the latest stable release rather than the development branch.
2. Confirm notifications remain enabled for `latest` and non-stable versions,
   so pages built from `main` are marked as development documentation. This
   notification setting could not be verified through the public API.
3. After publishing 2.0.0, tag and activate `v2.0.0`, then confirm `stable`
   points to it and `v1.0.2` remains active for 1.x users. Do not tag 2.0.0
   before it is published.