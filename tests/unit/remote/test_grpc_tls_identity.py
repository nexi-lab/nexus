"""A remote VFS channel verifies the configured server identity with its own client certificate."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import grpc
import pytest

from nexus.contracts.exceptions import RemoteConnectionError
from nexus.grpc.vfs import vfs_pb2, vfs_pb2_grpc
from nexus.remote.grpc_target import resolve_grpc_target
from nexus.remote.rpc_transport import RPCTransport
from nexus.security.tls.certgen import generate_node_cert, generate_zone_ca, save_pem


@pytest.mark.parametrize(
    ("server_name", "pem_only"),
    [
        (None, False),
        ("nexus-node", False),
        ("other.invalid", False),
        pytest.param(None, True, id="pem-only"),
    ],
)
def test_remote_vfs_peer_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server_name: str | None, pem_only: bool
) -> None:
    ca, issuer = generate_zone_ca("private")
    server_cert, server_key = generate_node_cert(1, "private", ca, issuer, ["nexus-node"])
    client_cert, client_key = generate_node_cert(2, "private", ca, issuer)
    tls = tmp_path / "tls"
    save_pem(tls / "ca.pem", ca)
    save_pem(tls / "node.pem", client_cert)
    save_pem(tls / "node-key.pem", client_key, is_private=True)
    save_pem(tls / "server.pem", server_cert)
    save_pem(tls / "server-key.pem", server_key, is_private=True)

    class Service(vfs_pb2_grpc.NexusVFSServiceServicer):
        def Read(self, request, context):
            assert context.auth_context()["x509_common_name"] == [b"nexus-zone-private-node-2"]
            return vfs_pb2.ReadResponse(content=request.path.encode())

    with ThreadPoolExecutor(max_workers=1) as executor:
        server = grpc.server(executor)
        vfs_pb2_grpc.add_NexusVFSServiceServicer_to_server(Service(), server)
        credentials = grpc.ssl_server_credentials(
            [((tls / "server-key.pem").read_bytes(), (tls / "server.pem").read_bytes())],
            root_certificates=(tls / "ca.pem").read_bytes(),
            require_client_auth=True,
        )
        port = server.add_secure_port("127.0.0.1:0", credentials)
        monkeypatch.setenv("NEXUS_GRPC_TLS", "true")
        monkeypatch.setenv("NEXUS_GRPC_PORT", str(port))
        monkeypatch.setenv("NEXUS_DATA_DIR", str(tmp_path))
        if server_name is None:
            monkeypatch.delenv("NEXUS_TLS_SERVER_NAME", raising=False)
        else:
            monkeypatch.setenv("NEXUS_TLS_SERVER_NAME", server_name)
        address, _, profile = resolve_grpc_target("https://127.0.0.1", trust_local_project=False)
        if pem_only:
            assert profile is not None
            profile = SimpleNamespace(
                ca_pem=profile.ca_pem,
                node_cert_pem=profile.node_cert_pem,
                node_key_pem=profile.node_key_pem,
            )
        server.start()
        try:
            with closing(RPCTransport(address, tls_config=profile, timeout=3)) as transport:
                if server_name == "other.invalid":
                    with pytest.raises(RemoteConnectionError):
                        transport.read("/marker")
                else:
                    assert transport.read("/marker").content == b"/marker"
        finally:
            server.stop(0).wait()
