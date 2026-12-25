"""A test command whose program is not installed where the agent runs."""

import functools
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .failure_reasons import MISSING_TEST_TOOL_LOG_PREFIX


class MissingTestTool(RuntimeError):
    def __init__(self, tool: str) -> None:
        super().__init__(tool)
        self.tool = tool


@contextmanager
def naming_missing_tool(argv: list[str]) -> Iterator[None]:
    """Turn a failed launch of ``argv[0]`` into MissingTestTool; any other error is unchanged."""
    try:
        yield
    except FileNotFoundError as exc:
        if exc.filename != argv[0]:
            raise
        raise MissingTestTool(argv[0]) from exc


def require_tool(argv: list[str], cwd: Path) -> None:
    program = argv[0]
    found = (Path(cwd) / program).exists() if "/" in program else shutil.which(program)
    if not found:
        raise MissingTestTool(program)


def ends_run_on_missing_tool(run: Callable[[], int]) -> Callable[[], int]:
    """End the agent run with exit code 1 and the marker as its last log line."""

    @functools.wraps(run)
    def wrapper() -> int:
        try:
            return run()
        except MissingTestTool as missing:
            print(f"{MISSING_TEST_TOOL_LOG_PREFIX}{missing.tool}", flush=True)
            return 1

    return wrapper
