"""GitHub GraphQL reads of agent PR notes, for the enterprise trigger runner.

ADR 0017 (decisions 5, 6 and 11): one ``gh api graphql`` call per repository
per poll returns, for every open PR whose head branch starts with ``agent/``,
its conversation comments, review summaries and inline review comments. The
page sizes are bounded, and the text is sanitised by
:func:`pipeline.forge.sanitize_untrusted`. Failures raise only
:class:`ForgeReadError`, whose ``str`` is a kind token.

Repository names and PR numbers travel as GraphQL variables, never as text in
the query. ``post_reply`` sends its body on stdin, never in argv.
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import UTC, datetime

from . import forge_auth, forge_poll
from .forge import (
    MAX_CASE_TEXT,
    MAX_NOTE_BODY,
    MAX_NOTES,
    ForgeReadError,
    PrNote,
    sanitize_untrusted,
)
from .repo_clone import RepoUrlError, parse_repo_url

_TIMEOUT_S = 30
_AGENT_PREFIX = "agent/"
_PREFIX = {"conversation": "c", "review": "r", "inline": "i"}
_HANDLE_RE = re.compile(
    r"https://([^/?#@:\s]+)/([^/?#@:\s]+)/([^/?#@:\s]+)/pull/([1-9][0-9]*)"
)

_PR_FRAGMENT = """
fragment PrNotes on PullRequest {
  url
  headRefName
  comments(last: 50) {
    nodes {
      databaseId body createdAt updatedAt
      author { login ... on User { databaseId } ... on Bot { databaseId } }
      editor { login }
    }
  }
  reviews(last: 30) {
    nodes {
      databaseId body createdAt updatedAt
      author { login ... on User { databaseId } ... on Bot { databaseId } }
      editor { login }
    }
  }
  reviewThreads(last: 30) {
    nodes {
      comments(last: 20) {
        nodes {
          databaseId body path line createdAt updatedAt
          author { login ... on User { databaseId } ... on Bot { databaseId } }
          editor { login }
        }
      }
    }
  }
}
"""

_NOTES_QUERY = (
    """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 50, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes { ...PrNotes }
    }
  }
}
"""
    + _PR_FRAGMENT
)

_PR_QUERY = (
    """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) { ...PrNotes }
  }
}
"""
    + _PR_FRAGMENT
)


def fetch_repo_notes(repo_url: str, since: str | None) -> list[PrNote]:
    """Agent PR notes of ``repo_url`` created or edited after ``since``, oldest first."""
    host, owner, name = _repo_coords(repo_url)
    cutoff = _cutoff(since)
    data = _graphql(
        host,
        _NOTES_QUERY,
        ["-F", f"owner={owner}", "-F", f"name={name}"],
    )
    pull_requests = _nodes(_repository(data).get("pullRequests"))
    pairs: list[tuple[datetime, PrNote]] = []
    for pr in pull_requests:
        pairs.extend(_pr_pairs(pr, cutoff))
    return _capped(pairs)


def fetch_pr_notes(handle: str, since: str | None) -> list[PrNote]:
    """The notes of the one PR ``handle``, for a PR beyond the repository window."""
    host, owner, name, number = _parse_handle(handle)
    cutoff = _cutoff(since)
    data = _graphql(
        host,
        _PR_QUERY,
        ["-F", f"owner={owner}", "-F", f"name={name}", "-F", f"number={number}"],
    )
    pr = _repository(data).get("pullRequest")
    if pr is None:
        raise ForgeReadError("not_found")
    return _capped(_pr_pairs(pr, cutoff))


def post_reply(handle: str, body: str) -> None:
    """Post ``body`` as a conversation comment on the PR ``handle``."""
    _parse_handle(handle)
    try:
        proc = subprocess.run(
            ["gh", "pr", "comment", handle, "--body-file", "-"],
            check=False,
            input=body,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_S,
            **forge_auth.env_kw(),
        )
    except (OSError, subprocess.SubprocessError):
        raise ForgeReadError("unavailable") from None
    if proc.returncode != 0:
        raise forge_poll.classify_gh_failure(proc.returncode, proc.stderr)


def _graphql(host: str, query: str, variables: list[str]) -> dict:
    """Run one GraphQL query and return its ``data`` object."""
    argv = ["gh", "api", "--hostname", host, "graphql", "-f", f"query={query}"]
    argv.extend(variables)
    try:
        proc = subprocess.run(
            argv,
            check=False,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_S,
            **forge_auth.env_kw(),
        )
    except (OSError, subprocess.SubprocessError):
        raise ForgeReadError("unavailable") from None
    if proc.returncode != 0:
        raise forge_poll.classify_gh_failure(proc.returncode, proc.stderr)
    try:
        payload = json.loads(proc.stdout or "")
    except ValueError:
        raise ForgeReadError("malformed") from None
    if not isinstance(payload, dict):
        raise ForgeReadError("malformed")
    _raise_for_graphql_errors(payload.get("errors"))
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ForgeReadError("malformed")
    return data


def _raise_for_graphql_errors(errors: object) -> None:
    if not errors:
        return
    if not isinstance(errors, list):
        raise ForgeReadError("malformed")
    for error in errors:
        if isinstance(error, dict) and error.get("type") == "RATE_LIMITED":
            raise ForgeReadError("rate_limited")
    raise ForgeReadError("malformed")


def _repository(data: dict) -> dict:
    repository = data.get("repository")
    if not isinstance(repository, dict):
        raise ForgeReadError("malformed")
    return repository


def _repo_coords(repo_url: str) -> tuple[str, str, str]:
    try:
        return parse_repo_url(repo_url)
    except RepoUrlError as exc:
        raise ForgeReadError("malformed") from exc


def _parse_handle(handle: str) -> tuple[str, str, str, int]:
    """Split a PR URL into ``(host, owner, name, number)``, strictly."""
    match = _HANDLE_RE.fullmatch(handle) if isinstance(handle, str) else None
    if match is None:
        raise ForgeReadError("malformed")
    host, owner, name, number = match.groups()
    _repo_coords(f"https://{host}/{owner}/{name}")
    return host, owner, name, int(number)


def _cutoff(since: str | None) -> datetime | None:
    if since is None:
        return None
    cutoff = _parse_time(since)
    if cutoff is None:
        raise ForgeReadError("malformed")
    return cutoff


def _parse_time(value: object) -> datetime | None:
    """An ISO-8601 timestamp that carries a timezone, as UTC; else None."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _nodes(connection: object) -> list:
    nodes = connection.get("nodes") if isinstance(connection, dict) else None
    if not isinstance(nodes, list):
        raise ForgeReadError("malformed")
    return nodes


