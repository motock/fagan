"""Backward-compatibility shim.

The pipeline MCP server and its extracted modules now live in the ``pipeline``
package (``pipeline.server`` etc.). This thin module re-exports the server
module's entire public AND private surface so existing callers —
``from app import pipeline_mcp_server as p``, the MCP launch command,
``backend.py``'s lazy import, ``scripts/local_agent.py``,
``scripts/local_agent_oracle.py``,
and ``test_backend.py`` — keep working unchanged.
"""

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

# Launched directly (`python3 app/pipeline_mcp_server.py`, the MCP command),
# Python puts this file's own directory (app/) on sys.path[0], not the repo
# root - without this, `import pipeline.server` below can't find the
# sibling `pipeline` package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Re-export private names too (from pipeline.server import * skips _-prefixed).
# backend.py accesses _p._read_usage_state, tests access p._run_planner etc.
import pipeline.server as _server
from pipeline.log_format import configure_logging_from_env
from pipeline.server import *

if TYPE_CHECKING:
    # Names the loop below copies in at import time, so mypy can see them too.
    from pipeline.server import _heavy_lock, _is_heavy, _read_usage_state  # noqa: F401

for _name in dir(_server):
    if not _name.startswith("__"):
        globals()[_name] = getattr(_server, _name)

mcp = _server.mcp

def _assert_interpreter() -> None:
    from pipeline.runtime_check import assert_interpreter

    assert_interpreter()


def _refuse_retired_env() -> None:
    from pipeline.settings_env_guard import refuse_retired_env

    refuse_retired_env()


if __name__ == "__main__":
    _assert_interpreter()
    _refuse_retired_env()
    configure_logging_from_env()
    # Resolve the authorizer seam before the transport starts serving: a missing
    # or rejected authorizer plugin must stop the process here rather than
    # surface on some later authorization decision. A PluginError propagates.
    # Imported here, not at module top, so importing this shim stays side-effect
    # free.
    from app.policy import activate_authorizer

    activate_authorizer()
    # stdio stays the default and is byte-identical to before; anything else
    # is a remote transport, which pipeline.remote_transport refuses to serve
    # unless OIDC is configured.
    if os.environ.get("PIPELINE_MCP_TRANSPORT", "stdio").strip() in ("", "stdio"):
        mcp.run()
    else:
        # Only the long-lived HTTP mode beats: stdio runs per client and is short-lived.
        from pipeline import instance_heartbeat
        from pipeline.remote_transport import serve

        heartbeat_stop = instance_heartbeat.start_for_process()
        serve(mcp)
        if heartbeat_stop is not None:
            heartbeat_stop.set()
