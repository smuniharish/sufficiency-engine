# Security

Do not disclose exploitable vulnerabilities or sensitive data in a public
issue. Use the repository's private vulnerability-reporting feature if it is
enabled, and include reproduction steps without real credentials or user data.

Sufficiency Engine does not authenticate callers, execute tasks, or guarantee
that a model discovers every requirement. Applications must enforce access
control, protect task and answer data, and assess the suitability of model
providers and persistence implementations. See the
[security guide](docs/security.md) for trust boundaries.

Locked dependencies are checked against OSV with
`uv run python scripts/audit_dependencies.py` in CI and before each release.
The check reports an incomplete or unavailable scan as a failure, never as a
clean result. A clean result means OSV has no matching published advisory; it
does not mean the dependencies are free of vulnerabilities. See
[Dependency audit](docs/project/dependencies.md#advisory-and-license-snapshot).
