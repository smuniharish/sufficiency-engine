# Dependency audit

Direct dependencies declared in `pyproject.toml` were checked against PyPI and
the upstream project metadata on **2026-12-01**. The lockfile was refreshed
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

Most recent local run: on 2026-12-02 (`uv 0.13.6`), all 156 locked third-party
packages were checked (`uv.lock` SHA-256
`067d2592b025c3777d5a45036f3cbb4b3ff727d77ae58b3f243ddd8f5e945463`), and the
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
| [`uv-build`](https://pypi.org/project/uv-build/) | Build backend | 0.13.9 | 0.13.10 | 0.13.10 | Raise the minimum to the latest compatible stable release. |
| [`agxai`](https://pypi.org/project/agxai/) | Core provenance | 1.0.3 | 2.0.1 | 2.0.1 | Upgrade to the 2.0.1 run-startup and terminal-persistence fixes; retain the 2.0 public APIs. |
| [`pydantic`](https://pypi.org/project/pydantic/) | Core models | 2.14.3 | 2.14.4 | 2.14.4 | Upgrade within `<3`. |
| [`rapidfuzz`](https://pypi.org/project/rapidfuzz/) | Core matching | 3.14.6 | 3.14.6 | 3.14.6 | Already current within `<4`. |
| [`langgraph`](https://pypi.org/project/langgraph/) | Optional integration and dev | 1.2.22 | 1.2.24 | 1.2.24 | Raise the supported minimum to the current compatible release. |
| [`opentelemetry-api`](https://pypi.org/project/opentelemetry-api/) | Optional observability | 1.45.2 | 1.45.3 | 1.45.3 | Upgrade within `<2`. |

## Optional examples and integrations

| Distribution | Role | Before | Latest stable on PyPI | Selected | Decision |
| --- | --- | ---: | ---: | ---: | --- |
| [`FlagEmbedding`](https://pypi.org/project/FlagEmbedding/) | Local BGE example | 1.4.2 | 1.4.2 | 1.4.2 | Already current; PyPI does not specify `Requires-Python`, so this optional model stack is not part of the core Python support claim. |
| [`langgraph-checkpoint-postgres`](https://pypi.org/project/langgraph-checkpoint-postgres/) | PostgreSQL integration checks | 3.2.1 | 3.2.1 | 3.2.1 | Already current within `<4`. |
| [`opentelemetry-exporter-otlp-proto-http`](https://pypi.org/project/opentelemetry-exporter-otlp-proto-http/) | Local observability integration | 1.45.2 | 1.45.3 | 1.45.3 | Upgrade within `<2`. |
| [`opentelemetry-exporter-prometheus`](https://pypi.org/project/opentelemetry-exporter-prometheus/) | Local Prometheus example | 0.66b2 | No stable release | 0.66b3 | Retained as an optional OpenTelemetry beta; PyPI classifies the exporter as Beta. |
| [`prometheus-client`](https://pypi.org/project/prometheus-client/) | Local Prometheus example | 0.26.0 | 0.26.0 | 0.26.0 | Already current. |
| [`psycopg`](https://pypi.org/project/psycopg/) | PostgreSQL recovery checks | 3.3.9 | 3.3.9 | 3.3.9 | Already current within `<4`. |
| [`openai`](https://pypi.org/project/openai/) | Optional live examples | 2.54.0 | 3.61.0 | 3.61.0 | Upgrade the optional live client and migrate its custom transport to HTTPX2. |
| [`httpx2`](https://pypi.org/project/httpx2/) | Optional live TLS transport | transitive | 2.17.0 | 2.17.0 | Declare the transport directly because the live adapter imports it. |
| [`truststore`](https://pypi.org/project/truststore/) | Optional TLS example | 0.10.5 | 0.10.5 | 0.10.5 | Already current within `<1`. |

## Documentation and development dependencies

| Distribution | Role | Before | Latest stable on PyPI | Selected | Decision |
| --- | --- | ---: | ---: | ---: | --- |
| [`griffe-pydantic`](https://pypi.org/project/griffe-pydantic/) | API docs | 1.3.2 | 1.3.2 | 1.3.2 | Already current within `<2`. |
| [`mkdocstrings-python`](https://pypi.org/project/mkdocstrings-python/) | API docs | 2.0.11 | 2.0.11 | 2.0.11 | Raise the supported minimum to the current compatible release. |
| [`zensical`](https://pypi.org/project/zensical/) | Documentation site | 0.1.2 | 0.1.4 | 0.1.4 | Upgrade within `<0.2`. |
| [`hypothesis`](https://pypi.org/project/hypothesis/) | Property tests | 6.170.15 | 6.170.27 | 6.170.27 | Upgrade. |
| [`langchain-core`](https://pypi.org/project/langchain-core/) | Integration tests | 1.8.2 | 1.8.5 | 1.8.5 | Upgrade the test-only dependency. |
| [`opentelemetry-sdk`](https://pypi.org/project/opentelemetry-sdk/) | Observability checks | 1.45.2 | 1.45.3 | 1.45.3 | Upgrade within `<2`. |
| [`packaging`](https://pypi.org/project/packaging/) | Distribution checks | 26.3 | 26.4 | 26.4 | Upgrade. |
| [`pyrefly`](https://pypi.org/project/pyrefly/) | Type checking | 1.4.1 | 1.5.1 | 1.5.1 | Upgrade. |
| [`pytest`](https://pypi.org/project/pytest/) | Test runner | 9.2.0 | 9.2.0 | 9.2.0 | Already current. |
| [`pytest-asyncio`](https://pypi.org/project/pytest-asyncio/) | Async tests | 1.5.0 | 1.5.0 | 1.5.0 | Already current. |
| [`pytest-cov`](https://pypi.org/project/pytest-cov/) | Coverage checks | 7.1.0 | 7.1.0 | 7.1.0 | Already current. |
| [`ruff`](https://pypi.org/project/ruff/) | Lint and format | 0.17.5 | 0.17.6 | 0.17.6 | Upgrade. |
| [`skills-ref`](https://pypi.org/project/skills-ref/) | Skill validation | 0.1.1 | 0.1.1 | 0.1.1 | Already current within `<1`. |

## Maintenance and compatibility notes

- PyPI reports stable releases for all direct packages except the Prometheus
  exporter, which remains a beta release in the OpenTelemetry project. Its
  dependency is confined to the optional local-integration group.
- AGXAI 2.0 changes runtime recording to generated IDs and typed inputs. The
  adapter uses public canonical models and idempotent store/plugin writes to
  retain stable outbox IDs; see [Provenance](../guide/concepts/provenance.md).
- AGXAI 2.0.1 marks failed run startups as failed and persists a terminal
  execution before finalizing run state. Its published changelog contains no
  public API changes from 2.0.0.
- The PostgreSQL recovery job loads `PostgresProvenanceStore` from AGXAI's
  `examples/postgres_store.py`, which is not part of the AGXAI distribution. CI
  and `scripts/run_postgres_recovery.py` pin AGXAI commit
  `da417896763e47adc78a41ed0bb1f51ebee0db47`, whose source tree matches the
  published `agxai-2.0.1` sdist. The previous pin, `1cf60e96`, was 13 commits
  older and declared AGXAI 1.0.2; between the two, only the example's `main()`
  changed, to the 2.0 typed inputs. The store class is unchanged. A test keeps
  both pins identical, and the fixture fails if the example stops exporting a
  `ProvenanceStore` subclass.
- The reviewed PyPI metadata and project release histories show recent
  maintenance for the declared dependencies. Release recency is evidence of
  publication activity, not a guarantee of support or security.
- The optional BGE example depends on a large model/runtime stack. `FlagEmbedding`
  has no PyPI `Requires-Python` metadata; verify PyTorch and platform support
  separately before using that example on a particular Python version.
- On Linux with Python 3.15, the locked LangGraph/development stack includes
  `zstandard` 0.25.0, which has no CPython 3.15 Linux wheel. Installing that
  stack can require a C compiler and development headers to build it from source.
- The OpenAI 3 live adapter uses its HTTPX2 transport and system trust store.
- Core runtime compatibility remains Python 3.12+; none of the optional
  documentation, testing, live-model, or database groups is a core runtime
  dependency.
