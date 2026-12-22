"""The instance id: 16 hex characters, stable within one instance, distinct across instances."""

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

from pipeline import instance

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
INSTANCE_PATH = REPO_ROOT / "pipeline" / "instance.py"
HEX_16 = "0123456789abcdef"


@pytest.fixture(autouse=True)
def _fresh_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(instance.ENV_VAR, raising=False)
    instance.reset_for_tests()
    yield
    instance.reset_for_tests()


def test_should_return_sixteen_lowercase_hex_characters() -> None:
    value = instance.instance_id()
    assert len(value) == 16
    assert set(value) <= set(HEX_16)


def test_should_return_the_same_id_on_a_second_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = instance.instance_id()
    monkeypatch.setattr(instance, "_hostname", lambda: "changed-after-first-call")
    assert instance.instance_id() == first


def test_should_return_the_same_id_in_a_child_process() -> None:
    script = (
        "import importlib.util as u\n"
        f"spec = u.spec_from_file_location('instance', {str(INSTANCE_PATH)!r})\n"
        "module = u.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "print(module.instance_id())\n"
    )
    child = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    # The child reads the same /proc evidence, so it computes the same id.
    assert child.stdout.strip() == instance.instance_id()


def test_should_change_when_the_boot_id_differs() -> None:
    assert instance.derive_instance_id(
        "host-a", "boot-a", "100"
    ) != instance.derive_instance_id("host-a", "boot-b", "100")


def test_should_change_when_the_pid1_start_time_differs() -> None:
    assert instance.derive_instance_id(
        "host-a", "boot-a", "100"
    ) != instance.derive_instance_id("host-a", "boot-a", "101")


def test_should_change_when_the_hostname_differs() -> None:
    assert instance.derive_instance_id(
        "host-a", "boot-a", "100"
    ) != instance.derive_instance_id("host-b", "boot-a", "100")


def test_should_hash_the_hostname_alone_when_no_boot_evidence() -> None:
    expected = hashlib.sha256(b"host-a").hexdigest()[:16]
    assert instance.derive_instance_id("host-a", "", "") == expected


def test_should_parse_start_time_when_command_name_holds_parentheses() -> None:
    fields = " ".join(f"v{n}" for n in range(4, 53))
    stat = f"1 (init) (x) S {fields}"
    assert instance._start_time_from_stat(stat) == "v22"


def test_should_return_empty_start_time_for_malformed_stat() -> None:
    assert instance._start_time_from_stat("1 init S 0") == ""


def test_should_use_a_valid_override_in_place_of_the_computed_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(instance.ENV_VAR, "pod-west-1")
    instance.reset_for_tests()
    assert instance.instance_id() == "pod-west-1"


def test_should_accept_an_override_of_eight_characters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(instance.ENV_VAR, "abcd1234")
    instance.reset_for_tests()
    assert instance.instance_id() == "abcd1234"


def test_should_refuse_an_empty_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(instance.ENV_VAR, "")
    instance.reset_for_tests()
    with pytest.raises(ValueError, match=instance.ENV_VAR):
        instance.instance_id()


def test_should_refuse_an_override_shorter_than_eight_characters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(instance.ENV_VAR, "abc-123")
    instance.reset_for_tests()
    with pytest.raises(ValueError, match=instance.ENV_VAR):
        instance.instance_id()


def test_should_refuse_an_override_longer_than_sixty_four_characters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(instance.ENV_VAR, "a" * 65)
    instance.reset_for_tests()
    with pytest.raises(ValueError, match=instance.ENV_VAR):
        instance.instance_id()


def test_should_refuse_an_override_with_upper_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(instance.ENV_VAR, "POD-WEST-1")
    instance.reset_for_tests()
    with pytest.raises(ValueError, match=instance.ENV_VAR):
        instance.instance_id()


def test_should_refuse_an_override_with_a_space_and_not_echo_the_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(instance.ENV_VAR, "pod west 1")
    instance.reset_for_tests()
    with pytest.raises(ValueError) as excinfo:
        instance.instance_id()
    assert "pod west 1" not in str(excinfo.value)


def test_should_match_the_current_id_in_is_this_instance() -> None:
    assert instance.is_this_instance(instance.instance_id()) is True


def test_should_not_match_another_string_in_is_this_instance() -> None:
    assert instance.is_this_instance("ffffffffffffffff") is False


def test_should_not_match_none_in_is_this_instance() -> None:
    assert instance.is_this_instance(None) is False


def test_should_not_match_a_non_string_in_is_this_instance() -> None:
    assert instance.is_this_instance(instance.instance_id().encode()) is False
