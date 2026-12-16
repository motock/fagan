"""Static contract for the pinned ``glab`` binary in the runtime image.

Every GitLab forge verb shells out to ``glab`` (``pipeline/forge_gitlab.py``),
so an image without it fails every GitLab verb with "command not found". ADR
0016 decision 5 says ``glab`` is installed the same way ``gh`` is: a pinned
version, a per-arch digest checked with ``sha256sum -c``, and no mutable tag.

``tests/smoke/test_image_tooling_contract.py`` covers the shared properties of
the install step (digests, ``ARG``, the unprivileged ``USER``). This file pins
what is specific to ``glab``: the digests and version come from
``image_tooling_pins.json``, the composed asset name matches the release layout
the install step builds, and the download uses HTTPS against a fixed version.

Everything is read as text; no image is built and no network is touched.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO_ROOT / "deploy" / "Dockerfile"
PINS = Path(__file__).with_name("image_tooling_pins.json")


def _glab_pins() -> dict:
    pins = json.loads(PINS.read_text(encoding="utf-8"))
    assert "glab" in pins, f"{PINS.name} must pin the glab release under `glab`"
    return pins["glab"]


def _runtime_code() -> str:
    """The runtime stage with comment-only lines dropped.

    Mirrors the helper in the sibling contract tests: prose in the install
    step's comments must not satisfy a code assertion.
    """
    lines = DOCKERFILE.read_text(encoding="utf-8").splitlines()
    starts = [
        index
        for index, line in enumerate(lines)
        if re.match(r"^\s*FROM\s+\S+\s+AS\s+runtime\s*$", line, re.IGNORECASE)
    ]
    assert starts, "deploy/Dockerfile must declare a `FROM ... AS runtime` stage"
    stage = "\n".join(lines[starts[-1] :])
    return "\n".join(
        line for line in stage.splitlines() if not line.lstrip().startswith("#")
    )


def _glab_urls(runtime: str) -> list[str]:
    urls = re.findall(r"[a-zA-Z]+://[^\s\"']+", runtime)
    return [url for url in urls if "/glab/" in url]


def _arch_values(runtime: str) -> set[str]:
    return set(re.findall(r"\bGLAB_ARCH=(\w+);", runtime))


def test_both_glab_digests_are_verified_in_the_runtime_stage() -> None:
    runtime = _runtime_code()
    digests = _glab_pins()["sha256"].values()
    missing = [digest for digest in digests if digest not in runtime]
    assert not missing, f"runtime stage is missing pinned glab digests: {missing}"


def test_glab_version_is_pinned_inside_the_install_step() -> None:
    runtime = _runtime_code()
    version = _glab_pins()["version"]
    assert re.search(
        rf"^\s*GLAB_VERSION={re.escape(version)};", runtime, re.MULTILINE
    ), f"the install step must set GLAB_VERSION={version} (matching the pinned digests)"


def test_glab_asset_name_is_composed_from_the_pinned_version_and_arch() -> None:
    runtime = _runtime_code()
    assert "glab_${GLAB_VERSION}_linux_${GLAB_ARCH}.tar.gz" in runtime, (
        "the glab download must compose glab_${GLAB_VERSION}_linux_${GLAB_ARCH}.tar.gz"
    )
    arches = _arch_values(runtime)
    for suffix in _glab_pins()["sha256"]:  # keys: linux_amd64, linux_arm64
        arch = suffix.removeprefix("linux_")
        assert arch in arches, (
            f"the arch mapping must set GLAB_ARCH={arch} so the URL composes "
            f"glab_<version>_{suffix}.tar.gz"
        )


def test_downloads_are_verified_at_least_three_times() -> None:
    runtime = _runtime_code()
    checks = re.findall(r"sha256sum\s+-c\b", runtime)
    assert len(checks) >= 3, (
        "the runtime stage must verify gh, node and glab with `sha256sum -c -`; "
        f"found {len(checks)}"
    )


def test_glab_binary_is_checked_after_install() -> None:
    runtime = _runtime_code()
    assert "test -x /usr/local/bin/glab" in runtime, (
        "the install step must assert /usr/local/bin/glab is executable"
    )


def test_glab_is_not_a_build_arg() -> None:
    runtime = _runtime_code()
    assert not re.search(r"^\s*ARG\s+GLAB", runtime, re.MULTILINE), (
        "GLAB_VERSION must be a shell variable, not a build arg (build args land "
        "in image history)"
    )


def test_glab_download_is_never_fetched_over_plain_http() -> None:
    urls = _glab_urls(_runtime_code())
    assert urls, "the runtime stage must download glab from a URL"
    insecure = [url for url in urls if url.startswith("http://")]
    assert not insecure, f"glab must be downloaded over https, found {insecure}"


def test_glab_download_never_follows_a_moving_tag() -> None:
    urls = _glab_urls(_runtime_code())
    assert urls, "the runtime stage must download glab from a URL"
    moving = [url for url in urls if "latest" in url.lower()]
    assert not moving, f"glab must be fetched at a pinned version, found {moving}"
