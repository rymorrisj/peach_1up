"""Sandbox grant audit lines: one per broker entry at launch, and one per container reset.

Config and logging only: wincage launch/reset calls are stubbed, so no process,
Job Object or AppContainer is created.
"""

import wincage
from wincage import BrokerFile, SandboxConfig

from backend.service.utils.host_os.windows import app_container
from backend.service.utils.host_os.windows.process import launcher


def _stub_launcher(monkeypatch, calls):
    monkeypatch.setattr(launcher, "_load_platform_limits", lambda platform: (1024, 50))
    monkeypatch.setattr(launcher, "get_skip_cpu_limit", lambda slug: False)
    monkeypatch.setattr(launcher, "get_skip_memory_limit", lambda slug: False)
    monkeypatch.setattr(launcher, "get_cpu_min_rate", lambda platform: 5)
    monkeypatch.setattr(launcher, "launch_suspended", lambda *a, **k: type("P", (), {"pid": 1})())
    monkeypatch.setattr(launcher, "run_under_job", lambda *a, **k: calls.append(a) or ("proc", "job"))


def test_launch_logs_one_line_per_broker_entry_without_args_or_env(monkeypatch, caplog):
    calls = []
    _stub_launcher(monkeypatch, calls)
    config = SandboxConfig(
        moniker="Peach1UP.xemu.shared",
        exe_path="C:/emu/xemu.exe",
        broker_files=[
            BrokerFile(path="C:/games/halo", access="r", mode="grant"),
            BrokerFile(path="C:/games/halo/default.xbe", access="r", mode="inherit"),
        ],
    )

    with caplog.at_level("INFO", logger="backend.audit"):
        launcher.launch_under_job_object(
            "C:/emu/xemu.exe",
            ["--secret-arg", "hunter2"],
            "xbox",
            "peach",
            slug="xemu",
            cwd="C:/emu",
            container_enabled=True,
            sandbox_config=config,
        )

    lines = [r.getMessage() for r in caplog.records if r.name == "backend.audit"]
    assert lines == [
        "Sandbox grant: moniker=Peach1UP.xemu.shared mode=grant access=r path='C:/games/halo'",
        "Sandbox grant: moniker=Peach1UP.xemu.shared mode=inherit access=r path='C:/games/halo/default.xbe'",
    ]
    assert not any("hunter2" in line or "--secret-arg" in line or "C:/emu" in line for line in lines)


def test_launch_without_container_logs_no_grants(monkeypatch, caplog):
    _stub_launcher(monkeypatch, [])

    with caplog.at_level("INFO", logger="backend.audit"):
        launcher.launch_under_job_object("C:/emu/x.exe", [], "xbox", "peach", slug="x")

    assert [r for r in caplog.records if r.name == "backend.audit"] == []


def test_reset_container_logs_the_moniker(monkeypatch, caplog):
    reset_calls = []
    monkeypatch.setattr(wincage, "reset_container", reset_calls.append)

    with caplog.at_level("INFO", logger="backend.audit"):
        app_container.reset_container("xemu", 7)

    moniker = app_container.build_container_moniker("xemu", 7)
    assert reset_calls == [moniker]
    lines = [r.getMessage() for r in caplog.records if r.name == "backend.audit"]
    assert lines == [f"Sandbox container reset: moniker={moniker}"]
