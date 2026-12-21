"""Compare each processed document's raw original with the file at its authority URL.

A scheduled CI job runs this to notice when an institution republishes a document
we have transcribed. Documents whose authority URL is known not to serve the same
file (an index page, a sign-in redirect, a removed upload) are listed with a reason
in ``source-freshness-exceptions.toml``; an exception that no longer applies is
reported so the list stays honest.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

import httpx2

from tools import document_metadata

Status = Literal["unchanged", "changed", "not_a_file", "unreachable"]
STATUSES: Final[frozenset[str]] = frozenset(
    {"unchanged", "changed", "not_a_file", "unreachable"}
)
MAX_BYTES: Final = 64 * 1024 * 1024
_TIMEOUT_SECONDS: Final = 60.0
_USER_AGENT: Final = "finki-hub-documents source freshness check"
_ROOT: Final = Path(__file__).resolve().parents[1]
DEFAULT_EXCEPTIONS: Final = _ROOT / "source-freshness-exceptions.toml"


@dataclass(frozen=True, slots=True)
class Fetched:
    body: bytes
    content_type: str


class FetchError(RuntimeError):
    pass


Fetcher = Callable[[str], Fetched]


@dataclass(frozen=True, slots=True)
class SourceCheck:
    document: str
    url: str
    raw: str
    status: Status
    detail: str = ""


@dataclass(frozen=True, slots=True)
class KnownException:
    status: Status
    reason: str
    # Access differs between networks (e.g. bot protection on CI runners), so an
    # unchanged result is also accepted instead of reported as a stale exception.
    intermittent: bool = False


def fetch_url(url: str) -> Fetched:
    """Download ``url`` (following redirects) with a size limit."""
    headers = {"User-Agent": _USER_AGENT}
    try:
        with (
            httpx2.Client(
                follow_redirects=True, timeout=_TIMEOUT_SECONDS, headers=headers
            ) as client,
            client.stream("GET", url) as response,
        ):
            if response.status_code != 200:
                raise FetchError(f"HTTP {response.status_code}")
            chunks: list[bytes] = []
            received = 0
            for chunk in response.iter_bytes():
                received += len(chunk)
                if received > MAX_BYTES:
                    raise FetchError("response exceeds byte limit")
                chunks.append(chunk)
            content_type = response.headers.get("content-type", "")
            return Fetched(b"".join(chunks), content_type.split(";")[0].strip())
    except httpx2.HTTPError as error:
        raise FetchError(type(error).__name__) from error


def _is_html(fetched: Fetched) -> bool:
    if fetched.content_type.casefold() in {"text/html", "application/xhtml+xml"}:
        return True
    start = fetched.body[:512].lstrip().lower()
    return start.startswith((b"<!doctype html", b"<html"))


def check_document(path: Path, raw_directory: Path, fetch: Fetcher) -> SourceCheck:
    content = path.read_text(encoding="utf-8")
    fields = document_metadata.header_fields(content, path.name)
    url = fields["authority_url"]
    raw = fields["source"]
    document = path.stem
    raw_path = raw_directory / raw
    try:
        fetched = fetch(url)
    except FetchError as error:
        return SourceCheck(document, url, raw, "unreachable", str(error))
    expected = hashlib.sha256(raw_path.read_bytes()).hexdigest()
    actual = hashlib.sha256(fetched.body).hexdigest()
    if actual == expected:
        return SourceCheck(document, url, raw, "unchanged")
    if raw_path.suffix.casefold() not in {".html", ".htm"} and _is_html(fetched):
        return SourceCheck(
            document, url, raw, "not_a_file", f"served {fetched.content_type}"
        )
    return SourceCheck(
        document, url, raw, "changed", f"sha256 {expected[:12]} -> {actual[:12]}"
    )


def check_corpus(repo_root: Path, fetch: Fetcher) -> tuple[SourceCheck, ...]:
    processed = repo_root / "processed"
    raw_directory = repo_root / "raw"
    return tuple(
        check_document(path, raw_directory, fetch)
        for path in sorted(processed.glob("*.md"))
    )


def load_exceptions(path: Path) -> dict[str, KnownException]:
    if not path.is_file():
        return {}
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    entries = data.get("exception", [])
    if not isinstance(entries, list):
        raise TypeError(f"{path.name}: [[exception]] must be an array of tables")
    exceptions: dict[str, KnownException] = {}
    for entry in entries:
        document, known = _parse_exception(entry, path.name)
        if document in exceptions:
            raise ValueError(f"{path.name}: duplicate exception for {document}")
        exceptions[document] = known
    return exceptions


def _parse_exception(entry: object, filename: str) -> tuple[str, KnownException]:
    if not isinstance(entry, dict):
        raise TypeError(f"{filename}: each exception must be a table")
    document = entry.get("document")
    status = entry.get("status")
    reason = entry.get("reason")
    intermittent = entry.get("intermittent", False)
    if not isinstance(document, str) or not document:
        raise ValueError(f"{filename}: exception without a document")
    if status not in STATUSES or status == "unchanged":
        raise ValueError(f"{filename}: {document}: invalid status {status!r}")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError(f"{filename}: {document}: an exception needs a reason")
    if not isinstance(intermittent, bool):
        raise TypeError(f"{filename}: {document}: intermittent must be true or false")
    return document, KnownException(status, reason.strip(), intermittent)


def problems(
    checks: Sequence[SourceCheck], exceptions: dict[str, KnownException]
) -> list[str]:
    """Return human-readable problems; an empty list means everything is as expected."""
    found: list[str] = []
    documents = {check.document for check in checks}
    for check in checks:
        known = exceptions.get(check.document)
        if check.status == "unchanged":
            if known is not None and not known.intermittent:
                found.append(
                    f"{check.document}: listed as {known.status} but the authority URL "
                    "now serves the raw file; remove the exception"
                )
            continue
        if known is not None and known.status == check.status:
            continue
        detail = f" ({check.detail})" if check.detail else ""
        found.append(f"{check.document}: {check.status}{detail} <{check.url}>")
    found.extend(
        f"{document}: exception for a document that does not exist"
        for document in sorted(exceptions.keys() - documents)
    )
    return found


def main(
    argv: Sequence[str] | None = None,
    *,
    fetch: Fetcher = fetch_url,
    repo_root: Path = _ROOT,
    exceptions_path: Path = DEFAULT_EXCEPTIONS,
) -> int:
    parser = argparse.ArgumentParser(
        description="Check raw originals against authority URLs"
    )
    parser.parse_args(argv)
    exceptions = load_exceptions(exceptions_path)
    checks = check_corpus(repo_root, fetch)
    for check in checks:
        known = exceptions.get(check.document)
        note = (
            f" [known: {known.reason}]" if known and check.status != "unchanged" else ""
        )
        print(f"{check.status:<11} {check.document}{note}")
    found = problems(checks, exceptions)
    if found:
        print("\nSource freshness problems:", file=sys.stderr)
        for problem in found:
            print(f"- {problem}", file=sys.stderr)
        return 1
    print(f"\nOK {len(checks)} documents checked")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
