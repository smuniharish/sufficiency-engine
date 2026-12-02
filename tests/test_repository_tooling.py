"""Regression tests for maintainer tooling: fixture pins, distribution metadata and audits."""

import json
import os
import re
import shutil
import sys
import threading
import tomllib
from collections.abc import Callable, Iterator
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import audit_dependencies  # noqa: E402
import check_distribution  # noqa: E402
import run_postgres_recovery  # noqa: E402

PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
LOCKED = audit_dependencies.locked_packages((ROOT / "uv.lock").read_text(encoding="utf-8"))


def test_agxai_fixture_pin_is_one_immutable_commit():
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    pins = re.findall(r"repository: smuniharish/agxai\s+ref: (\S+)", workflow)
    assert pins == [run_postgres_recovery.AGXAI_REF]
    assert re.fullmatch(r"[0-9a-f]{40}", run_postgres_recovery.AGXAI_REF)


def metadata(project: dict[str, Any], **override: list[str]) -> EmailMessage:
    """Render core metadata the way uv_build does for ``project``."""
    message = EmailMessage()
    headers: dict[str, list[str]] = {
        "Name": [project["name"]],
        "Version": [project["version"]],
        "Summary": [project["description"]],
        "Keywords": [",".join(project["keywords"])],
        "Author": [", ".join(author["name"] for author in project["authors"])],
        "Author-email": [
            ", ".join(
                f"{author['name']} <{author['email']}>"
                for author in project["authors"]
                if "email" in author
            )
        ],
        "License-Expression": [project["license"]],
        "License-File": project["license-files"],
        "Classifier": project["classifiers"],
        "Requires-Dist": [
            *project["dependencies"],
            *(
                f"{dependency} ; extra == '{extra}'"
                for extra, dependencies in project["optional-dependencies"].items()
                for dependency in dependencies
            ),
        ],
        "Requires-Python": [project["requires-python"]],
        "Project-URL": [f"{name}, {url}" for name, url in project["urls"].items()],
        "Provides-Extra": list(project["optional-dependencies"]),
    }
    for name, values in (headers | override).items():
        for value in values:
            message[name] = value
    return message


def test_distribution_metadata_is_derived_from_the_manifest():
    check_distribution.check_metadata(metadata(PROJECT), PROJECT)
    team = PROJECT | {
        "authors": [
            {"name": "Ada Example", "email": "ada@example.org"},
            {"name": "Grace Example", "email": "grace@example.org"},
            {"name": "Name Only"},
        ]
    }
    check_distribution.check_metadata(metadata(team), team)


@pytest.mark.parametrize(
    ("project", "override", "message"),
    [
        (PROJECT, {"Author-email": ["S MUNI HARISH <someone@example.org>"]}, "author email"),
        (PROJECT, {"Author-email": ["not an address"]}, "author email"),
        (PROJECT, {"Author-email": []}, "author email"),
        (PROJECT, {"License-Expression": ["MIT"]}, "license"),
        (PROJECT, {"Classifier": PROJECT["classifiers"][1:]}, "classifier"),
        (PROJECT, {"Project-URL": ["Homepage, https://example.org"]}, "project URL"),
        (PROJECT, {"Provides-Extra": ["langgraph"]}, "extras"),
        (PROJECT | {"authors": []}, {}, "no authors"),
        (PROJECT | {"authors": [{"name": "X", "email": "nope"}]}, {}, "malformed author email"),
        (PROJECT | {"authors": [{"email": ""}]}, {}, "malformed author"),
        (PROJECT | {"authors": ["S MUNI HARISH"]}, {}, "malformed author"),
        (
            PROJECT | {"authors": [{"name": "A", "email": "a@example.org"}, {"name": "B"}]},
            {"Author": ["A"], "Author-email": ["A <a@example.org>"]},
            "author name",
        ),
    ],
)
def test_distribution_metadata_rejects_divergence(project, override, message):
    rendered = metadata(PROJECT, **override)
    with pytest.raises(ValueError, match=message):
        check_distribution.check_metadata(rendered, project)


