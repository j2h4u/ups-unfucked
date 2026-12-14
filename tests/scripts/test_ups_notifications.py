import json
from types import SimpleNamespace

from scripts import ups_notifications as notifications


def test_observe_is_disabled_without_service_opt_in(tmp_path, monkeypatch):
    monkeypatch.setattr(notifications, "STATE_DIR", tmp_path / "state")
    monkeypatch.delenv("UPS_NOTIFICATIONS", raising=False)
    notifications.observe("loss")
    assert not notifications.STATE_DIR.exists()


def test_loss_is_deduplicated_until_recovery(tmp_path, monkeypatch):
    monkeypatch.setattr(notifications, "STATE_DIR", tmp_path)
    monkeypatch.setenv("UPS_NOTIFICATIONS", "1")
    sent = []
    monkeypatch.setattr(
        notifications.subprocess, "Popen", lambda command, **_kwargs: sent.append(command)
    )
    notifications.observe("loss")
    notifications.observe("loss")
    notifications.observe("recovery")
    notifications.observe("loss")
    assert len(sent) == 2
    assert sent[0][3] == "loss"


def test_rtc_result_and_subsequent_boot_once(tmp_path, monkeypatch):
    monkeypatch.setattr(notifications, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(notifications, "RTC_RESULT", tmp_path / "result")
    monkeypatch.setattr(notifications, "BOOT_ID", tmp_path / "boot")
    sent = []
    monkeypatch.setattr(notifications, "_send", lambda *args: sent.append(args))
    record = {
        "reason": "telemetry_loss",
        "boot_id": "first",
        "attempted_at": "now",
        "result": "error",
        "wake_at": None,
    }
    notifications.RTC_RESULT.write_text(json.dumps(record))
    notifications.BOOT_ID.write_text("first")
    notifications.result_event()
    notifications.result_event()
    notifications.BOOT_ID.write_text("second")
    notifications.result_event()
    notifications.result_event()
    assert [event[0] for event in sent] == ["shutdown", "boot"]
    assert "не установлен" in sent[0][2]


def test_unavailable_sender_does_not_escape(tmp_path, monkeypatch):
    monkeypatch.setattr(notifications, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(notifications, "RTC_RESULT", tmp_path / "result")
    monkeypatch.setattr(notifications, "BOOT_ID", tmp_path / "boot")
    notifications.BOOT_ID.write_text("first")
    notifications.RTC_RESULT.write_text(
        json.dumps(
            {
                "reason": "telemetry_loss",
                "boot_id": "first",
                "attempted_at": "now",
                "result": "armed",
                "wake_at": "later",
            }
        )
    )

    def fail(*_args):
        raise OSError("unavailable")

    monkeypatch.setattr(notifications, "_send", fail)
    notifications.result_event()


def test_sender_uses_stable_id_and_current_status(monkeypatch):
    sent = []
    sender = SimpleNamespace(build_notification_sender=lambda _config: sent.append)
    monkeypatch.setattr(notifications.importlib, "import_module", lambda _name: sender)
    monkeypatch.setattr(notifications, "_status", lambda: "OL")
    notifications._send("boot", "incident", "")
    notifications._send("boot", "incident", "")
    assert sent[0]["request_id"] == sent[1]["request_id"]
    assert sent[0]["message"] == "Текущее состояние ИБП: OL."
    assert sent[0]["source"] == "ups"


def test_new_boot_clears_previous_loss(tmp_path, monkeypatch):
    monkeypatch.setattr(notifications, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(notifications, "BOOT_ID", tmp_path / "boot")
    notifications.BOOT_ID.write_text("first")
    assert notifications._reserve("loss", "one")
    assert not notifications._reserve("loss", "two")
    notifications.BOOT_ID.write_text("second")
    assert notifications._reserve("loss", "three")
