from __future__ import annotations

from pathlib import Path

import pytest

from tools import source_freshness
from tools.source_freshness import Fetched, FetchError, KnownException

_PDF = b"%PDF-1.7 original"


def _corpus(tmp_path: Path, documents: dict[str, str]) -> Path:
    (tmp_path / "processed").mkdir()
    (tmp_path / "raw").mkdir()
    for name, url in documents.items():
        (tmp_path / "processed" / f"{name}.md").write_text(
            f"<!-- title: {name} | source: {name}.pdf | authority_url: {url} -->\n\nBody\n",
            encoding="utf-8",
        )
        (tmp_path / "raw" / f"{name}.pdf").write_bytes(_PDF)
    return tmp_path


def _fetcher(responses: dict[str, Fetched | FetchError]) -> source_freshness.Fetcher:
    def fetch(url: str) -> Fetched:
        response = responses[url]
        if isinstance(response, FetchError):
            raise response
        return response

    return fetch


def test_classifies_unchanged_changed_html_and_unreachable(tmp_path: Path) -> None:
    root = _corpus(
        tmp_path,
        {
            "same": "https://finki.ukim.mk/same.pdf",
            "edited": "https://finki.ukim.mk/edited.pdf",
            "index": "https://finki.ukim.mk/index/",
            "gone": "https://finki.ukim.mk/gone.pdf",
        },
    )
    fetch = _fetcher(
        {
            "https://finki.ukim.mk/same.pdf": Fetched(_PDF, "application/pdf"),
            "https://finki.ukim.mk/edited.pdf": Fetched(b"%PDF new", "application/pdf"),
            "https://finki.ukim.mk/index/": Fetched(b"<!DOCTYPE html><p>", "text/html"),
            "https://finki.ukim.mk/gone.pdf": FetchError("HTTP 404"),
        }
    )

    checks = {
        check.document: check.status
        for check in source_freshness.check_corpus(root, fetch)
    }

    assert checks == {
        "same": "unchanged",
        "edited": "changed",
        "index": "not_a_file",
        "gone": "unreachable",
    }


def test_html_without_content_type_is_detected_by_its_start(tmp_path: Path) -> None:
    root = _corpus(tmp_path, {"login": "https://finki.ukim.mk/login"})
    fetch = _fetcher(
        {"https://finki.ukim.mk/login": Fetched(b"  <html><body>", "")},
    )

    (check,) = source_freshness.check_corpus(root, fetch)

    assert check.status == "not_a_file"


def test_problems_respect_matching_exceptions_only(tmp_path: Path) -> None:
    root = _corpus(
        tmp_path,
        {
            "index": "https://finki.ukim.mk/index/",
            "edited": "https://finki.ukim.mk/edited.pdf",
            "fixed": "https://finki.ukim.mk/fixed.pdf",
        },
    )
    fetch = _fetcher(
        {
            "https://finki.ukim.mk/index/": Fetched(b"<html>", "text/html"),
            "https://finki.ukim.mk/edited.pdf": Fetched(b"%PDF new", "application/pdf"),
            "https://finki.ukim.mk/fixed.pdf": Fetched(_PDF, "application/pdf"),
        }
    )
    exceptions = {
        "index": KnownException("not_a_file", "index page"),
        "edited": KnownException("unreachable", "was a 404"),
        "fixed": KnownException("unreachable", "was a 404"),
        "missing": KnownException("not_a_file", "renamed"),
    }

    found = source_freshness.problems(
        source_freshness.check_corpus(root, fetch), exceptions
    )

    assert len(found) == 3
    assert found[0].startswith("edited: changed")
    assert found[1].startswith("fixed: listed as unreachable")
    assert found[2].startswith("missing: exception for a document")


def test_main_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _corpus(tmp_path, {"doc": "https://finki.ukim.mk/doc.pdf"})
    exceptions = tmp_path / "exceptions.toml"
    exceptions.write_text("", encoding="utf-8")

    ok = source_freshness.main(
        [],
        exceptions_path=exceptions,
        fetch=_fetcher(
            {"https://finki.ukim.mk/doc.pdf": Fetched(_PDF, "application/pdf")}
        ),
        repo_root=root,
    )
    failed = source_freshness.main(
        [],
        exceptions_path=exceptions,
        fetch=_fetcher({"https://finki.ukim.mk/doc.pdf": FetchError("HTTP 500")}),
        repo_root=root,
    )

    assert (ok, failed) == (0, 1)
    assert "doc: unreachable (HTTP 500)" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            '[[exception]]\ndocument = "a"\nstatus = "unchanged"\nreason = "x"\n',
            "invalid status",
        ),
        (
            '[[exception]]\ndocument = "a"\nstatus = "changed"\nreason = " "\n',
            "needs a reason",
        ),
        (
            (
                '[[exception]]\ndocument = "a"\nstatus = "changed"\nreason = "x"\n'
                '[[exception]]\ndocument = "a"\nstatus = "changed"\nreason = "y"\n'
            ),
            "duplicate",
        ),
    ],
)
def test_exceptions_file_is_validated(tmp_path: Path, body: str, message: str) -> None:
    path = tmp_path / "exceptions.toml"
    path.write_text(body, encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        source_freshness.load_exceptions(path)


def test_repository_exceptions_file_is_valid() -> None:
    exceptions = source_freshness.load_exceptions(source_freshness.DEFAULT_EXCEPTIONS)
    processed = Path(__file__).parents[1] / "processed"

    assert exceptions
    assert all((processed / f"{name}.md").is_file() for name in exceptions)


def test_intermittent_exception_accepts_an_unchanged_result(tmp_path: Path) -> None:
    root = _corpus(tmp_path, {"doc": "https://finki.ukim.mk/doc.pdf"})
    fetch = _fetcher(
        {"https://finki.ukim.mk/doc.pdf": Fetched(_PDF, "application/pdf")}
    )
    checks = source_freshness.check_corpus(root, fetch)

    flaky = {"doc": KnownException("not_a_file", "bot check", intermittent=True)}
    strict = {"doc": KnownException("not_a_file", "bot check")}

    assert source_freshness.problems(checks, flaky) == []
    assert len(source_freshness.problems(checks, strict)) == 1
