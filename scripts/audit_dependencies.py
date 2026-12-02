"""Audit every locked third-party package against OSV and record reproducible evidence.

``uv audit`` is the scanner: it reads ``uv.lock`` (all extras and dependency groups),
queries the OSV API with paginated ``querybatch`` requests and resolves advisory
details. Because ``uv audit`` reports a clean result when OSV returns fewer results
than queries, this script cross-checks the same locked set with one strict OSV
``querybatch`` sweep and reports the scan as incomplete unless both agree.

Exit codes: 0 no known matching advisories, 1 vulnerabilities or adverse statuses
found, 2 scan incomplete, 3 scanner or advisory service unavailable. A failed or
incomplete scan is never reported as a zero-finding result.

Usage::

    uv run --no-sync python scripts/audit_dependencies.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tomllib
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OSV_URL = "https://api.osv.dev"
PYPI = "https://pypi.org/simple"
BATCH = 1000
MAX_PAGES = 100
EXIT = {
    "no_known_advisories": 0,
    "vulnerabilities_found": 1,
    "adverse_statuses_found": 1,
    "incomplete": 2,
    "unavailable": 3,
}


class Incomplete(Exception):
    """The scan ran but its evidence does not cover every locked package."""


class Unavailable(Exception):
    """The scanner or advisory service could not be used."""


def locked_packages(lock_text: str) -> list[tuple[str, str]]:
    """Return every third-party ``(name, version)`` pinned in ``uv.lock``."""
    try:
        packages = tomllib.loads(lock_text)["package"]
        result = []
        for package in packages:
            source = package["source"]
            if source.get("editable") == "." or source.get("virtual") == ".":
                continue
            if source.get("registry") != PYPI:
                raise Incomplete(f"{package['name']} is not a PyPI registry package")
            result.append((package["name"], package["version"]))
    except (tomllib.TOMLDecodeError, KeyError, TypeError, AttributeError) as exc:
        raise Incomplete("uv.lock is malformed") from exc
    if not result:
        raise Incomplete("uv.lock pins no third-party packages")
    return sorted(result)


def uv_audit(uv: str, osv_url: str, root: Path) -> dict[str, Any]:
    """Run ``uv audit`` and return its JSON report, distinguishing findings from failures."""
    try:
        completed = subprocess.run(
            [
                uv,
                "audit",
                "--locked",
                "--output-format",
                "json",
                "--preview-features",
                "audit-command,json-output",
                "--service-url",
                osv_url,
            ],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=600,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unavailable(f"uv audit could not run: {type(exc).__name__}") from exc
    if completed.returncode not in (0, 1):
        detail = completed.stderr.strip().splitlines()[-1:] or ["no diagnostic"]
        raise Unavailable(f"uv audit exited {completed.returncode}: {detail[0][:300]}")
    try:
        report = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise Incomplete("uv audit returned malformed JSON") from exc
    if not isinstance(report, dict):
        raise Incomplete("uv audit returned malformed JSON")
    return report


def uv_findings(
    report: dict[str, Any], packages: list[tuple[str, str]]
) -> tuple[list[dict[str, Any]], int]:
    """Validate a ``uv audit`` report against the locked set; return findings and adverse count."""
    try:
        summary = report["summary"]
        vulnerabilities = report["vulnerabilities"]
        adverse = report["adverse_statuses"]
        audited = summary["audited_packages"]
        counted = summary["vulnerabilities"]
        adverse_count = summary["adverse_statuses"]
        locked = set(packages)
        findings = [
            {
                "package": item["dependency"]["name"],
                "version": item["dependency"]["version"],
                "id": item["id"],
                "aliases": list(item.get("aliases") or []),
                "fix_versions": list(item.get("fix_versions") or []),
            }
            for item in vulnerabilities
        ]
    except (KeyError, TypeError) as exc:
        raise Incomplete("uv audit report does not match the expected schema") from exc
    if audited != len(packages):
        raise Incomplete(f"uv audit covered {audited} of {len(packages)} locked packages")
    if counted != len(findings) or not isinstance(adverse, list) or adverse_count != len(adverse):
        raise Incomplete("uv audit summary disagrees with its findings")
    if any(
        not isinstance(finding["id"], str) or (finding["package"], finding["version"]) not in locked
        for finding in findings
    ):
        raise Incomplete("uv audit reported a package that is not locked")
    return findings, adverse_count


def _post(url: str, payload: dict[str, Any]) -> Any:
    request = urllib.request.Request(
        f"{url.rstrip('/')}/v1/querybatch",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
            body = response.read()
    except urllib.error.HTTPError as exc:
        raise Unavailable(f"OSV returned HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise Unavailable(f"OSV request failed: {type(exc).__name__}") from exc
    try:
        return json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise Incomplete("OSV returned malformed JSON") from exc


def osv_matches(osv_url: str, packages: list[tuple[str, str]]) -> set[tuple[str, str]]:
    """Strictly query OSV for every locked package, following pagination tokens."""
    pending = [
        {"package": {"name": name, "ecosystem": "PyPI"}, "version": version}
        for name, version in packages
    ]
    matches: set[tuple[str, str]] = set()
    for _ in range(MAX_PAGES):
        if not pending:
            return matches
        batch, pending = pending[:BATCH], pending[BATCH:]
        results = _post(osv_url, {"queries": batch})
        results = results.get("results") if isinstance(results, dict) else None
        if not isinstance(results, list) or len(results) != len(batch):
            raise Incomplete("OSV returned a result count that does not match the queries")
        for query, result in zip(batch, results, strict=True):
            vulns = result.get("vulns", []) if isinstance(result, dict) else None
            token = result.get("next_page_token") if isinstance(result, dict) else None
            if not isinstance(vulns, list) or not all(
                isinstance(vuln, dict) and isinstance(vuln.get("id"), str) for vuln in vulns
            ):
                raise Incomplete("OSV returned a malformed result")
            matches.update((query["package"]["name"], vuln["id"]) for vuln in vulns)
            if token is not None:
                if not isinstance(token, str) or not token:
                    raise Incomplete("OSV returned a malformed page token")
                pending.append({**query, "page_token": token})
    raise Incomplete("OSV pagination did not finish")


def audit(root: Path = ROOT, osv_url: str = OSV_URL, uv: str | None = None) -> dict[str, Any]:
    lock = root / "uv.lock"
    record: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
        "lockfile": "uv.lock",
        "lockfile_sha256": None,
        "scanner": "uv audit",
        "scanner_version": None,
        "advisory_service": osv_url,
        "ecosystem": "PyPI",
        "packages_scanned": 0,
        "vulnerabilities": None,
        "adverse_statuses": None,
        "findings": [],
    }
    try:
        try:
            data = lock.read_bytes()
        except OSError as exc:
            raise Incomplete("uv.lock is unreadable") from exc
        record["lockfile_sha256"] = hashlib.sha256(data).hexdigest()
        packages = locked_packages(data.decode("utf-8", errors="strict"))
        executable = uv or os.environ.get("UV") or shutil.which("uv")
        if not executable:
            raise Unavailable("uv is not installed")
        try:
            version = subprocess.run(
                [executable, "--version"], capture_output=True, text=True, timeout=60, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Unavailable(f"uv could not run: {type(exc).__name__}") from exc
        record["scanner_version"] = version.stdout.strip() or None
        findings, adverse = uv_findings(uv_audit(executable, osv_url, root), packages)
        record["findings"] = findings
        expected = {(finding["package"], finding["id"]) for finding in findings}
        if osv_matches(osv_url, packages) != expected:
            raise Incomplete("uv audit and the OSV cross-check disagree")
        record |= {
            "packages_scanned": len(packages),
            "vulnerabilities": len(findings),
            "adverse_statuses": adverse,
            "status": (
                "vulnerabilities_found"
                if findings
                else "adverse_statuses_found"
                if adverse
                else "no_known_advisories"
            ),
        }
    except UnicodeDecodeError:
        record |= {"status": "incomplete", "error": "uv.lock is not valid UTF-8"}
    except Incomplete as exc:
        record |= {"status": "incomplete", "error": str(exc)}
    except Unavailable as exc:
        record |= {"status": "unavailable", "error": str(exc)}
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--osv-url", default=OSV_URL)
    parser.add_argument("--output", type=Path, help="Also write the JSON evidence to this file")
    args = parser.parse_args()
    record = audit(osv_url=args.osv_url)
    text = json.dumps(record, indent=2)
    if args.output:
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return EXIT[record["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