def _pr_pairs(pr: object, cutoff: datetime | None) -> list[tuple[datetime, PrNote]]:
    """The notes of one PR node; a PR whose head is not an agent branch has none."""
    if not isinstance(pr, dict):
        raise ForgeReadError("malformed")
    head = pr.get("headRefName")
    if not isinstance(head, str) or not head.startswith(_AGENT_PREFIX):
        return []
    handle = pr.get("url")
    if not isinstance(handle, str):
        raise ForgeReadError("malformed")

    candidates: list[tuple[datetime, PrNote] | None] = []
    for node in _nodes(pr.get("comments")):
        candidates.append(_note(node, "conversation", handle, cutoff))
    for node in _nodes(pr.get("reviews")):
        candidates.append(_note(node, "review", handle, cutoff))
    for thread in _nodes(pr.get("reviewThreads")):
        if not isinstance(thread, dict):
            raise ForgeReadError("malformed")
        for node in _nodes(thread.get("comments")):
            candidates.append(_note(node, "inline", handle, cutoff))
    return [candidate for candidate in candidates if candidate is not None]


def _note(
    node: object, kind: str, handle: str, cutoff: datetime | None
) -> tuple[datetime, PrNote] | None:
    """One note node as ``(created, note)``; None when it is dropped."""
    if not isinstance(node, dict):
        return None
    database_id = _int_or_none(node.get("databaseId"))
    author = node.get("author")
    if database_id is None or not isinstance(author, dict):
        return None
    author_id = _int_or_none(author.get("databaseId"))
    login = author.get("login")
    if author_id is None or not isinstance(login, str):
        return None
    body = node.get("body")
    if not isinstance(body, str) or (kind == "review" and not body.strip()):
        return None
    created = _parse_time(node.get("createdAt"))
    updated = _parse_time(node.get("updatedAt"))
    if created is None or updated is None:
        return None
    if cutoff is not None and updated <= cutoff:
        return None

    editor = node.get("editor")
    inline = kind == "inline"
    path = _str_or_none(node.get("path")) if inline else None
    return created, PrNote(
        author_forge_id=str(author_id),
        author_username=sanitize_untrusted(login, MAX_CASE_TEXT),
        created_at=sanitize_untrusted(node["createdAt"], MAX_CASE_TEXT),
        body=sanitize_untrusted(body, MAX_NOTE_BODY),
        note_id=f"{_PREFIX[kind]}{database_id}",
        kind=kind,
        path=None if path is None else sanitize_untrusted(path, MAX_CASE_TEXT),
        line=_int_or_none(node.get("line")) if inline else None,
        edited_by_other=isinstance(editor, dict) and editor.get("login") != login,
        pr_handle=handle,
    )


def _capped(pairs: list[tuple[datetime, PrNote]]) -> list[PrNote]:
    """Oldest first by ``(created, note_id)``, at most ``MAX_NOTES``.

    The cap drops the newest notes, so a cursor set to the last kept note
    never skips one.
    """
    pairs.sort(key=lambda item: (item[0], item[1].note_id))
    return [note for _, note in pairs[:MAX_NOTES]]


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None


__all__ = ["fetch_pr_notes", "fetch_repo_notes", "post_reply"]
