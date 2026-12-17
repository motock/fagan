"""Environment with the operator's pipeline settings removed.

The graded test run and the dispatch baseline run with this environment, so
a test that passes for an agent must pass for the grade too. The operator
settings (``PIPELINE_*`` and ``LOCAL_AGENT_*``) are server configuration, and
``REPO_ROOT`` is a per-plan sentinel rather than a developer default.
"""
from collections.abc import Mapping

from . import tenant_exec

# pipeline/process_tree.py finds a story's processes by this variable.
AGENT_KEPT_SETTINGS = frozenset({"PIPELINE_CORRELATION_ID"})

_OPERATOR_PREFIXES = ("PIPELINE_", "LOCAL_AGENT_")
_OPERATOR_NAMES = frozenset({"REPO_ROOT"})


def without_operator_settings(
    environ: Mapping[str, str], *, keep: frozenset[str] = frozenset()
) -> dict[str, str]:
    """Return a copy of ``environ`` without operator settings.

    A name is dropped when it starts with ``PIPELINE_`` or ``LOCAL_AGENT_``,
    or when it is ``REPO_ROOT``, unless it is listed in ``keep``.
    """
    return {
        name: value
        for name, value in environ.items()
        if name in keep
        or not (name.startswith(_OPERATOR_PREFIXES) or name in _OPERATOR_NAMES)
    }


def test_run_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Return the environment a graded test run or baseline runs with.

    With a command wrap configured the settings are kept: the wrap's job
    client reads them and forwards its own allow-list, so stripping them
    would make it fail before the suite starts (``toolchain_setting_unreadable``).
    Without a wrap the settings are removed as ``without_operator_settings``
    does. The result is always a copy; ``environ`` is never mutated.
    """
    if tenant_exec.is_configured():
        return dict(environ)
    return without_operator_settings(environ)
