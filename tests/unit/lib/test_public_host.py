# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""The advertised host as ``TEROK_PUBLIC_HOST`` spells it: one name, or a suffix per task."""

import pytest

from terok.lib.util.net import PublicHost, is_loopback_host

_PROJECT = "myproj"
_TASK = "h0shm"


@pytest.mark.parametrize("value", ["127.0.0.1", "localhost", "::1", "[::1]", "lanbox", " lanbox "])
def test_a_plain_value_is_advertised_as_given(value: str) -> None:
    host = PublicHost.parse(value)
    assert (host.per_task, host.for_task(_PROJECT, _TASK)) == (False, value.strip())


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (".localhost", f"{_TASK}.{_PROJECT}.localhost"),
        (".lan.example", f"{_TASK}.{_PROJECT}.lan.example"),
    ],
)
def test_a_dotted_suffix_puts_the_task_in_front(value: str, expected: str) -> None:
    host = PublicHost.parse(value)
    assert (host.per_task, host.for_task(_PROJECT, _TASK)) == (True, expected)


def test_the_suffix_base_is_what_the_policies_judge() -> None:
    assert is_loopback_host(PublicHost.parse(".localhost").base)
    assert not is_loopback_host(PublicHost.parse(".lan.example").base)


@pytest.mark.parametrize(
    "value",
    [".", ".127.0.0.1", ".::1", ".[::1]", ".lan.example/path", ".lan..example", ".lan_example"],
)
def test_a_suffix_must_be_a_domain_name(value: str) -> None:
    with pytest.raises(ValueError, match="domain name"):
        PublicHost.parse(value)
