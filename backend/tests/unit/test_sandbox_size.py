"""The arithmetic of a sandbox's size: the effective size (None = the
runner's default), the absolute bounds, the /work + /tmp + 768 MiB rule, and the refusals naming the
numbers. Pure - no database."""

from __future__ import annotations

import pytest

from backend.environments.sandbox_size import (
    TODAY,
    RunnerSizes,
    SandboxSize,
    bounds_refusal,
    cpus_text,
    effective_size,
    exceeds,
    fit_refusal,
    memory_rule_refusal,
    mib_text,
    too_large_message,
)

FAKE_BOX = RunnerSizes(
    name="Fake box",
    default=SandboxSize(2, 4096, 1024),
    maximum=SandboxSize(4, 8192, 2048),
    runner_id="fake-id",
)

ADVICE = "Raise the runner's maximum in System → Sandbox runners, or choose a larger runner."


def test_today_is_one_cpu_two_gib_and_a_one_gib_work_space():
    assert TODAY == SandboxSize(1, 2048, 1024)


def test_none_asks_for_the_runners_default_field_by_field():
    defaults = SandboxSize(2, 4096, 1024)
    assert effective_size(defaults) == defaults
    assert effective_size(defaults, cpus=8) == SandboxSize(8, 4096, 1024)
    assert effective_size(defaults, memory_mib=6000, work_mib=512) == SandboxSize(2, 6000, 512)


@pytest.mark.parametrize(
    ("memory", "work", "refused"),
    [
        (2048, 1024, False),  # today's size: 1024 + 256 = 1280 = 2048 - 768, exactly
        (2048, 1025, True),  # one MiB more
        (4096, 3072, False),  # 3072 + 256 = 3328 = 4096 - 768
        (4096, 3073, True),
        (1024, 256, True),  # 256 + 256 = 512 > 1024 - 768 = 256
        (8192, 1024, False),
    ],
)
def test_work_space_and_tmp_leave_768_mib_for_programs(memory, work, refused):
    message = memory_rule_refusal(SandboxSize(1, memory, work))
    assert (message is not None) is refused, message


def test_todays_own_size_meets_the_rule_with_no_special_case():
    assert memory_rule_refusal(TODAY) is None
    assert memory_rule_refusal(SandboxSize(8, 2048, 1024)) is None


def test_the_memory_refusal_names_the_numbers():
    message = memory_rule_refusal(SandboxSize(1, 4096, 3200))
    assert message is not None
    assert "3.1" not in message  # 3200 MiB is not a GiB multiple of 512: shown in MiB
    assert "3200 MiB" in message and "256 MiB of /tmp" in message
    assert "640 MiB of 4 GiB" in message and "at least 768 MiB must be left" in message


@pytest.mark.parametrize(
    ("size", "field"),
    [
        (SandboxSize(0, 2048, 1024), "cpus"),
        (SandboxSize(65, 2048, 1024), "cpus"),
        (SandboxSize(1, 1023, 1024), "memory_mib"),
        (SandboxSize(1, 262145, 1024), "memory_mib"),
        (SandboxSize(1, 2048, 255), "work_mib"),
        (SandboxSize(1, 2048, 65537), "work_mib"),
    ],
)
def test_the_absolute_bounds(size, field):
    found = bounds_refusal(size)
    assert found is not None and found[0] == field
    assert bounds_refusal(size, field_prefix="max_")[0] == f"max_{field}"


def test_the_bounds_accept_their_edges():
    assert bounds_refusal(SandboxSize(1, 1024, 256)) is None
    assert bounds_refusal(SandboxSize(64, 262144, 65536)) is None


def test_exceeds_names_the_fields_above_the_maximum():
    assert exceeds(SandboxSize(8, 4096, 512), FAKE_BOX.maximum) == ["cpus"]
    assert exceeds(SandboxSize(4, 8192, 2048), FAKE_BOX.maximum) == []
    assert exceeds(SandboxSize(5, 9000, 4096), FAKE_BOX.maximum) == [
        "cpus",
        "memory_mib",
        "work_mib",
    ]


