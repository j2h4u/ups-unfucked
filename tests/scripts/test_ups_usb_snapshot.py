import subprocess
from pathlib import Path

from scripts import ups_usb_snapshot as usb


def test_snapshot_collects_matching_devices_and_driver(tmp_path, monkeypatch):
    sys_usb = tmp_path / "sys"
    dev_usb = tmp_path / "dev"
    proc = tmp_path / "proc"
    for port, product in (("1-2", "0501"), ("1-3", "0501"), ("1-4", "ffff")):
        path = sys_usb / port
        path.mkdir(parents=True)
        for name, value in (
            ("idVendor", "0764"),
            ("idProduct", product),
            ("busnum", "1"),
            ("devnum", "5"),
        ):
            (path / name).write_text(value)
    node = dev_usb / "001" / "005"
    node.parent.mkdir(parents=True)
    node.touch(mode=0o640)
    status = proc / "123" / "status"
    status.parent.mkdir(parents=True)
    status.write_text("Uid:\t1 2 3 4\nGid:\t5 6 7 8\nGroups:\t9 10\n")
    monkeypatch.setattr(usb, "SYS_USB", sys_usb)
    monkeypatch.setattr(usb, "DEV_USB", dev_usb)
    monkeypatch.setattr(usb, "PROC", proc)

    def run(args, **kwargs):
        assert kwargs["timeout"] == 2
        value = "123\n" if args[0] == "systemctl" else "user::rw-\n"
        return subprocess.CompletedProcess(args, 0, value, "")

    monkeypatch.setattr(usb.subprocess, "run", run)
    result = usb.snapshot()
    assert result["utc"].endswith("+00:00")
    assert result["driver"] == {
        "status": "ok",
        "pid": 123,
        "effective_uid": 2,
        "effective_gid": 6,
        "groups": [9, 10],
    }
    devices = result["usb"]["devices"]
    assert [device["port"] for device in devices] == ["1-2", "1-3"]
    assert devices[0]["node"]["mode"] == "0o640"
    assert devices[0]["node"]["acl"]["value"] == "user::rw-"


def test_absent_and_inaccessible_are_distinct(tmp_path, monkeypatch):
    monkeypatch.setattr(usb, "SYS_USB", tmp_path / "missing")
    assert usb._devices() == {"status": "absent"}
    monkeypatch.setattr(Path, "iterdir", lambda self: (_ for _ in ()).throw(PermissionError()))
    assert usb._devices() == {"status": "inaccessible"}
    monkeypatch.setattr(usb, "DEV_USB", tmp_path)
    assert usb._node("1", "2")["status"] == "absent"
    monkeypatch.setattr(Path, "stat", lambda self: (_ for _ in ()).throw(PermissionError()))
    assert usb._node("1", "2")["status"] == "inaccessible"


def test_commands_timeout_and_missing_process(tmp_path, monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 2)

    monkeypatch.setattr(usb.subprocess, "run", timeout)
    assert usb._driver() == {"status": "timeout"}
    monkeypatch.setattr(usb, "_command", lambda args: {"status": "ok", "value": "123"})
    monkeypatch.setattr(usb, "PROC", tmp_path)
    assert usb._driver() == {"status": "absent", "pid": 123}
