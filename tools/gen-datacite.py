#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Generate the DataCite metadata record for terok.

The record is assembled from three sources, in increasing precedence:

1. **pyproject.toml** -- name, description, license, keywords, URLs and
   authors (the facts the package already publishes to PyPI).
2. **git** -- the latest reachable release tag, its date, the date of the
   first commit and the date of ``HEAD``.
3. **tools/datacite-metadata.yml** -- hand-curated fields that have no
   machine-readable home elsewhere (ORCIDs, ROR affiliations, publisher,
   abstract, related identifiers, DOI once minted).  Any key set there
   replaces the derived value of the same name.

The merged document follows the DataCite Metadata Schema 4.5 JSON
representation and is written to ``datacite.json`` (the committed
artefact).  When the optional ``datacite`` package is installed the record
is validated against the schema; ``--xml`` additionally emits the legacy
XML serialisation, useful when registering a DOI by hand.

Usage::

    uv run --group metadata python tools/gen-datacite.py          # write datacite.json
    uv run --group metadata python tools/gen-datacite.py --check  # CI freshness
    uv run --group metadata python tools/gen-datacite.py --stdout # print JSON
    uv run --group metadata python tools/gen-datacite.py --xml    # also write datacite.xml

Typical use is ``make datacite`` (and ``make datacite-check``).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = REPO_ROOT / "pyproject.toml"
CURATED = REPO_ROOT / "tools" / "datacite-metadata.yml"
JSON_OUT = REPO_ROOT / "datacite.json"
XML_OUT = REPO_ROOT / "datacite.xml"

SCHEMA_VERSION = "http://datacite.org/schema/kernel-4"
SPDX_LICENSE_BASE = "https://spdx.org/licenses/"
SPDX_SCHEME_URI = "https://spdx.org/licenses/"
LICENSE_NAMES = {
    "Apache-2.0": "Apache License 2.0",
}


# ── Source readers ──────────────────────────────────────────────────────────


