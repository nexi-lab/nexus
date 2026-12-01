from types import SimpleNamespace

import grpc
import pytest

from nexus.grpc.vfs import vfs_pb2, vfs_pb2_grpc
from nexus.server.lifespan.vfs_grpc import VFSGrpcServicer


@pytest.mark.asyncio
async def test_typed_read_forwards_the_file_offset() -> None:
    payload = b"abcdefghijklmnop"

    class Files:
        def sys_read(self, path: str, *, offset: int = 0) -> bytes:
            assert path == "/file"
            return payload[offset:]

    state = SimpleNamespace(nexus_fs=Files(), subscription_manager=None)
    server = grpc.aio.server()
    vfs_pb2_grpc.add_NexusVFSServiceServicer_to_server(
        VFSGrpcServicer(SimpleNamespace(state=state)), server
    )
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    try:
        async with grpc.aio.insecure_channel(f"127.0.0.1:{port}") as channel:
            client = vfs_pb2_grpc.NexusVFSServiceStub(channel)
            for offset in (0, 3, len(payload), len(payload) + 1, 2**64 - 1):
                reply = await client.Read(vfs_pb2.ReadRequest(path="/file", offset=offset))
                assert not reply.is_error, reply.error_payload
                assert reply.content == payload[offset:]
                assert reply.size == len(payload[offset:])
    finally:
        await server.stop(None)
