"""Verify built distributions against the source manifest without extracting archives.

Every expected metadata value is derived from ``pyproject.toml``; nothing is
duplicated here, so a manifest change cannot silently diverge from the check.
"""

from __future__ import annotations

import argparse
import json
import tarfile
import tomllib
from email import policy
from email.message import Message
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr
from pathlib import Path, PurePosixPath
from typing import Any
from zipfile import ZipFile

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[1]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def expected_authors(project: dict[str, Any]) -> tuple[list[tuple[str, str]], list[str]]:
    """Return PEP 621 authors as ``Author-email`` pairs and name-only ``Author`` values."""
    authors = project.get("authors")
    if not isinstance(authors, list) or not authors:
        raise ValueError("pyproject.toml declares no authors")
    addresses: list[tuple[str, str]] = []
    names: list[str] = []
    for author in authors:
        require(isinstance(author, dict) and set(author) <= {"name", "email"}, "malformed author")
        name, email = author.get("name"), author.get("email")
        values = (name, email)
        require(
            (name or email) is not None
            and all(item is None or (isinstance(item, str) and item.strip()) for item in values),
            "malformed author",
        )
        if email is None:
            names.append(str(name))
            continue
        require("@" in email and parseaddr(email)[1] == email, "malformed author email")
        addresses.append((name or "", email))
    return addresses, names


def check_metadata(metadata: Message, project: dict[str, Any]) -> None:
    """Compare wheel core metadata with the ``[project]`` table it was built from."""
    require(metadata["Name"] == project["name"], "distribution name mismatch")
    require(metadata["Version"] == project["version"], "version mismatch")
    require(metadata["Summary"] == project["description"], "summary mismatch")
    require(metadata["Requires-Python"] == project["requires-python"], "Python range mismatch")
    addresses, names = expected_authors(project)
    require(
        getaddresses([str(value) for value in metadata.get_all("Author-email", [])]) == addresses,
        "author email mismatch",
    )
    author = str(metadata["Author"] or "")
    require(all(name in author for name in names), "author name mismatch")
    require(metadata["License-Expression"] == project["license"], "license mismatch")
    require(
        sorted(metadata.get_all("License-File", [])) == sorted(project["license-files"]),
        "license file mismatch",
    )
    keywords = str(metadata["Keywords"] or "")
    require(
        [value for value in keywords.split(",") if value] == project.get("keywords", []),
        "keywords mismatch",
    )
    require(
        metadata.get_all("Classifier", []) == project.get("classifiers", []),
        "classifier mismatch",
    )
    urls = dict(str(url).split(", ", 1) for url in metadata.get_all("Project-URL", []))
    require(urls == project["urls"], "project URL mismatch")
    extras = project.get("optional-dependencies", {})
    require(set(metadata.get_all("Provides-Extra", [])) == set(extras), "extras mismatch")
    expected = {Requirement(dependency) for dependency in project["dependencies"]}
    for extra, dependencies in extras.items():
        expected.update(
            Requirement(f'{dependency}; extra == "{extra}"') for dependency in dependencies
        )
    require(
        {Requirement(str(value)) for value in metadata.get_all("Requires-Dist", [])} == expected,
        "core or optional dependency boundary mismatch",
    )


def check(dist: Path, root: Path = ROOT) -> list[str]:
    manifest = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    project = manifest["project"]
    stem = f"{project['name'].replace('-', '_')}-{project['version']}"
    package = project["name"].replace("-", "_")
    with ZipFile(dist / f"{stem}-py3-none-any.whl") as wheel:
        names = set(wheel.namelist())
        metadata = BytesParser(policy=policy.default).parsebytes(
            wheel.read(f"{stem}.dist-info/METADATA")
        )
    check_metadata(metadata, project)
    require(f"{package}/py.typed" in names, "missing typing marker")
    require(
        all(f"{stem}.dist-info/licenses/{path}" in names for path in project["license-files"]),
        "missing wheel license",
    )
    require(
        all(name.startswith((f"{package}/", f"{stem}.dist-info/")) for name in names),
        "non-runtime files in wheel",
    )
    with tarfile.open(dist / f"{stem}.tar.gz", "r:gz") as source:
        archived = {
            str(PurePosixPath(member.name).relative_to(stem))
            for member in source.getmembers()
            if member.isfile()
        }
    expected_files = {"pyproject.toml", project["readme"], *project["license-files"]}
    expected_files.update(
        path.relative_to(root).as_posix()
        for pattern in manifest["tool"]["uv"]["build-backend"]["source-include"]
        for path in root.glob(pattern)
        if path.is_file()
    )
    expected_files.update(
        path.relative_to(root).as_posix()
        for path in (root / "src").rglob("*")
        if path.is_file() and (path.suffix == ".py" or path.name == "py.typed")
    )
    require(expected_files <= archived, "source archive omits manifest files")
    forbidden = {
        ".git",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        "models",
        ".env",
    }
    require(
        not any(
            forbidden.intersection(PurePosixPath(name).parts)
            or PurePosixPath(name).suffix in {".pyc", ".pyo", ".safetensors", ".bin"}
            for name in names | archived
        ),
        "incidental environment, cache, or model files in distribution",
    )
    return [
        "metadata_and_extras",
        "typed_runtime_only_wheel",
        "complete_source_archive",
        "license_and_incidental_file_exclusion",
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    try:
        report: dict[str, object] = {"ok": True, "checks": check(args.dist)}
    except ValueError as exc:
        report = {"ok": False, "error_type": "ValueError", "error": str(exc)}
    except Exception as exc:
        report = {"ok": False, "error_type": type(exc).__name__}
    print(json.dumps(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