def test_a_size_above_the_maximum_is_refused_naming_the_numbers():
    found = fit_refusal(FAKE_BOX, "Render env", SandboxSize(8, 4096, 1024))
    assert found == (
        "size_exceeds_runner",
        "cpus",
        "«Render env» asks for 8 CPUs; the «Fake box» sandbox runner allows at most 4 CPUs per "
        "sandbox. Raise the runner's maximum in System → Sandbox runners, or choose a larger "
        "runner.",
        "fake-id",
    )
    memory = fit_refusal(FAKE_BOX, "Render env", SandboxSize(2, 16384, 1024))
    assert memory is not None and memory.field == "memory_mib"
    assert "asks for 16 GiB of memory;" in memory.message
    work = fit_refusal(FAKE_BOX, "Render env", SandboxSize(2, 8192, 4096))
    assert work is not None and work.field == "work_mib"
    assert work.message == (
        "«Render env» asks for 4 GiB of work space; the «Fake box» sandbox runner allows at "
        "most 2 GiB of work space per sandbox. " + ADVICE
    )
    both = fit_refusal(FAKE_BOX, "Render env", SandboxSize(8, 16384, 1024))
    assert both is not None
    assert both.message.startswith(
        "«Render env» asks for 8 CPUs and 16 GiB of memory; the «Fake box» sandbox runner "
        "allows at most 4 CPUs and 8 GiB of memory per sandbox."
    )
    # The same wording without the advice, for a list of records one runner change would break.
    plain = fit_refusal(FAKE_BOX, "R", SandboxSize(8, 4096, 1024), advice=False)
    assert plain is not None and plain.message.endswith("per sandbox.")


def test_the_dev_runner_has_no_settings_to_raise_so_its_refusal_carries_no_advice():
    dev = RunnerSizes("Dev", default=TODAY, maximum=TODAY)
    found = fit_refusal(dev, "R", SandboxSize(2, 2048, 1024))
    assert found is not None and found.runner_id is None
    assert found.message.endswith("per sandbox.")


def test_the_edge_of_the_maximum_fits():
    assert fit_refusal(FAKE_BOX, "R", SandboxSize(4, 8192, 2048)) is None


def test_the_memory_rule_applies_to_every_effective_size():
    # Whatever the record sets itself: a size that is only the runner's default is judged too.
    tight = RunnerSizes(
        "Tight", default=SandboxSize(1, 2048, 1536), maximum=SandboxSize(4, 8192, 4096)
    )
    refused = fit_refusal(tight, "R", tight.default)
    assert refused is not None and refused.field == "work_mib"
    assert refused.message.startswith("«R»: ") and refused.code == "work_space_too_large"
    assert fit_refusal(tight, "R", TODAY) is None


def test_a_service_checks_only_cpus_and_memory():
    # The /work space of a service is not its setting: never judged against the maximum.
    sizes = RunnerSizes("Svc", default=TODAY, maximum=SandboxSize(2, 4096, 256))
    ok = SandboxSize(2, 4096, 1024)
    assert fit_refusal(sizes, "S", ok, check=("cpus", "memory_mib")) is None
    found = fit_refusal(
        sizes,
        "S",
        SandboxSize(3, 4096, 1024),
        check=("cpus", "memory_mib"),
    )
    assert found is not None and found.field == "cpus"


def test_wording():
    assert cpus_text(1) == "1 CPU" and cpus_text(4) == "4 CPUs"
    assert (
        mib_text(2048) == "2 GiB" and mib_text(1536) == "1.5 GiB" and mib_text(1000) == "1000 MiB"
    )
    assert too_large_message(
        "A", "B", SandboxSize(8, 1024, 256), SandboxSize(4, 1024, 256), ["cpus"]
    ) == (
        "«B» asks for 8 CPUs; the «A» sandbox runner allows at most 4 CPUs per sandbox. " + ADVICE
    )


def test_the_dev_runners_memory_maximum_follows_the_largest_service_and_nothing_else_grows():
    from backend.environments.sandbox_size import implicit_sizes

    plain = implicit_sizes("Dev")
    assert plain.default == TODAY and plain.maximum == TODAY
    big = implicit_sizes("Dev", 16384)
    assert big.default == TODAY
    assert (big.maximum.cpus, big.maximum.memory_mib, big.maximum.work_mib) == (1, 16384, 1024)
    assert implicit_sizes("Dev", 512).maximum == TODAY  # never below today's 2 GiB
