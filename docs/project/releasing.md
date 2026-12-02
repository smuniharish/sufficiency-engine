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

The repository's `.readthedocs.yaml` only defines how a revision is built. Version
activation and the default version are dashboard settings, and the repository
cannot verify them. On 2026-12-02 the project's public Read the Docs API
reported a single active version, `latest` (branch `main`), as the default; no
`stable` version existed. So the 1.0.2 PyPI page, whose links all point to
`latest`, opens the 2.x documentation.

Do these steps once, in order. They need repository push access and the Read
the Docs project's admin rights:

1. Tag the commit that matches the published 1.0.2 sdist and push the tag:

    ```bash
    git tag v1.0.2 790bb1ad63256c53312a32a9e1cd627dee323694
    git push origin v1.0.2
    ```

2. In **Versions**, activate `v1.0.2`, wait for it to build, and confirm that
   `stable` now resolves to it.
3. In **Settings → Default version**, choose `stable`, so that the site root opens
   the newest published release, not the development branch.
4. In **Settings → Addons → Notifications**, keep notifications enabled for
   `latest` and for non-stable versions, so pages built from `main` are marked
   as a development version.
5. After publishing 2.0.0, tag and activate `v2.0.0`, then confirm that `stable`
   moved to it and that `v1.0.2` remains active for 1.x users.