class FakeOSV(BaseHTTPRequestHandler):
    """Minimal OSV ``v1`` API whose ``querybatch`` responses a test can replace."""

    respond: Callable[[list[dict[str, Any]]], tuple[int, bytes]]
    advisory = {
        "id": "GHSA-test-0000-0000",
        "modified": "2026-01-01T00:00:00Z",
        "aliases": ["CVE-2026-0001"],
        "summary": "Test advisory",
        "affected": [
            {
                "package": {"ecosystem": "PyPI", "name": "rapidfuzz"},
                "ranges": [
                    {"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "99.0.0"}]}
                ],
            }
        ],
    }

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _reply(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        queries = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["queries"]
        self._reply(*type(self).respond(queries))

    def do_GET(self):
        self._reply(200, json.dumps(self.advisory).encode())


def results(queries, vulnerable=frozenset(), page=None):
    return 200, json.dumps(
        {
            "results": [
                {"vulns": [{"id": FakeOSV.advisory["id"], "modified": "2026-01-01T00:00:00Z"}]}
                if query["package"]["name"] in vulnerable
                else {"next_page_token": "next"}
                if query["package"]["name"] == page and "page_token" not in query
                else {}
                for query in queries
            ]
        }
    ).encode()


@pytest.fixture
def osv() -> Iterator[tuple[str, type[FakeOSV]]]:
    handler = type("Handler", (FakeOSV,), {"respond": staticmethod(results)})
    server = HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", handler
    finally:
        server.shutdown()
        server.server_close()


UV = os.environ.get("UV") or shutil.which("uv")
needs_uv = pytest.mark.skipif(UV is None, reason="uv is not installed")


@needs_uv
def test_dependency_audit_reports_findings_and_refuses_truncated_osv_results(osv):
    url, handler = osv
    handler.respond = staticmethod(lambda queries: results(queries, {"rapidfuzz"}))
    found = audit_dependencies.audit(osv_url=url)
    assert found["status"] == "vulnerabilities_found"
    assert found["packages_scanned"] == len(LOCKED) and found["vulnerabilities"] == 1
    assert found["findings"][0]["package"] == "rapidfuzz"
    assert found["findings"][0]["fix_versions"] == ["99.0.0"]
    assert re.fullmatch(r"[0-9a-f]{64}", found["lockfile_sha256"])
    assert found["scanner_version"].startswith("uv ")
    # uv audit itself reports this truncated response as a clean scan.
    handler.respond = staticmethod(lambda queries: (200, b'{"results": []}'))
    truncated = audit_dependencies.audit(osv_url=url)
    assert truncated["status"] == "incomplete" and truncated["vulnerabilities"] is None


@needs_uv
def test_dependency_audit_reports_unavailable_service(monkeypatch):
    monkeypatch.setenv("UV_HTTP_RETRIES", "0")
    record = audit_dependencies.audit(osv_url="http://127.0.0.1:9")
    assert record["status"] == "unavailable" and record["vulnerabilities"] is None
    assert audit_dependencies.EXIT[record["status"]] == 3


def test_osv_cross_check_follows_pages_and_rejects_bad_responses(osv):
    url, handler = osv
    handler.respond = staticmethod(lambda queries: results(queries, page="agxai"))
    assert audit_dependencies.osv_matches(url, LOCKED) == set()
    for response, error in [
        ((200, b"not json"), audit_dependencies.Incomplete),
        ((200, b'{"results": [{"vulns": "x"}]}'), audit_dependencies.Incomplete),
        ((429, b"{}"), audit_dependencies.Unavailable),
        ((503, b"{}"), audit_dependencies.Unavailable),
    ]:
        handler.respond = staticmethod(lambda queries, response=response: response)
        with pytest.raises(error):
            audit_dependencies.osv_matches(url, LOCKED[:1])
    handler.respond = staticmethod(
        lambda queries: (200, json.dumps({"results": [{"next_page_token": ""}]}).encode())
    )
    with pytest.raises(audit_dependencies.Incomplete, match="page token"):
        audit_dependencies.osv_matches(url, LOCKED[:1])


def test_dependency_audit_never_reports_clean_from_incomplete_evidence(monkeypatch, osv):
    url, handler = osv
    lock = '[[package]]\nname = "x"\nversion = "1"\nsource = { git = "https://example.org/x" }\n'
    for text in ("not toml [", "version = 1\n", lock):
        with pytest.raises(audit_dependencies.Incomplete):
            audit_dependencies.locked_packages(text)
    report = {
        "summary": {"audited_packages": len(LOCKED), "vulnerabilities": 0, "adverse_statuses": 0},
        "vulnerabilities": [],
        "adverse_statuses": [],
    }
    assert audit_dependencies.uv_findings(report, LOCKED) == ([], 0)
    for broken in (
        {},
        report | {"summary": report["summary"] | {"audited_packages": 1}},
        report | {"summary": report["summary"] | {"vulnerabilities": 1}},
        report
        | {
            "summary": report["summary"] | {"vulnerabilities": 1},
            "vulnerabilities": [{"dependency": {"name": "x", "version": "1"}, "id": "A"}],
        },
    ):
        with pytest.raises(audit_dependencies.Incomplete):
            audit_dependencies.uv_findings(broken, LOCKED)
    adverse = report | {
        "summary": report["summary"] | {"adverse_statuses": 1},
        "adverse_statuses": [{"name": "x"}],
    }
    monkeypatch.setattr(audit_dependencies, "uv_audit", lambda *args: adverse)
    record = audit_dependencies.audit(osv_url=url, uv=sys.executable)
    assert record["status"] == "adverse_statuses_found"
    handler.respond = staticmethod(lambda queries: results(queries, {"rapidfuzz"}))
    monkeypatch.setattr(audit_dependencies, "uv_audit", lambda *args: report)
    record = audit_dependencies.audit(osv_url=url, uv=sys.executable)
    assert record["status"] == "incomplete" and "disagree" in record["error"]
    record = audit_dependencies.audit(osv_url=url, uv=str(ROOT / "missing-uv"))
    assert record["status"] == "unavailable"
