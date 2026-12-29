"""External NUT 2.8.x fixture with no production sockets or service control."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable
from unittest.mock import Mock

import pytest

from src.adapters.model_owner import ModelOwner
from src.application.safety import SafetyInputs, calculate_safety
from src.domain.values import BlackoutKind
from src.monitor import MonitorDaemon, RuntimeClocks, RuntimeDependencies
from src.monitor_config import Config
from src.runtime_repository import RuntimeRepository
from src.virtual_ups_exporter import PollPublicationContext, VirtualUpsExporter
from tests.monitor_steps import poll_once
from tests.repository_wait import wait_idle
from tests.test_runtime_cutover import _observation as physical_observation
from tests.test_runtime_cutover import _Telemetry
from tests.test_safety_freshness import _observation, _snapshot

WAIT_SECONDS = 8.0
COMMAND_TIMEOUT_SECONDS = 1.0
NUT_USERNAME = "fixture-monitor"
NUT_PASSWORD = "fixture-password"
_UNSHARE_MONITOR_CODE = (
    "import ctypes, os, sys\n"
    "libc = ctypes.CDLL('libc.so.6', use_errno=True)\n"
    "if libc.mount(b'tmpfs', b'/run', b'tmpfs', 0, b'size=1m') != 0:\n"
    "    raise OSError(ctypes.get_errno(), 'mount private /run')\n"
    "os.mkdir('/run/nut')\n"
    "if libc.mount(sys.argv[1].encode(), b'/run/nut', None, 4096, None) != 0:\n"
    "    raise OSError(ctypes.get_errno(), 'bind private NUT pid path')\n"
    "os.execv(sys.argv[2], [sys.argv[2], *sys.argv[3:]])\n"
)


@dataclass(frozen=True, slots=True)
class NutBinaries:
    driver: Path
    server: Path
    monitor: Path
    client: Path


@dataclass
class NutSandbox:
    root: Path
    binaries: NutBinaries
    port: int
    processes: list[subprocess.Popen[str]] = field(default_factory=list)
    named_processes: dict[str, subprocess.Popen[str]] = field(default_factory=dict)
    log_handles: list[object] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.conf = self.root / "conf"
        self.state = self.root / "state"
        self.pid = self.root / "pid"
        self.logs = self.root / "logs"
        self.data_file = self.root / "fixture.dev"
        self.shutdown_marker = self.root / "shutdown.marker"
        self.powerdown_flag = self.root / "powerdown.flag"
        self.root.mkdir(mode=0o700)
        for path in (self.conf, self.state, self.pid, self.logs):
            path.mkdir(mode=0o700)
        self._write_shutdown_command()

    @property
    def environment(self) -> dict[str, str]:
        environment = os.environ.copy()
        environment.update(
            {
                "NUT_CONFPATH": str(self.conf),
                "NUT_STATEPATH": str(self.state),
                "NUT_ALTPIDPATH": str(self.pid),
            }
        )
        return environment

    def write_data(self, status: str) -> None:
        self.data_file.write_text(
            "\n".join(
                (
                    "battery.charge: 100",
                    "battery.runtime: 600",
                    "battery.runtime.low: 120",
                    "device.mfr: fixture",
                    "device.model: external-nut-fixture",
                    f"ups.status: {status}",
                    "ups.mfr: fixture",
                    "ups.model: external-nut-fixture",
                )
            )
            + "\n",
            encoding="utf-8",
        )
        self.data_file.chmod(0o600)

    def write_config(self) -> None:
        self._write(
            "ups.conf",
            f"[fixture]\ndriver = dummy-ups\nport = {self.data_file}\ndesc = external fixture\n",
        )
        self._write(
            "upsd.conf",
            f"STATEPATH {self.state}\nLISTEN 127.0.0.1 {self.port}\nMAXAGE 2\n",
        )
        self._write(
            "upsd.users",
            f"[{NUT_USERNAME}]\npassword = {NUT_PASSWORD}\nupsmon primary\n",
        )
        self._write(
            "upsmon.conf",
            "\n".join(
                (
                    f"MONITOR fixture@127.0.0.1:{self.port} 1 {NUT_USERNAME} {NUT_PASSWORD} primary",
                    "MINSUPPLIES 1",
                    "POLLFREQ 1",
                    "POLLFREQALERT 1",
                    "DEADTIME 3",
                    "FINALDELAY 0",
                    "HOSTSYNC 2",
                    f"RUN_AS_USER {self._current_user()}",
                    f"SHUTDOWNCMD {self.root / 'shutdown.sh'}",
                    f"POWERDOWNFLAG {self.powerdown_flag}",
                    "NOTIFYFLAG ONLINE IGNORE",
                    "NOTIFYFLAG ONBATT IGNORE",
                    "NOTIFYFLAG LOWBATT IGNORE",
                    "NOTIFYFLAG FSD IGNORE",
                    "NOTIFYFLAG COMMOK IGNORE",
                    "NOTIFYFLAG COMMBAD IGNORE",
                    "NOTIFYFLAG NOCOMM IGNORE",
                )
            )
            + "\n",
        )
        for path in (self.conf / "ups.conf", self.conf / "upsd.conf", self.conf / "upsmon.conf"):
            path.chmod(0o600)
        (self.conf / "upsd.users").chmod(0o600)

    def start_driver(self) -> None:
        self._spawn("driver", [self.binaries.driver, "-a", "fixture", "-F"])

    def start_server(self) -> None:
        self._spawn("server", [self.binaries.server, "-F"])

    def start_monitor(self) -> None:
        unshare = shutil.which("unshare")
        if unshare is None:
            raise AssertionError("unshare is required to isolate upsmon's compiled PID path")
        self._spawn(
            "monitor",
            [
                unshare,
                "--user",
                "--map-root-user",
                "--mount",
                "--propagation",
                "private",
                "--fork",
                sys.executable,
                "-c",
                _UNSHARE_MONITOR_CODE,
                str(self.pid),
                self.binaries.monitor,
                "-F",
                "-p",
            ],
        )

    def stop_driver(self) -> None:
        process = self.named_processes.get("driver")
        if process is not None:
            self._stop_process(process)

    def query(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.binaries.client, f"fixture@127.0.0.1:{self.port}"],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT_SECONDS,
            check=False,
        )

    def status(self) -> str | None:
        result = self.query()
        for line in result.stdout.splitlines():
            if line.startswith("ups.status:"):
                return line.split(":", 1)[1].strip()
        return None

    def wait_for(self, predicate: Callable[[], bool], description: str) -> None:
        deadline = time.monotonic() + WAIT_SECONDS
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.1)
        raise AssertionError(f"timed out waiting for {description}\n{self.logs_text()}")

    def logs_text(self) -> str:
        chunks = []
        for path in sorted(self.logs.glob("*.log")):
            chunks.append(f"--- {path.name} ---\n{path.read_text(encoding='utf-8')}")
        return "\n".join(chunks)

    def close(self) -> None:
        for process in reversed(self.processes):
            self._stop_process(process)
        for handle in self.log_handles:
            handle.close()  # type: ignore[union-attr]
        self.log_handles.clear()

    def _write_shutdown_command(self) -> None:
        script = self.root / "shutdown.sh"
        script.write_text(
            f"#!/bin/sh\nprintf 'shutdown-called\\n' >> {self.shutdown_marker}\n",
            encoding="utf-8",
        )
        script.chmod(0o700)

    def _write(self, name: str, contents: str) -> None:
        (self.conf / name).write_text(contents, encoding="utf-8")

    def _spawn(self, name: str, command: list[Path | str]) -> None:
        log = (self.logs / f"{name}.log").open("w", encoding="utf-8")
        self.log_handles.append(log)
        process = subprocess.Popen(
            [str(argument) for argument in command],
            env=self.environment,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            text=True,
        )
        self.processes.append(process)
        self.named_processes[name] = process

    @staticmethod
    def _stop_process(process: subprocess.Popen[str]) -> None:
        if process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=2.0)

    @staticmethod
    def _current_user() -> str:
        return os.environ.get("USER") or str(os.getuid())


def _discover_binaries() -> NutBinaries | None:
    candidates = {
        "driver": ("/usr/lib/nut/dummy-ups", "/lib/nut/dummy-ups", "/usr/libexec/nut/dummy-ups"),
        "server": ("/usr/lib/nut/upsd", "/lib/nut/upsd"),
        "monitor": ("/usr/lib/nut/upsmon", "/lib/nut/upsmon"),
        "client": ("/usr/bin/upsc", "/bin/upsc"),
    }
    found: dict[str, Path] = {}
    for name, paths in candidates.items():
        executable = shutil.which(paths[0].split("/")[-1])
        possible = [executable, *paths]
        selected = next(
            (
                Path(path)
                for path in possible
                if path and Path(path).is_file() and os.access(path, os.X_OK)
            ),
            None,
        )
        if selected is None:
            return None
        found[name] = selected
    return NutBinaries(**found)


def _version(binary: Path) -> tuple[int, int, int] | None:
    result = subprocess.run(
        [binary, "-V"],
        capture_output=True,
        text=True,
        timeout=COMMAND_TIMEOUT_SECONDS,
        check=False,
    )
    text = f"{result.stdout}\n{result.stderr}"
    match = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", text)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture
def nut_sandbox(tmp_path: Path) -> Iterator[NutSandbox]:
    binaries = _discover_binaries()
    if binaries is None:
        if os.environ.get("UPS_REQUIRE_NUT") == "1":
            pytest.fail("NUT external fixture binaries are unavailable")
        pytest.skip("NUT external fixture binaries are unavailable")
    versions = {
        name: _version(binary)
        for name, binary in (
            ("driver", binaries.driver),
            ("server", binaries.server),
            ("monitor", binaries.monitor),
            ("client", binaries.client),
        )
    }
    unsupported = {
        name: version
        for name, version in versions.items()
        if version is None or version < (2, 8, 0)
    }
    if unsupported:
        if os.environ.get("UPS_REQUIRE_NUT") == "1":
            pytest.fail(f"external fixture requires NUT >= 2.8.0; observed versions: {versions}")
        pytest.skip(f"external fixture requires NUT >= 2.8.0; observed versions: {versions}")
    sandbox = NutSandbox(tmp_path / "nut-fixture", binaries, _free_port())
    try:
        yield sandbox
    finally:
        sandbox.close()


def _e2e_daemon(sandbox: NutSandbox, observations: tuple) -> MonitorDaemon:
    config = Config(model_dir=sandbox.root, ema_window_sec=1)
    model = ModelOwner.open_runtime(sandbox.root / "model.json", create_if_missing=True)
    exporter = VirtualUpsExporter(virtual_ups_path=sandbox.data_file)
    repository = RuntimeRepository(
        config,
        model,
        on_error=lambda error: exporter.record_channel_error("storage", error),
        clear_error=lambda: exporter.clear_channel_error("storage"),
        restore_recharge=exporter.restore_recharge_start,
    )
    return MonitorDaemon(
        config, RuntimeDependencies(_Telemetry(observations), model, exporter, repository)
    )


@pytest.mark.e2e
def test_e2e_outage_is_recorded_and_virtual_status_recovers(nut_sandbox: NutSandbox) -> None:
    observations = tuple(
        physical_observation(
            status, charge, monotonic_ns=index * 1_000_000_000, wall_offset_sec=index
        )
        for index, (status, charge) in enumerate([("OL", 100), ("OB DISCHRG", 95), ("OL CHRG", 95)])
    )
    daemon = _e2e_daemon(nut_sandbox, observations)
    daemon.start()
    try:
        poll_once(daemon)
        nut_sandbox.write_config()
        nut_sandbox.start_driver()
        nut_sandbox.start_server()
        nut_sandbox.wait_for(lambda: nut_sandbox.status() == "OL", "initial virtual OL")
        poll_once(daemon)
        nut_sandbox.wait_for(lambda: nut_sandbox.status() == "OB DISCHRG", "virtual OB")
        poll_once(daemon)
        nut_sandbox.wait_for(lambda: nut_sandbox.status() == "OL", "recovered virtual OL")
        assert wait_idle(daemon._repository, 3)
    finally:
        daemon.shutdown()
    history = nut_sandbox.root / "history.jsonl"
    assert [json.loads(row)["kind"] for row in history.read_text().splitlines()] == ["blackout"]


@pytest.mark.e2e
def test_e2e_low_reserve_reaches_safe_shutdown(nut_sandbox: NutSandbox) -> None:
    low = replace(physical_observation("OB DISCHRG", 1), battery_voltage_v=10.0)
    daemon = _e2e_daemon(nut_sandbox, (low,))
    daemon.start()
    try:
        poll_once(daemon)
        nut_sandbox.write_config()
        nut_sandbox.start_driver()
        nut_sandbox.start_server()
        nut_sandbox.wait_for(
            lambda: nut_sandbox.status() == "OB DISCHRG LB", "calculated virtual OB LB"
        )
        nut_sandbox.start_monitor()
        nut_sandbox.wait_for(nut_sandbox.shutdown_marker.exists, "safe shutdown marker")
        assert nut_sandbox.shutdown_marker.read_text() == "shutdown-called\n"
        assert nut_sandbox.powerdown_flag.exists()
    finally:
        daemon.shutdown()


def test_dev_ol_then_file_removed_and_driver_dead_is_not_fresh_ol(
    nut_sandbox: NutSandbox,
) -> None:
    nut_sandbox.write_data("OL")
    nut_sandbox.write_config()
    nut_sandbox.start_driver()
    nut_sandbox.start_server()
    nut_sandbox.wait_for(lambda: nut_sandbox.status() == "OL", "initial OL")

    nut_sandbox.data_file.unlink()
    nut_sandbox.wait_for(
        lambda: nut_sandbox.status() == "OL",
        "dummy-once to retain OL after source file unlink",
    )
    nut_sandbox.stop_driver()
    nut_sandbox.wait_for(
        lambda: nut_sandbox.query().returncode != 0,
        "upsd to stop serving the dead dummy driver",
    )
    assert nut_sandbox.status() is None

    nut_sandbox.write_data("OL")
    nut_sandbox.start_driver()
    nut_sandbox.wait_for(
        lambda: nut_sandbox.status() == "OL",
        "dummy driver to return after a fresh source file",
    )


def test_cold_start_without_dev_file_does_not_publish_ol(
    nut_sandbox: NutSandbox,
) -> None:
    nut_sandbox.write_config()
    nut_sandbox.start_driver()
    nut_sandbox.wait_for(
        lambda: nut_sandbox.processes[0].poll() is not None,
        "dummy driver to reject missing cold-start file",
    )
    nut_sandbox.start_server()
    nut_sandbox.wait_for(
        lambda: nut_sandbox.query().returncode != 0,
        "upsd to expose unavailable cold-start driver",
    )
    assert nut_sandbox.status() is None


def test_explicit_ob_lb_reaches_upsmon_and_only_temp_shutdown_marker(
    nut_sandbox: NutSandbox,
) -> None:
    nut_sandbox.write_data("OB LB")
    nut_sandbox.write_config()
    nut_sandbox.start_driver()
    nut_sandbox.start_server()
    nut_sandbox.wait_for(lambda: nut_sandbox.status() == "OB LB", "explicit OB LB")
    nut_sandbox.start_monitor()
    nut_sandbox.wait_for(
        lambda: nut_sandbox.shutdown_marker.exists(),
        "harmless upsmon shutdown command",
    )
    assert nut_sandbox.shutdown_marker.read_text(encoding="utf-8") == "shutdown-called\n"
    assert nut_sandbox.powerdown_flag.exists()
    assert nut_sandbox.powerdown_flag.read_text(encoding="utf-8") == "upsmon-shutdown-file"
    assert (nut_sandbox.pid / "upsmon.pid").is_file()


@pytest.mark.parametrize("component", ["driver", "server"])
def test_driver_loss_and_return_preserves_monitor_safety(
    nut_sandbox: NutSandbox, component: str
) -> None:
    nut_sandbox.write_data("OL")
    nut_sandbox.write_config()
    nut_sandbox.start_driver()
    nut_sandbox.start_server()
    nut_sandbox.wait_for(lambda: nut_sandbox.status() == "OL", "initial status")
    nut_sandbox.start_monitor()
    nut_sandbox.wait_for(lambda: (nut_sandbox.pid / "upsmon.pid").exists(), "monitor startup")
    time.sleep(2)

    nut_sandbox._stop_process(nut_sandbox.named_processes[component])
    nut_sandbox.wait_for(lambda: nut_sandbox.status() is None, f"{component} loss")
    if component == "driver":
        nut_sandbox.start_driver()
    else:
        nut_sandbox.start_server()
    nut_sandbox.wait_for(lambda: nut_sandbox.status() == "OL", f"{component} return")
    assert not nut_sandbox.shutdown_marker.exists()
    assert nut_sandbox.named_processes["monitor"].poll() is None


@pytest.mark.parametrize("initial_status,shutdown_expected", [("OL", False), ("OB", True)])
def test_sustained_driver_loss_depends_on_last_known_power_state(
    nut_sandbox: NutSandbox, initial_status: str, shutdown_expected: bool
) -> None:
    nut_sandbox.write_data(initial_status)
    nut_sandbox.write_config()
    nut_sandbox.start_driver()
    nut_sandbox.start_server()
    nut_sandbox.wait_for(lambda: nut_sandbox.status() == initial_status, "initial status")
    nut_sandbox.start_monitor()
    nut_sandbox.wait_for(lambda: (nut_sandbox.pid / "upsmon.pid").exists(), "monitor startup")
    time.sleep(2)

    nut_sandbox.stop_driver()
    nut_sandbox.wait_for(lambda: nut_sandbox.status() is None, "driver loss")
    if shutdown_expected:
        nut_sandbox.wait_for(nut_sandbox.shutdown_marker.exists, "safe shutdown marker")
    else:
        time.sleep(5)
        assert not nut_sandbox.shutdown_marker.exists()


def test_exporter_loss_recovery_and_expiry_reach_upsmon(
    nut_sandbox: NutSandbox, request: pytest.FixtureRequest
) -> None:
    now = [0.0]
    exporter = VirtualUpsExporter(
        virtual_ups_path=nut_sandbox.data_file,
        max_publication_age_s=30,
        monotonic_clock=lambda: now[0],
    )
    heartbeats: list[float] = []
    daemon = MonitorDaemon(
        Config(model_dir=nut_sandbox.root),
        RuntimeDependencies(Mock(), Mock(), exporter, Mock()),
        clocks=RuntimeClocks(
            monotonic=lambda: now[0],
            notify=lambda message: (
                (heartbeats.append(now[0]) if message == "WATCHDOG=1" else None) or True
            ),
        ),
    )
    daemon.start()
    request.addfinalizer(daemon.shutdown)
    observation = _observation()
    snapshot = _snapshot()
    calculation = replace(
        calculate_safety(
            inputs=SafetyInputs(13.3, 20.0, BlackoutKind.ONLINE, 5), snapshot=snapshot
        ),
        runtime_minutes=44.0,
    )

    def publish_online() -> None:
        exporter.publish(PollPublicationContext(observation, snapshot, calculation, 1.0))

    publish_online()
    assert daemon._notify_iteration(True, False)
    nut_sandbox.write_config()
    nut_sandbox.start_driver()
    nut_sandbox.start_server()
    nut_sandbox.wait_for(lambda: nut_sandbox.status() == "OL", "published OL")
    nut_sandbox.start_monitor()
    nut_sandbox.wait_for(lambda: (nut_sandbox.pid / "upsmon.pid").exists(), "monitor startup")

    now[0] = 36
    exporter.handle_poll_failure(ConnectionError("physical input unavailable"))
    assert daemon._notify_iteration(False, True)
    assert heartbeats[-1] == 36
    assert nut_sandbox.status() == "OL"
    assert not nut_sandbox.shutdown_marker.exists()
    publish_online()
    assert daemon._notify_iteration(True, True)
    for age in (100, 120, 179):
        now[0] = 36 + age
        exporter.handle_poll_failure(ConnectionError("physical input unavailable again"))
        assert daemon._notify_iteration(False, True)
        assert heartbeats[-1] == now[0]
        assert nut_sandbox.status() == "OL"
        assert not nut_sandbox.shutdown_marker.exists()

    assert all(later - earlier < 120 for earlier, later in zip(heartbeats, heartbeats[1:]))

    now[0] = 216
    exporter.handle_poll_failure(ConnectionError("physical input unavailable too long"))
    daemon._notify_iteration(False, True)
    assert heartbeats[-1] == 215
    nut_sandbox.wait_for(lambda: "LB" in (nut_sandbox.status() or ""), "exported low battery")
    nut_sandbox.wait_for(nut_sandbox.shutdown_marker.exists, "safe shutdown marker")
