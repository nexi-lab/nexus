from __future__ import annotations

from click.testing import CliRunner

from nexus.cli.commands import zone as zone_module


def test_create_uses_public_v2_api(monkeypatch) -> None:
    calls = []

    def fake_call(remote_url, remote_api_key, method, path, **kwargs):
        calls.append((remote_url, remote_api_key, method, path, kwargs))
        return {"operation_id": "op-1"}

    monkeypatch.setattr(zone_module, "api_call", fake_call)
    result = CliRunner().invoke(
        zone_module.zone,
        ["create", "team-alpha", "--remote-url", "http://localhost:2026"],
    )
    assert result.exit_code == 0, result.output
    assert calls[0][2:4] == ("POST", "/v2/zones")
    assert calls[0][4]["json_body"]["zone_id"] == "team-alpha"


def test_join_uses_configured_seeds_and_preserves_explicit_retry(monkeypatch) -> None:
    calls = []

    def fake_call(remote_url, remote_api_key, method, path, **kwargs):
        calls.append(kwargs)
        return {"operation_id": "op-join"}

    monkeypatch.setattr(zone_module, "api_call", fake_call)
    runner = CliRunner()
    cmd = ["join", "team-alpha", "--remote-url", "http://localhost:2026"]
    assert runner.invoke(zone_module.zone, cmd).exit_code == 0
    assert calls[0]["json_body"] == {"peers": [], "learner": False}
    old = cmd + ["--peers", "host:2126"]
    assert runner.invoke(zone_module.zone, old).exit_code == 2
    assert len(calls) == 1
    assert runner.invoke(zone_module.zone, old + ["--idempotency-key", "original"]).exit_code == 0
    assert calls[1]["idempotency_key"] == "original"
    assert calls[1]["json_body"]["peers"] == ["host:2126"]


def test_mount_and_unmount_use_operation_api(monkeypatch) -> None:
    calls = []

    def fake_call(remote_url, remote_api_key, method, path, **kwargs):
        calls.append((method, path, kwargs))
        if method == "GET":
            return {
                "mounts": [
                    {
                        "mount_id": "mount-1",
                        "parent_zone_id": "root",
                        "target_zone_id": "team-alpha",
                        "path": "/shared",
                    }
                ]
            }
        return {"operation_id": "op-1"}

    monkeypatch.setattr(zone_module, "api_call", fake_call)
    runner = CliRunner()
    mounted = runner.invoke(
        zone_module.zone,
        [
            "mount",
            "/shared",
            "team-alpha",
            "--parent-zone",
            "root",
            "--remote-url",
            "http://localhost:2026",
        ],
    )
    assert mounted.exit_code == 0, mounted.output
    unmounted = runner.invoke(
        zone_module.zone,
        [
            "unmount",
            "/shared",
            "--parent-zone",
            "root",
            "--remote-url",
            "http://localhost:2026",
        ],
    )
    assert unmounted.exit_code == 0, unmounted.output
    assert [(method, path) for method, path, _ in calls] == [
        ("POST", "/v2/zone-mounts"),
        ("GET", "/v2/zone-mounts?zone_id=root"),
        ("DELETE", "/v2/zone-mounts/mount-1"),
    ]


def test_wait_keeps_polling_through_retryable_failures(monkeypatch) -> None:
    """A failed-but-retryable operation is mid-retry, not terminal: wait
    must keep polling instead of reporting it as the final failure."""
    poll = [
        {"state": "running", "step": "zone.mount", "retryable": True},
        {
            "state": "failed",
            "step": "zone.mount",
            "retryable": True,
            "error": {"code": "ZONE_RUNTIME_UNAVAILABLE"},
        },
        {"state": "succeeded", "step": "zone.mount.read-back", "retryable": False},
    ]

    def fake_call(remote_url, remote_api_key, method, path, **kwargs):
        return poll.pop(0)

    monkeypatch.setattr(zone_module, "api_call", fake_call)
    result = CliRunner().invoke(
        zone_module.zone,
        ["wait", "op-1", "--remote-url", "http://localhost:2026"],
    )
    assert result.exit_code == 0, result.output
    assert "succeeded" in result.output


def test_wait_reports_a_terminal_failure(monkeypatch) -> None:
    def fake_call(remote_url, remote_api_key, method, path, **kwargs):
        return {
            "state": "failed",
            "step": "zone.mount",
            "retryable": False,
            "error": {"code": "ZONE_RUNTIME_REJECTED", "message": "nope"},
        }

    monkeypatch.setattr(zone_module, "api_call", fake_call)
    result = CliRunner().invoke(
        zone_module.zone,
        ["wait", "op-1", "--remote-url", "http://localhost:2026"],
    )
    assert result.exit_code != 0
    assert "operation op-1 failed" in result.output


def test_wait_surfaces_operator_recovery_without_polling_again(monkeypatch) -> None:
    def held(*args, **kwargs):
        return {
            "state": "waiting_dependency",
            "step": "runtime-recovery-required",
            "retryable": False,
            "error": {
                "code": "ZONE_RUNTIME_RECOVERY_REQUIRED",
                "message": "recover original membership",
            },
        }

    monkeypatch.setattr(zone_module, "api_call", held)
    result = CliRunner().invoke(
        zone_module.zone, ["wait", "op-1", "--remote-url", "http://localhost:2026"]
    )
    assert result.exit_code != 0 and "recover original membership" in result.output
