"""Hardware probing.

These exist because the wizard used to say a model "runs on this machine"
without anyone having looked at the machine.
"""

from __future__ import annotations

import pytest

from agent_control.llm import hardware as hw


@pytest.fixture(autouse=True)
def _no_localdeploy(monkeypatch):
    """probe() asks LocalDeploy first, so a developer who happens to have it
    running would otherwise get different results from CI."""
    monkeypatch.setattr(hw, "probe_localdeploy", lambda timeout=2.5: None)


def test_container_refuses_to_report_the_hosts_hardware(monkeypatch) -> None:
    """Inside a container the host GPU is invisible; reporting the container's
    view would be the same mistake this module exists to prevent."""
    monkeypatch.setenv("YBM_HEADLESS", "1")
    probe = hw.probe()
    assert probe.detected is False
    assert "container" in (probe.reason or "").lower()
    assert probe.gpu_name is None and probe.vram_gb is None


def test_undetectable_hardware_says_so_rather_than_guessing(monkeypatch) -> None:
    monkeypatch.delenv("YBM_HEADLESS", raising=False)
    monkeypatch.setattr(hw, "in_container", lambda: False)
    monkeypatch.setattr(hw, "_nvidia_gpu", lambda: None)
    monkeypatch.setattr(hw, "_system_ram_gb", lambda: None)
    probe = hw.probe()
    assert probe.detected is False
    assert probe.reason


def test_no_gpu_is_reported_as_slow_not_as_impossible(monkeypatch) -> None:
    monkeypatch.setattr(hw, "in_container", lambda: False)
    monkeypatch.setattr(hw, "_nvidia_gpu", lambda: None)
    monkeypatch.setattr(hw, "_apple_gpu", lambda ram_gb: None)  # the Mac that runs this test has one
    monkeypatch.setattr(hw, "_system_ram_gb", lambda: 32.0)
    probe = hw.probe()
    assert probe.detected is True
    assert probe.ram_gb == 32.0
    assert any("CPU" in note for note in probe.notes)


def test_a_detected_gpu_is_reported_with_its_vram(monkeypatch) -> None:
    monkeypatch.setattr(hw, "in_container", lambda: False)
    monkeypatch.setattr(hw, "_nvidia_gpu", lambda: ("NVIDIA GeForce RTX 3080 Laptop GPU", 8.0))
    monkeypatch.setattr(hw, "_system_ram_gb", lambda: 32.0)
    probe = hw.probe()
    assert probe.detected is True
    assert probe.vram_gb == 8.0
    assert "3080" in (probe.gpu_name or "")


def test_an_apple_silicon_mac_has_graphics_memory_to_offer(monkeypatch) -> None:
    """Its graphics share the computer's memory. Asking only for an NVIDIA card told every Mac that a local model would be slow."""
    monkeypatch.setattr(hw, "in_container", lambda: False)
    monkeypatch.setattr(hw, "_nvidia_gpu", lambda: None)
    monkeypatch.setattr(hw, "_system_ram_gb", lambda: 18.0)
    monkeypatch.setattr(hw.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(hw.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(hw, "_run", lambda command, timeout=6: "Apple M3 Pro\n")
    probe = hw.probe()
    assert (probe.gpu_name, probe.vram_gb, probe.notes) == ("Apple M3 Pro", 12.0, [])


def test_the_memory_of_this_computer_is_found_on_every_system() -> None:
    """On Windows it was asked of `wmic`, which Windows 11 no longer has."""
    assert (hw._system_ram_gb() or 0) > 0.5


# -- LocalDeploy is preferred when it is running -----------------------------

_REAL_PAYLOAD = {
    "success": True,
    "gpu_available": True,
    "gpus": [
        {
            "name": "NVIDIA GeForce RTX 3080 Laptop GPU",
            "vendor": "NVIDIA",
            "vram_total_mb": 8192,
            "vram_free_mb": 5703,
            "vram_estimated": False,
        },
        {
            "name": "AMD Radeon(TM) Graphics",
            "vendor": "AMD",
            "vram_total_mb": 512,
            "vram_free_mb": None,
            "vram_estimated": True,
        },
    ],
    "system": {"memory_total_mb": 32768},
}


def test_localdeploy_payload_picks_the_gpu_a_model_would_load_onto() -> None:
    """Two GPUs, and the integrated one must not win. Fit is judged against
    free VRAM, so a card already busy does not get a model recommended into
    memory it does not have."""
    machine = hw._from_localdeploy(_REAL_PAYLOAD)
    assert machine is not None
    assert "3080" in (machine.gpu_name or "")
    assert machine.vram_gb == 5.6  # free, not the 8 GB total
    assert machine.ram_gb == 32.0
    assert any("free right now" in n for n in machine.notes)
    assert any("2 GPUs" in n for n in machine.notes)


def test_localdeploy_with_no_gpu_reports_cpu_rather_than_failure() -> None:
    machine = hw._from_localdeploy({"success": True, "gpus": [], "system": {"memory_total_mb": 16384}})
    assert machine is not None and machine.detected is True
    assert machine.vram_gb is None
    assert any("CPU" in n for n in machine.notes)


def test_an_unsuccessful_localdeploy_response_is_not_trusted() -> None:
    assert hw._from_localdeploy({"success": False, "gpus": [{"vram_total_mb": 99999}]}) is None


def test_probe_prefers_localdeploy_over_local_detection(monkeypatch) -> None:
    monkeypatch.setattr(hw, "probe_localdeploy", lambda timeout=2.5: hw.Hardware(detected=True, gpu_name="from-ld", vram_gb=5.6))
    # Local detection would say something different; it must not be consulted.
    monkeypatch.setattr(hw, "in_container", lambda: True)
    assert hw.probe().gpu_name == "from-ld"


def test_probe_falls_back_when_localdeploy_is_not_running(monkeypatch) -> None:
    monkeypatch.setattr(hw, "probe_localdeploy", lambda timeout=2.5: None)
    monkeypatch.setattr(hw, "in_container", lambda: False)
    monkeypatch.setattr(hw, "_nvidia_gpu", lambda: ("RTX 3080", 8.0))
    monkeypatch.setattr(hw, "_system_ram_gb", lambda: 32.0)
    assert hw.probe().vram_gb == 8.0