def _git(*args: str) -> str:
    """Run a git command in the repo root and return stripped stdout."""
    return subprocess.run(  # noqa: S603 - fixed argv; no shell
        ["git", *args],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _git_date(ref: str) -> str:
    """Return the ISO date (YYYY-MM-DD) of a commit-ish."""
    return _git("log", "-1", "--format=%cs", ref)


def read_pyproject() -> dict[str, Any]:
    """Return the ``[project]`` table of pyproject.toml."""
    with PYPROJECT.open("rb") as fp:
        return tomllib.load(fp)["project"]


def read_curated() -> dict[str, Any]:
    """Return the curated overrides, or an empty dict when the file is absent."""
    if not CURATED.exists():
        return {}
    yaml = YAML(typ="safe")
    data = yaml.load(CURATED.read_text(encoding="utf-8"))
    return dict(data or {})


def read_git(version_override: str | None) -> dict[str, str]:
    """Return release version and the dates DataCite cares about.

    ``version_override`` names the tag to describe; it falls back to the
    latest tag reachable from ``HEAD``.  The Issued date is the tag's commit
    date when the tag exists locally, otherwise today's ``HEAD`` date (an
    unpushed release being prepared).
    """
    tag = version_override or _git("describe", "--tags", "--abbrev=0")
    version = tag.removeprefix("v")
    issued = _git_date(tag) if _ref_exists(tag) else _git_date("HEAD")
    created = _git("log", "--reverse", "--format=%cs").splitlines()[0]
    updated = _git_date("HEAD")
    return {"version": version, "issued": issued, "created": created, "updated": updated}


def _ref_exists(ref: str) -> bool:
    """Return whether ``ref`` resolves to a commit."""
    result = subprocess.run(  # noqa: S603 - fixed argv; no shell
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


# ── Derivation ──────────────────────────────────────────────────────────────


def _person_from_author(author: dict[str, str]) -> dict[str, Any]:
    """Map a pyproject author table to a DataCite creator."""
    name = author.get("name", "").strip()
    parts = name.rsplit(" ", 1)
    creator: dict[str, Any] = {"name": name, "nameType": "Personal"}
    if len(parts) == 2:
        creator.update(
            {
                "name": f"{parts[1]}, {parts[0]}",
                "givenName": parts[0],
                "familyName": parts[1],
            }
        )
    return creator


def _rights_from_license(spdx_id: str) -> list[dict[str, str]]:
    """Build a rightsList entry from an SPDX identifier."""
    return [
        {
            "rights": LICENSE_NAMES.get(spdx_id, spdx_id),
            "rightsUri": f"{SPDX_LICENSE_BASE}{spdx_id}.html",
            "rightsIdentifier": spdx_id,
            "rightsIdentifierScheme": "SPDX",
            "schemeUri": SPDX_SCHEME_URI,
        }
    ]


def derive(project: dict[str, Any], git: dict[str, str]) -> dict[str, Any]:
    """Build the automatically derivable part of the record."""
    urls = project.get("urls", {})
    license_id = project.get("license", "")
    if isinstance(license_id, dict):
        license_id = license_id.get("text", "")

    record: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "types": {"resourceTypeGeneral": "Software"},
        "titles": [{"title": project["name"], "lang": "en"}],
        "creators": [_person_from_author(a) for a in project.get("authors", [])],
        "publisher": {"name": project["name"]},
        "publicationYear": git["issued"][:4],
        "version": git["version"],
        "language": "en",
        "dates": [
            {"date": git["created"], "dateType": "Created"},
            {"date": git["issued"], "dateType": "Issued", "dateInformation": f"v{git['version']}"},
            {"date": git["updated"], "dateType": "Updated"},
        ],
        "descriptions": [],
        "subjects": [{"subject": k} for k in project.get("keywords", [])],
        "formats": ["application/zip", "application/gzip", "text/x-python"],
    }
    if project.get("description"):
        record["descriptions"].append(
            {
                "description": project["description"],
                "descriptionType": "TechnicalInfo",
                "lang": "en",
            }
        )
    if license_id:
        record["rightsList"] = _rights_from_license(license_id)
    if repo := urls.get("Repository"):
        record["url"] = repo
        record.setdefault("relatedIdentifiers", []).append(
            {
                "relatedIdentifier": repo,
                "relatedIdentifierType": "URL",
                "relationType": "IsSupplementTo",
                "resourceTypeGeneral": "Software",
            }
        )
    return record


# ── Merge ───────────────────────────────────────────────────────────────────

# Keys whose curated value is appended to the derived list, not replacing it.
_APPEND_KEYS = {"subjects", "relatedIdentifiers"}


def _dedup_key(entry: dict[str, Any]) -> str:
    """Case-insensitive identity of a list entry (so ``podman`` == ``Podman``)."""
    return json.dumps(entry, sort_keys=True).casefold()


def merge(derived: dict[str, Any], curated: dict[str, Any]) -> dict[str, Any]:
    """Overlay curated fields on the derived record."""
    record = dict(derived)
    for key, value in curated.items():
        if value in ("", None, [], {}):
            continue
        if key == "abstract":
            record.setdefault("descriptions", []).insert(
                0,
                {
                    "description": " ".join(str(value).split()),
                    "descriptionType": "Abstract",
                    "lang": "en",
                },
            )
        elif key in _APPEND_KEYS:
            existing = record.get(key, [])
            seen = {_dedup_key(e) for e in existing}
            record[key] = existing + [v for v in value if _dedup_key(v) not in seen]
        else:
            record[key] = value
    return record


# ── Output / validation ─────────────────────────────────────────────────────


def _dumps(record: dict[str, Any]) -> str:
    """Serialise the record deterministically."""
    return json.dumps(record, indent=2, ensure_ascii=False, sort_keys=False) + "\n"


def validate_and_xml(record: dict[str, Any]) -> str | None:
    """Validate against DataCite 4.5 and return the XML, if the validator is installed."""
    try:
        from datacite import schema45
    except ImportError:
        print(
            "note: 'datacite' package not installed; skipping schema validation and XML output "
            "(install with: uv sync --group metadata)",
            file=sys.stderr,
        )
        return None
    errors = sorted(schema45.validator.iter_errors(record), key=lambda e: list(e.path))
    if errors:
        for err in errors:
            loc = "/".join(str(p) for p in err.path) or "<root>"
            print(f"schema error at {loc}: {err.message}", file=sys.stderr)
        raise SystemExit("DataCite record failed schema validation")
    return schema45.tostring(record)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if datacite.json on disk differs from what would be generated",
    )
    parser.add_argument("--stdout", action="store_true", help="print JSON instead of writing files")
    parser.add_argument(
        "--xml",
        action="store_true",
        help="also write datacite.xml (requires the 'datacite' package; not meant to be committed)",
    )
    parser.add_argument(
        "--version",
        metavar="TAG",
        help="release tag to describe (default: latest tag reachable from HEAD)",
    )
    args = parser.parse_args(argv)

    git = read_git(args.version)
    record = merge(derive(read_pyproject(), git), read_curated())
    xml = validate_and_xml(record)
    text = _dumps(record)

    if args.stdout:
        sys.stdout.write(text)
        return 0

    if args.check:
        current = JSON_OUT.read_text(encoding="utf-8") if JSON_OUT.exists() else ""
        # The Updated date moves with every commit; ignore it when checking.
        if _strip_updated(current) != _strip_updated(text):
            print("datacite.json is out of date; run `make datacite`", file=sys.stderr)
            return 1
        print("datacite.json is up to date")
        return 0

    JSON_OUT.write_text(text, encoding="utf-8")
    print(f"wrote {JSON_OUT.relative_to(REPO_ROOT)} (v{git['version']})")
    if args.xml:
        if xml is None:
            raise SystemExit("--xml needs the 'datacite' package (uv sync --group metadata)")
        XML_OUT.write_text(xml, encoding="utf-8")
        print(f"wrote {XML_OUT.relative_to(REPO_ROOT)}")
    return 0


def _strip_updated(text: str) -> str:
    """Drop the ``Updated`` date entry so freshness checks ignore HEAD drift."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return text
    data["dates"] = [d for d in data.get("dates", []) if d.get("dateType") != "Updated"]
    return _dumps(data)


if __name__ == "__main__":
    sys.exit(main())
