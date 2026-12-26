from __future__ import annotations

from types import SimpleNamespace

import grpc
import pytest

from nexus.grpc.vfs import zone_runtime_pb2
from nexus.remote.rpc_transport import RPCTransport
from nexus.remote.zone_runtime_client import (
    KernelRpcZoneRuntimePort,
    ZoneRuntimeRecoveryRequired,
    ZoneRuntimeUnavailable,
    receipt_from_raw,
)


class Channel:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict, float]] = []

    def zone_runtime_call(self, method: str, payload: dict, *, timeout_s: float):
        self.calls.append((method, payload, timeout_s))
        if method == "GetRuntimeCapabilities":
            return {
                "data_plane_ready": True,
                "auth": {"armed": True},
                "permission": {"provider_armed": True},
                "capabilities": ["zone-runtime:create", "zone-runtime:status"],
            }
        if method == "GetZoneOperation":
            return {
                "operation_id": payload["operation_id"],
                "status": "COMPLETED",
                "receipt": {
                    "operation_id": payload["operation_id"],
                    "zone_id": "team-alpha",
                    "outcome": "CREATED",
                },
            }
        if method == "ZoneStatus":
            return {
                "zone_id": payload["zone_id"],
                "presence": "RESIDENT",
                "cluster": {"term": "2", "commit_index": "8", "applied_index": "8"},
            }
        return {"zone_id": payload.get("zone_id"), "outcome": "CREATED"}


def test_typed_create_carries_stable_operation_id() -> None:
    channel = Channel()
    runtime = KernelRpcZoneRuntimePort(channel, timeout_s=7)
    receipt = runtime.create_zone(zone_id="team-alpha", ctx={"operation_id": "op-1"})
    assert receipt.ok and receipt.physical_identity == "team-alpha"
    assert channel.calls == [
        (
            "ZoneCreate",
            {
                "operation_id": "op-1",
                "request_hash": 0,
                "zone_id": "team-alpha",
                "peers": [],
            },
            7,
        )
    ]


def test_status_and_capability_readback_are_fail_closed() -> None:
    channel = Channel()
    runtime = KernelRpcZoneRuntimePort(channel)
    status = runtime.zone_status(zone_id="team-alpha", ctx={})
    assert status.ok and status.membership == "RESIDENT"
    assert status.runtime_revision == "2:8:8"
    assert runtime.probe_capabilities(ctx={}) == (
        "zone-runtime:create",
        "zone-runtime:status",
    )


def test_runtime_probe_does_not_duplicate_the_product_rebac_gate() -> None:
    class PreInstallSnapshotChannel(Channel):
        def zone_runtime_call(self, method: str, payload: dict, *, timeout_s: float):
            raw = super().zone_runtime_call(method, payload, timeout_s=timeout_s)
            if method == "GetRuntimeCapabilities":
                raw["permission"] = {}
            return raw

    runtime = KernelRpcZoneRuntimePort(PreInstallSnapshotChannel())
    assert runtime.probe_capabilities(ctx={}) == (
        "zone-runtime:create",
        "zone-runtime:status",
    )


def test_operation_journal_recovers_the_original_receipt() -> None:
    runtime = KernelRpcZoneRuntimePort(Channel())
    receipt = runtime.get_operation(operation_id="op-1", ctx={})
    assert receipt.ok
    assert receipt.physical_identity == "team-alpha"


def test_pending_operation_remains_unknown_and_retryable() -> None:
    class PendingChannel(Channel):
        def zone_runtime_call(self, method: str, payload: dict, *, timeout_s: float):
            if method == "GetZoneOperation":
                return {"operation_id": payload["operation_id"], "status": "PENDING"}
            return super().zone_runtime_call(method, payload, timeout_s=timeout_s)

    runtime = KernelRpcZoneRuntimePort(PendingChannel())
    with pytest.raises(ZoneRuntimeUnavailable, match="PENDING"):
        runtime.get_operation(operation_id="op-1", ctx={})


def test_receipt_needs_an_explicit_success_outcome() -> None:
    assert not receipt_from_raw({"zone_id": "team-alpha"}).ok


class _FakeRpcError(grpc.RpcError):
    def __init__(self, code: grpc.StatusCode, details: str = "") -> None:
        super().__init__(details)
        self._code = code
        self._details = details

    def code(self) -> grpc.StatusCode:
        return self._code

    def details(self) -> str:
        return self._details


