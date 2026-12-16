# Dependency audit

Direct dependencies declared in `pyproject.toml` were checked against PyPI and
the upstream project metadata on **2026-12-16**. The lockfile was refreshed
after the audit. Versions below describe direct dependencies only; `uv.lock`
records their resolved transitive dependencies.

All packages with a stable release were selected at the latest stable version
allowed by the existing compatibility bounds, except where noted. PyPI project
pages link to each distribution's metadata and source repository.

## Advisory and license snapshot

`scripts/audit_dependencies.py` makes the advisory check reproducible. It runs
`uv audit` against `uv.lock`, covering every locked third-party package
(transitive dependencies included) in all extras and dependency groups, and
queries the [OSV](https://osv.dev/) API for the `PyPI` ecosystem with the exact
locked versions. The CI quality job runs it on every push.

```bash
uv run python scripts/audit_dependencies.py --output dependency-audit.json
```

The JSON record lists the scan timestamp, the SHA-256 of `uv.lock`, the scanner
and its version, the advisory service, the number of packages scanned, the
vulnerabilities and adverse statuses found, and one status:

| Status | Exit code | Meaning |
| --- | ---: | --- |
| `no_known_advisories` | 0 | Every locked package was checked; OSV has no matching advisory. |
| `vulnerabilities_found` / `adverse_statuses_found` | 1 | At least one finding is listed in `findings`, or uv reported a package as deprecated or quarantined. |
| `incomplete` | 2 | The evidence does not cover every locked package, or the scanner output is malformed. |
| `unavailable` | 3 | uv or the OSV service could not be reached; `vulnerabilities` is `null`. |

A failed or incomplete scan is never reported as zero findings. `uv audit`
follows OSV pagination, but it reports a clean result when OSV returns fewer
results than queries, so the script also runs one strict OSV `querybatch` sweep
over the same packages. The scan counts as complete only if every query
receives a result and both sources agree on the advisories. `uv audit` and its
JSON output are preview features in uv 0.13; a schema change makes the scan
`incomplete`. Behind a TLS-inspecting proxy, set `UV_SYSTEM_CERTS=1` for uv.

Most recent local run: on 2026-12-16 (`uv 0.13.6`), all 158 locked third-party
packages were checked (`uv.lock` SHA-256
`ef0e36326f7db0c3002b79cf50aa537c2cbfe999a4e1c3e06ecd32ed669b3bb5`), and the
status was `no_known_advisories`. This is a point-in-time database check, not
a guarantee that the dependencies are vulnerability-free: OSV only knows about
advisories that have been published and correctly attributed to package
versions.

Core runtime dependency metadata identifies Apache-2.0, MIT, and PSF-2.0
licenses. Optional and development dependencies have additional obligations:
the LangGraph stack includes MPL-2.0 components, the PostgreSQL integration
group includes LGPL-3.0-only packages, and the optional BGE group can resolve
NVIDIA proprietary components or packages with incomplete license metadata.
Review the applicable licenses and redistribution terms for the dependencies
and platform actually used; this metadata review is not legal advice.

## Build and runtime dependencies

| Distribution | Role | Before | Latest stable on PyPI | Selected | Decision |
| --- | --- | ---: | ---: | ---: | --- |
| [`uv-build`](https://pypi.org/project/uv-build/) | Build backend | 0.13.10 | 0.13.16 | 0.13.16 | Raise the minimum within `<0.14`. |
| [`agxai`](https://pypi.org/project/agxai/) | Core provenance | 2.0.1 | 2.0.2 | 2.0.2 | Upgrade and migrate to its single-request public API; see the notes below. |
| [`pydantic`](https://pypi.org/project/pydantic/) | Core models | 2.14.4 | 2.14.4 | 2.14.4 | Already current within `<3`. |
| [`rapidfuzz`](https://pypi.org/project/rapidfuzz/) | Core matching | 3.14.6 | 3.14.7 | 3.14.7 | Upgrade within `<4`. |
| [`langgraph`](https://pypi.org/project/langgraph/) | Optional integration and dev | 1.2.24 | 1.3.3 | 1.3.3 | Raise the supported minimum within `<2`. |
| [`opentelemetry-api`](https://pypi.org/project/opentelemetry-api/) | Optional observability | 1.45.3 | 1.46.1 | 1.46.1 | Upgrade within `<2`. |

## Optional examples and integrations

| Distribution | Role | Before | Latest stable on PyPI | Selected | Decision |
| --- | --- | ---: | ---: | ---: | --- |
| [`FlagEmbedding`](https://pypi.org/project/FlagEmbedding/) | Local BGE example | 1.4.2 | 1.4.2 | 1.4.2 | Already current; PyPI does not specify `Requires-Python`, so this optional model stack is not part of the core Python support claim. |
| [`langgraph-checkpoint-postgres`](https://pypi.org/project/langgraph-checkpoint-postgres/) | PostgreSQL integration checks | 3.2.1 | 3.3.0 | 3.3.0 | Upgrade within `<4`. |
| [`opentelemetry-exporter-otlp-proto-http`](https://pypi.org/project/opentelemetry-exporter-otlp-proto-http/) | Local observability integration | 1.45.3 | 1.46.1 | 1.46.1 | Upgrade within `<2`. |
| [`opentelemetry-exporter-prometheus`](https://pypi.org/project/opentelemetry-exporter-prometheus/) | Local Prometheus example | 0.66b3 | No stable release | 0.67b1 | Upgrade to the beta paired with OpenTelemetry 1.46.1; PyPI classifies the exporter as Beta. |
| [`prometheus-client`](https://pypi.org/project/prometheus-client/) | Local Prometheus example | 0.26.0 | 0.27.0 | 0.27.0 | Upgrade. |
| [`psycopg`](https://pypi.org/project/psycopg/) | PostgreSQL recovery checks | 3.3.9 | 3.3.10 | 3.3.10 | Upgrade within `<4`. |
| [`openai`](https://pypi.org/project/openai/) | Optional live examples | 3.61.0 | 3.70.0 | 3.70.0 | Upgrade within `<4`. |
| [`httpx2`](https://pypi.org/project/httpx2/) | Optional live TLS transport | 2.17.0 | 2.18.1 | 2.18.1 | Upgrade within `<3`. |
| [`truststore`](https://pypi.org/project/truststore/) | Optional TLS example | 0.10.5 | 0.10.5 | 0.10.5 | Already current within `<1`. |

## Documentation and development dependencies

| Distribution | Role | Before | Latest stable on PyPI | Selected | Decision |
| --- | --- | ---: | ---: | ---: | --- |
| [`griffe-pydantic`](https://pypi.org/project/griffe-pydantic/) | API docs | 1.3.2 | 1.3.2 | 1.3.2 | Already current within `<2`. |
| [`mkdocstrings-python`](https://pypi.org/project/mkdocstrings-python/) | API docs | 2.0.11 | 2.0.11 | 2.0.11 | Already current within `<3`. |
| [`zensical`](https://pypi.org/project/zensical/) | Documentation site | 0.1.4 | 0.1.6 | 0.1.6 | Upgrade within `<0.2`. |
| [`hypothesis`](https://pypi.org/project/hypothesis/) | Property tests | 6.170.27 | 6.176.1 | 6.176.1 | Upgrade. |
| [`langchain-core`](https://pypi.org/project/langchain-core/) | Integration tests | 1.8.5 | 1.9.5 | 1.9.5 | Upgrade the test-only dependency. |
| [`opentelemetry-sdk`](https://pypi.org/project/opentelemetry-sdk/) | Observability checks | 1.45.3 | 1.46.1 | 1.46.1 | Upgrade within `<2`. |
| [`packaging`](https://pypi.org/project/packaging/) | Distribution checks | 26.4 | 26.4 | 26.4 | Already current. |
| [`pyrefly`](https://pypi.org/project/pyrefly/) | Type checking | 1.5.1 | 1.5.3 | 1.5.3 | Upgrade; 1.6.0 is only available as a development pre-release. |
| [`pytest`](https://pypi.org/project/pytest/) | Test runner | 9.2.0 | 9.2.0 | 9.2.0 | Already current. |
| [`pytest-asyncio`](https://pypi.org/project/pytest-asyncio/) | Async tests | 1.5.0 | 1.5.0 | 1.5.0 | Already current; 2.0.0 is only available as an alpha. |
| [`pytest-cov`](https://pypi.org/project/pytest-cov/) | Coverage checks | 7.1.0 | 7.1.0 | 7.1.0 | Already current. |
| [`ruff`](https://pypi.org/project/ruff/) | Lint and format | 0.17.6 | 0.17.7 | 0.17.7 | Upgrade. |
| [`skills-ref`](https://pypi.org/project/skills-ref/) | Skill validation | 0.1.1 | 0.1.1 | 0.1.1 | Already current within `<1`. |

## Maintenance and compatibility notes

- PyPI reports stable releases for all direct packages except the Prometheus
  exporter, which remains a beta release in the OpenTelemetry project. Its
  dependency is confined to the optional local-integration group.
- AGXAI 2.0 changes runtime recording to generated IDs and typed inputs. The
  adapter uses public canonical models and idempotent store/plugin writes to
  retain stable outbox IDs; see [Provenance](../guide/concepts/provenance.md).
- AGXAI 2.0.2 changes every AGXAI-owned public operation to take one explicit
  request object, with no compatibility layer; its canonical `schema_version`
  and stored records are unchanged. The adapter now builds `XAIRuntime` from
  `XAIConfig` alone, adds the semantic archive with `runtime.plugins.add`, and
  registers the store with `runtime.register(store)`. `XAIPlugin.delete_run`
  returns the number of deleted artifacts, so `SemanticArchiveABC.delete_run`
  does too. Store reads take `RecordLookup` or `LineageQuery`.
- The PostgreSQL recovery job loads `PostgresProvenanceStore` from AGXAI's
  `examples/postgres_store.py`, which is not part of the AGXAI distribution. CI
  and `scripts/run_postgres_recovery.py` pin AGXAI commit
  `67ad07838dd320375c7101b6e5511876d8c63235` ("bump version to 2.0.2"), whose
  source tree matches the published `agxai-2.0.2` sdist apart from the
  generated `pyproject.toml`; the sdist was uploaded 17 seconds after that
  commit. The example store at that commit implements the 2.0.2 request-object
  methods. The previous pin, `da41789`, is no longer on AGXAI's default branch.
  A test keeps both pins identical, and the fixture fails if the example stops
  exporting a `ProvenanceStore` subclass.
- The reviewed PyPI metadata and project release histories show recent
  maintenance for the declared dependencies. Release recency is evidence of
  publication activity, not a guarantee of support or security.
- The optional BGE example depends on a large model/runtime stack. `FlagEmbedding`
  has no PyPI `Requires-Python` metadata; verify PyTorch and platform support
  separately before using that example on a particular Python version.
- The OpenAI 3 live adapter uses its HTTPX2 transport and system trust store.
- Core runtime compatibility remains Python 3.12+; none of the optional
  documentation, testing, live-model, or database groups is a core runtime
  dependency.
