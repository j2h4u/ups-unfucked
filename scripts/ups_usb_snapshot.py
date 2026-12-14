"""Read-only USB and driver evidence for a failed physical UPS poll."""

import stat
import subprocess
from datetime import UTC, datetime
from pathlib import Path

SYS_USB = Path("/sys/bus/usb/devices")
DEV_USB = Path("/dev/bus/usb")
PROC = Path("/proc")


def _error(exc: OSError) -> dict[str, object]:
    if isinstance(exc, FileNotFoundError):
        return {"status": "absent"}
    if isinstance(exc, PermissionError):
        return {"status": "inaccessible"}
    return {"status": "error", "errno": exc.errno}


def _command(args: list[str]) -> dict[str, object]:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=2, check=False)
    except OSError as exc:
        return _error(exc)
    except subprocess.TimeoutExpired:
        return {"status": "timeout"}
    if result.returncode:
        return {"status": "error", "returncode": result.returncode}
    return {"status": "ok", "value": result.stdout.strip()}


def _node(bus: str, device: str) -> dict[str, object]:
    path = DEV_USB / f"{int(bus):03d}" / f"{int(device):03d}"
    try:
        info = path.stat()
    except OSError as exc:
        return {"path": str(path), **_error(exc)}
    return {
        "path": str(path),
        "status": "ok",
        "mode": oct(stat.S_IMODE(info.st_mode)),
        "uid": info.st_uid,
        "gid": info.st_gid,
        "acl": _command(["getfacl", "--numeric", "--absolute-names", str(path)]),
    }


def _devices() -> dict[str, object]:
    try:
        paths = sorted(SYS_USB.iterdir())
    except OSError as exc:
        return _error(exc)
    devices: list[dict[str, object]] = []
    errors: list[dict[str, object]] = []
    for path in paths:
        try:
            vendor = (path / "idVendor").read_text().strip().lower()
            product = (path / "idProduct").read_text().strip().lower()
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append({"port": path.name, **_error(exc)})
            continue
        if (vendor, product) != ("0764", "0501"):
            continue
        item: dict[str, object] = {"port": path.name}
        try:
            bus = (path / "busnum").read_text().strip()
            device = (path / "devnum").read_text().strip()
            item.update({"bus": int(bus), "device": int(device), "node": _node(bus, device)})
        except OSError as exc:
            item.update(_error(exc))
        except ValueError:
            item.update({"status": "invalid_bus_or_device"})
        devices.append(item)
    return {"status": "ok", "devices": devices, "errors": errors}


def _driver() -> dict[str, object]:
    result = _command(
        ["systemctl", "show", "nut-driver@cyberpower.service", "--property=MainPID", "--value"]
    )
    if result["status"] != "ok":
        return result
    try:
        pid = int(str(result["value"]))
    except ValueError:
        return {"status": "invalid_pid"}
    if pid <= 0:
        return {"status": "absent", "pid": pid}
    try:
        lines = (PROC / str(pid) / "status").read_text().splitlines()
    except OSError as exc:
        return {"pid": pid, **_error(exc)}
    fields = {
        key: value.split()
        for line in lines
        if ":" in line
        for key, value in [line.split(":", 1)]
        if key in {"Uid", "Gid", "Groups"}
    }
    try:
        return {
            "status": "ok",
            "pid": pid,
            "effective_uid": int(fields["Uid"][1]),
            "effective_gid": int(fields["Gid"][1]),
            "groups": [int(group) for group in fields["Groups"]],
        }
    except (KeyError, IndexError, ValueError):
        return {"status": "invalid_process_status", "pid": pid}


def snapshot() -> dict[str, object]:
    """Capture only the matching UPS USB nodes and the NUT driver's identity."""
    return {"utc": datetime.now(UTC).isoformat(), "usb": _devices(), "driver": _driver()}