@pytest.mark.parametrize("method", ["ZoneCreate", "ZoneJoin"])
@pytest.mark.parametrize("disposition", ["refused", "in-flight", "recovery-required", None])
def test_zone_precondition_trailer_controls_disposition(method, disposition):
    class Precondition(_FakeRpcError):
        def trailing_metadata(self):
            return [("nexus-zone-precondition", disposition)] if disposition else []

    class ChannelWithPrecondition(Channel):
        def zone_runtime_call(self, method, payload, *, timeout_s):
            raise Precondition(grpc.StatusCode.FAILED_PRECONDITION, "same wording for every case")

    port = KernelRpcZoneRuntimePort(ChannelWithPrecondition())
    call = port.create_zone if method == "ZoneCreate" else port.join_zone
    if disposition == "refused":
        receipt = call(zone_id="tenant-a", ctx={"operation_id": "op-1"})
        assert not receipt.ok and receipt.rejected
    else:
        exception = (
            ZoneRuntimeUnavailable if disposition == "in-flight" else ZoneRuntimeRecoveryRequired
        )
        with pytest.raises(exception):
            call(zone_id="tenant-a", ctx={"operation_id": "op-1"})


def test_rejected_journal_verdict_is_deterministic_not_unreachable() -> None:
    class RejectedChannel(Channel):
        def zone_runtime_call(self, method: str, payload: dict, *, timeout_s: float):
            if method == "GetZoneOperation":
                return {
                    "operation_id": payload["operation_id"],
                    "status": "REJECTED",
                    "error": "zone quota exceeded for org",
                }
            return super().zone_runtime_call(method, payload, timeout_s=timeout_s)

    receipt = KernelRpcZoneRuntimePort(RejectedChannel()).get_operation(operation_id="op-1", ctx={})
    assert not receipt.ok
    assert receipt.rejected
    assert receipt.error == "zone quota exceeded for org"


def test_lookup_miss_after_a_lost_mutation_reply_keeps_the_outcome_open():
    class MissingOperation(Channel):
        def zone_runtime_call(self, method, payload, *, timeout_s):
            raise _FakeRpcError(grpc.StatusCode.NOT_FOUND)

    with pytest.raises(ZoneRuntimeUnavailable):
        KernelRpcZoneRuntimePort(MissingOperation()).get_operation(operation_id="op-1", ctx={})


def test_permission_denied_rpc_maps_to_rejected_receipt() -> None:
    class DeniedChannel(Channel):
        def zone_runtime_call(self, method: str, payload: dict, *, timeout_s: float):
            raise _FakeRpcError(grpc.StatusCode.PERMISSION_DENIED, "not a zone member")

    receipt = KernelRpcZoneRuntimePort(DeniedChannel()).create_zone(
        zone_id="team-alpha", ctx={"operation_id": "op-1"}
    )
    assert not receipt.ok
    assert receipt.rejected
    assert "PERMISSION_DENIED" in (receipt.error or "")


def test_unavailable_rpc_and_non_rpc_errors_stay_unknown_retryable() -> None:
    class UnavailableChannel(Channel):
        def zone_runtime_call(self, method: str, payload: dict, *, timeout_s: float):
            raise _FakeRpcError(grpc.StatusCode.UNAVAILABLE, "connection refused")

    class BuggyChannel(Channel):
        def zone_runtime_call(self, method: str, payload: dict, *, timeout_s: float):
            raise TypeError("client-side serialization bug")

    for channel in (UnavailableChannel(), BuggyChannel()):
        with pytest.raises(ZoneRuntimeUnavailable):
            KernelRpcZoneRuntimePort(channel).create_zone(
                zone_id="team-alpha", ctx={"operation_id": "op-1"}
            )


@pytest.mark.parametrize(
    ("method", "kind", "outcome"),
    [("ZoneCreate", "create", "CREATED"), ("ZoneJoin", "join", "JOINED")],
)
def test_rpc_transport_builds_the_typed_mutation_dto(method, kind, outcome) -> None:
    captured = {}

    def mutate(request, *, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return zone_runtime_pb2.ZoneReceipt(
            operation_id=request.mutation.operation_id,
            zone_id=request.zone_id,
            kind=kind,
            outcome=outcome,
        )

    transport = object.__new__(RPCTransport)
    transport._auth_token = "runtime-token"
    transport._timeout = 30.0
    transport._zone_runtime_stub = SimpleNamespace(**{method: mutate})
    runtime = KernelRpcZoneRuntimePort(transport, timeout_s=4)
    ctx = {"operation_id": "op-typed"}
    if method == "ZoneJoin":
        receipt = runtime.join_zone(
            zone_id="team-alpha", peers=["old-seed:2126"], ctx={**ctx, "learner": True}
        )
        assert captured["request"].learner
        assert list(captured["request"].peers) == ["old-seed:2126"]
    else:
        receipt = runtime.create_zone(zone_id="team-alpha", ctx=ctx)

    request = captured["request"]
    assert request.auth_token == "runtime-token"
    assert request.zone_id == "team-alpha"
    assert request.mutation.operation_id == "op-typed"
    assert captured["timeout"] == 4
    assert receipt.ok and receipt.raw["outcome"] == outcome
