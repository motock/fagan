"""Single definition of the story branch naming convention."""

import os
import re

NAMESPACE_ENV = "PIPELINE_BRANCH_NAMESPACE"
WORKTREE_NAMESPACE_ENV = "PIPELINE_WORKTREE_NAMESPACE"
_NAMESPACE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
#: Subtree holding worktrees of non-default namespaces; a default-namespace key
#: equal to it is refused so the two cannot share a directory.
RESERVED_DIR = "_ns"


class WorktreeRefused(ValueError):
    """This story's worktree cannot be placed for its namespace or key.

    Raised for a reserved key or an invalid bound namespace. Dispatch turns it
    into a refusal result; a misconfigured ``PIPELINE_WORKTREE_NAMESPACE``
    stays a plain ``ValueError`` and still fails loudly.
    """


def recorded_branch_kwargs(branch: str | None) -> dict:
    """``{"recorded": branch}`` when a dispatched branch is given, else ``{}``
    so callers of branch resolvers stay unchanged for legacy stories."""
    return {"recorded": branch} if branch else {}


def recorded_kwargs(story: dict) -> dict:
    """``recorded_branch_kwargs`` for the branch recorded on ``story``."""
    return recorded_branch_kwargs(story.get("branch"))


def record_story_branch(story: dict, story_key: str) -> str:
    """Set ``story["branch"]`` at dispatch (keeping an earlier record) and
    return it."""
    story["branch"] = story_branch(story_key, story.get("branch"))
    return story["branch"]


def worktree_dir_name(story_key: str, namespace: str | None = None) -> str:
    """Directory name for a story's worktree, relative to ``WORKTREE_ROOT``.

    Unset or empty ``PIPELINE_WORKTREE_NAMESPACE`` returns ``story_key``
    unchanged (the historical layout). When set, the result is
    ``<namespace>/<story_key>``; ``namespace`` is ignored, so per-team
    instances keep their layout. An invalid namespace raises.

    With the variable unset, a default or absent ``namespace`` returns
    ``story_key`` unchanged, and any other valid namespace returns
    ``_ns/<namespace with '/' as '@'>/<story_key>`` so two namespaces that
    hold the same key never share a directory. A key equal to
    ``RESERVED_DIR`` is refused in the default namespace, where it would
    collide with that subtree.

    The key's case is preserved: git refs are case-insensitive on macOS, so
    ``story_branch`` lowercases, but directory names are not and dispatch must
    keep the exact key spelling it has always used.
    """
    from app.credentials import is_default_namespace

    env_namespace = os.environ.get(WORKTREE_NAMESPACE_ENV, "")
    if env_namespace:
        if not _NAMESPACE_RE.fullmatch(env_namespace):
            raise ValueError(
                f"{WORKTREE_NAMESPACE_ENV} must match {_NAMESPACE_RE.pattern}"
            )
        return f"{env_namespace}/{story_key}"
    if namespace is None or is_default_namespace(namespace):
        if story_key.lower() == RESERVED_DIR:
            raise WorktreeRefused("story key is reserved")
        return story_key
    return f"{RESERVED_DIR}/{_encoded_namespace(namespace)}/{story_key}"


def _encoded_namespace(namespace: str) -> str:
    """``namespace`` as one path segment; raises on an invalid value.

    The only character a two-segment namespace needs escaped is ``/``, and it
    becomes ``@``. That is injective because a valid namespace never contains
    ``@`` (``validate_namespace`` admits only letters, digits, ``-`` and
    ``_``, and one ``/``), so ``team/a`` and ``team@a`` cannot encode alike,
    and ``@`` is a legal git ref character.

    Imported lazily: this module imports only ``os`` and ``re`` at load time.
    """
    from pipeline.store_records import InvalidRecordKeyError, validate_namespace

    try:
        validate_namespace(namespace)
    except InvalidRecordKeyError:
        raise WorktreeRefused("invalid namespace") from None
    return namespace.replace("/", "@")


def story_worktree_path(root, story: dict, story_key: str, namespace: str | None):
    """Where a story's worktree lives under ``root``.

    A worktree recorded on the story resumes where its work is, provided it
    still exists and resolves inside ``root``; anything else falls back to the
    derived path from ``worktree_dir_name``.
    """
    from pathlib import Path

    recorded = story.get("worktree")
    if isinstance(recorded, str) and recorded:
        candidate = Path(recorded)
        if candidate.is_dir() and candidate.resolve().is_relative_to(Path(root).resolve()):
            return candidate
    return Path(root) / worktree_dir_name(story_key, namespace)


def worktree_parent(root, namespace: str | None):
    """The directory holding ``namespace``'s worktrees.

    ``root`` itself for the default namespace, an absent namespace, and an
    unset-or-set ``PIPELINE_WORKTREE_NAMESPACE`` (which keeps the historical
    layout); ``root/_ns/<encoded>`` for any other namespace.
    """
    from pathlib import Path

    from app.credentials import is_default_namespace

    if os.environ.get(WORKTREE_NAMESPACE_ENV, "") or namespace is None or is_default_namespace(namespace):
        return Path(root)
    return Path(root) / RESERVED_DIR / _encoded_namespace(namespace)


def worktree_or_refusal(root, story: dict, story_key: str):
    """``(path, None)`` for a story's worktree, or ``(None, message)`` when it
    cannot be placed for the bound namespace.

    ``root`` may be a live server reference (anything with ``_value``), which
    is unwrapped here so dispatch keeps one call. A misconfigured
    ``PIPELINE_WORKTREE_NAMESPACE`` is a plain ``ValueError`` and propagates.
    """
    from pipeline.actor import current_namespace

    if hasattr(root, "_value"):
        root = root._value()
    try:
        return story_worktree_path(root, story, story_key, current_namespace()), None
    except WorktreeRefused as exc:
        return None, str(exc)


def story_branch(
    story_key: str, recorded: str | None = None, namespace: str | None = None
) -> str:
    """Branch for a story: the name recorded at dispatch, else the convention.

    The convention is ``agent/<key>`` in the default namespace, and
    ``agent/<encoded-ns>/<key>`` in any other bound namespace (``namespace``,
    else the bound one). ``PIPELINE_BRANCH_NAMESPACE``, when set, overrides
    both with ``agent/<ns>/<key>``, as it always has.

    An invalid namespace, or a key equal to the namespace's branch component
    (git cannot hold both ``agent/x`` and ``agent/x/y``), raises.
    """
    if recorded:
        return recorded
    key = story_key.lower()
    env_namespace = os.environ.get(NAMESPACE_ENV, "")
    if env_namespace:
        if not _NAMESPACE_RE.fullmatch(env_namespace):
            raise ValueError(
                f"{NAMESPACE_ENV} must match {_NAMESPACE_RE.pattern}"
            )
        _refuse_key_equal_to(key, env_namespace, story_key, NAMESPACE_ENV)
        return f"agent/{env_namespace}/{key}"
    if namespace is None:
        from pipeline.actor import current_namespace

        namespace = current_namespace()
    from app.credentials import is_default_namespace

    if is_default_namespace(namespace):
        return f"agent/{key}"
    encoded = _encoded_namespace(namespace)
    _refuse_key_equal_to(key, encoded, story_key, "bound namespace")
    return f"agent/{encoded}/{key}"


def _refuse_key_equal_to(key: str, component: str, story_key: str, source: str) -> None:
    """Raise when ``key`` would make ``agent/<component>`` a directory of its own."""
    if key == component:
        raise ValueError(
            f"story key {story_key!r} equals {source} {component!r}; "
            "git cannot hold both agent/<ns> and agent/<ns>/<key>"
        )
