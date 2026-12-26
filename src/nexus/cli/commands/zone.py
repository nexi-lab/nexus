"""Nexus CLI Zone Commands.

Subcommands:
  Federation (Issue #1326):
    zone create   - Create a new Raft zone
    zone join     - Join an existing zone as Voter
    zone list     - List local zones
    zone mount    - Mount a zone at a path (DT_MOUNT)
    zone unmount  - Remove a mount point

  Portability (Issue #1161):
    zone export   - Export zone data to .nexus bundle
    zone import   - Import zone data from .nexus bundle
    zone inspect  - Inspect a .nexus bundle
    zone validate - Validate a .nexus bundle
"""

import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import click
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table

from nexus.cli.dry_run import add_dry_run_option, dry_run_preview, render_dry_run
from nexus.cli.output import OutputOptions, add_output_options, render_error, render_output
from nexus.cli.timing import CommandTiming
from nexus.cli.utils import (
    REMOTE_API_KEY_OPTION,
    REMOTE_URL_OPTION,
    add_backend_options,
    api_call,
    console,
    get_filesystem,
    handle_error,
)
from nexus.contracts.constants import DEFAULT_GRPC_BIND_ADDR


def _refuse_dropped_local_options(
    ctx: click.Context, *, hostname: str | None, data_dir: str, bind: str
) -> None:
    """M-13: legacy local-ZoneManager flags have no /v2 remote equivalent —
    refuse loudly instead of silently dropping them (a silent drop produced
    exit-0 fake successes for documented flags).

    Only a value the user typed on the COMMAND LINE is refused: env-injected
    values (NEXUS_DATA_DIR and friends) are ambient configuration common in
    docker exec / CI shells, not an explicit request for local behaviour."""
    explicit = lambda name: (  # noqa: E731 - local readability
        ctx.get_parameter_source(name) == click.core.ParameterSource.COMMANDLINE
    )
    unsupported = [
        name
        for name, value, typed in (
            ("--hostname", hostname, explicit("hostname")),
            ("--data-dir", data_dir, explicit("data_dir")),
            ("--bind", bind, explicit("bind")),
        )
        if typed and value
    ]
    if unsupported:
        raise click.UsageError(
            "not supported via the remote zone API: "
            + ", ".join(unsupported)
            + " (the server owns placement)"
        )


@click.group()
def zone() -> None:
    """Zone management — federation and portability.

    Federation commands (create, join, list, mount, unmount) manage
    Raft zones and cross-zone DT_MOUNT points. Requires PyO3 build
    with --features full.

    Portability commands (export, import, inspect, validate) work
    with .nexus bundle files for zone data migration.
    """
    pass


# =========================================================================
# Federation commands (Issue #1326)
# =========================================================================


def _get_zone_manager(
    hostname: str,
    data_dir: str,
    bind_addr: str,
    peers: list[str] | None = None,
) -> Any:
    """Create a ZoneManager from CLI options.

    R20.18.5: Python ZoneManager was deleted — federation is kernel-
    internal now. CLI commands that relied on a direct-open ZoneManager
    (create / join / mount / unmount) now raise a clear error; callers
    should drive zone CRUD via the RPC path through a running server
    process. Export/import flows (R20.17) will reach raft-backed zones
    through the same RPC surface.
    """
    del hostname, data_dir, bind_addr, peers
    raise RuntimeError(
        "Direct-open ZoneManager is no longer available — the Python "
        "shim was deleted in R20.18.5. Drive zone CRUD through the "
        "nexus RPC surface (a running nexus-server) instead."
    )


@zone.command(name="create")
@click.argument("zone_id", type=str)
@click.option(
    "--hostname",
    type=str,
    envvar="NEXUS_HOSTNAME",
    default=None,
    help="This node's hostname (default: socket.gethostname())",
)
@click.option(
    "--data-dir",
    type=click.Path(),
    envvar="NEXUS_DATA_DIR",
    default="./nexus-data/zones",
    show_default=True,
    help="Base directory for zone databases",
)
@click.option(
    "--bind",
    type=str,
    envvar="NEXUS_BIND_ADDR",
    default=DEFAULT_GRPC_BIND_ADDR,
    show_default=True,
    help="gRPC bind address",
)
@click.option(
    "--peers",
    type=str,
    default=None,
    help="Comma-separated peer addresses (format: host:port)",
)
@click.option(
    "--if-not-exists",
    is_flag=True,
    default=False,
    help="Succeed silently if zone already exists",
)
@REMOTE_URL_OPTION
@REMOTE_API_KEY_OPTION
@add_dry_run_option
def create_zone_cmd(
    zone_id: str,
    hostname: str | None,
    data_dir: str,
    bind: str,
    peers: str | None,
    if_not_exists: bool,
    remote_url: str | None,
    remote_api_key: str | None,
    dry_run: bool,
) -> None:
    """Create a new Raft zone.

    Each zone is an independent Raft group with its own redb database.
    All participants are equal Voters (All-Voters model).

    Examples:
        nexus zone create my-zone

        nexus zone create my-zone --hostname nexus-1

        nexus zone create my-zone --dry-run

        nexus zone create my-zone --if-not-exists
    """
    import socket

    if hostname is None:
        hostname = socket.gethostname()
    # M-13: refuse legacy local options the remote API cannot honour.
    if peers:
        raise click.UsageError(
            "--peers is not supported via the remote zone API "
            "(participants join via `nexus zone join`)"
        )
    _refuse_dropped_local_options(
        click.get_current_context(),
        hostname=hostname,
        data_dir=data_dir,
        bind=bind,
    )

    try:
        if dry_run:
            preview = dry_run_preview("zone create", path=zone_id, details={"hostname": hostname})
            render_dry_run(preview)
            return

        try:
            result = api_call(
                remote_url,
                remote_api_key,
                "POST",
                "/v2/zones",
                json_body={"zone_id": zone_id, "display_name": zone_id},
                idempotency_key=f"cli-create-{uuid.uuid4().hex}",
            )
        except Exception as create_err:
            if if_not_exists and (
                "already exists" in str(create_err).lower()
                or "zone_already_exists" in str(create_err).lower()
            ):
                console.print(f"[nexus.success]✓[/nexus.success] Zone already exists: {zone_id}")
                return
            raise

        console.print(f"[nexus.success]Zone '{zone_id}' accepted[/nexus.success]")
        console.print(f"  Operation: {result.get('operation_id', 'unknown')}")
    except Exception as e:
        handle_error(e)


@zone.command(name="join")
@click.argument("zone_id", type=str)
@click.option(
    "--hostname",
    type=str,
    envvar="NEXUS_HOSTNAME",
    default=None,
    help="This node's hostname (default: socket.gethostname())",
)
@click.option(
    "--data-dir",
    type=click.Path(),
    envvar="NEXUS_DATA_DIR",
    default="./nexus-data/zones",
    show_default=True,
    help="Base directory for zone databases",
)
@click.option(
    "--bind",
    type=str,
    envvar="NEXUS_BIND_ADDR",
    default=DEFAULT_GRPC_BIND_ADDR,
    show_default=True,
    help="gRPC bind address",
)
@click.option(
    "--peers",
    type=str,
    default=None,
    help="Original peer addresses when retrying a join that specified them.",
)
@click.option("--idempotency-key", help="Reuse the original key when retrying a join.")
@REMOTE_URL_OPTION
@REMOTE_API_KEY_OPTION
def join_zone_cmd(
    zone_id: str,
    hostname: str | None,
    data_dir: str,
    bind: str,
    peers: str | None,
    idempotency_key: str | None,
    remote_url: str | None,
    remote_api_key: str | None,
) -> None:
    """Join an existing zone as a new Voter.

    The node contacts its configured seeds to request membership from the leader.

    Examples:
        nexus zone join shared-zone
    """
    _refuse_dropped_local_options(
        click.get_current_context(),
        hostname=hostname,
        data_dir=data_dir,
        bind=bind,
    )

    if peers and not idempotency_key:
        raise click.UsageError(
            "New joins use the node's configured seed addresses. To retry an existing join with --peers, supply its original --idempotency-key."
        )
    try:
        peer_list = [p.strip() for p in peers.split(",")] if peers else []
        result = api_call(
            remote_url,
            remote_api_key,
            "POST",
            f"/v2/zones/{zone_id}/joins",
            json_body={"peers": peer_list, "learner": False},
            idempotency_key=idempotency_key or f"cli-join-{uuid.uuid4().hex}",
        )

        console.print(f"[nexus.success]Join accepted for '{zone_id}'[/nexus.success]")
        console.print(f"  Operation: {result.get('operation_id', 'unknown')}")
    except Exception as e:
        handle_error(e)


@zone.command(name="list")
@click.option(
    "--hostname",
    type=str,
    envvar="NEXUS_HOSTNAME",
    default=None,
    help="This node's hostname (default: socket.gethostname())",
)
@click.option(
    "--data-dir",
    type=click.Path(),
    envvar="NEXUS_DATA_DIR",
    default="./nexus-data/zones",
    show_default=True,
    help="Base directory for zone databases",
)
@click.option(
    "--bind",
    type=str,
    envvar="NEXUS_BIND_ADDR",
    default=DEFAULT_GRPC_BIND_ADDR,
    show_default=True,
    help="gRPC bind address",
)
@REMOTE_URL_OPTION
@REMOTE_API_KEY_OPTION
@add_output_options
def list_zones_cmd(
    hostname: str | None,
    data_dir: str,
    bind: str,
    remote_url: str | None,
    remote_api_key: str | None,
    output_opts: OutputOptions,
) -> None:
    """List all local zones on this node.

    Examples:
        nexus zone list
        nexus zone list --json
        nexus zone list --data-dir /var/lib/nexus/zones
    """
    import socket

    if hostname is None:
        hostname = socket.gethostname()

    timing = CommandTiming()

    try:
        # When NEXUS_URL / --remote-url is set we dispatch through the running
        # server — this avoids fighting for the redb lock when a node is live.
        # Kernel-state is owned by the server process; CLI is a thin user-space
        # tool that reads via RPC. Only fall back to direct ZoneManager open
        # for maintenance scenarios (no server running).
        if remote_url:
            with timing.phase("server"):
                # the server pages zones (default limit 50) — follow
                # next_cursor so listings beyond the first page survive
                zones: list[str] = []
                cursor: str | None = None
                while True:
                    query = "/v2/zones"
                    if cursor:
                        query += f"?cursor={cursor}"
                    rpc_data = api_call(remote_url, remote_api_key, "GET", query)
                    zones.extend(z.get("zone_id", "") for z in rpc_data.get("zones", []))
                    cursor = rpc_data.get("next_cursor")
                    if not cursor:
                        break
        else:
            with timing.phase("server"):
                mgr = _get_zone_manager(hostname, data_dir, bind)
                zones = mgr.list_zones()
                mgr.shutdown()

        data = [{"zone_id": z} for z in sorted(zones)] if zones else []

        def _print_human(entries: list[dict[str, Any]]) -> None:
            if not entries:
                console.print("[nexus.muted]No zones found[/nexus.muted]")
                return
            table = Table(title=f"Zones ({hostname})")
            table.add_column("Zone ID", style="nexus.value")
            console.print()
            for entry in entries:
                table.add_row(entry["zone_id"])
            console.print(table)

        render_output(
            data=data, output_opts=output_opts, timing=timing, human_formatter=_print_human
        )
    except Exception as e:
        if output_opts.json_output:
            from nexus.cli.exit_codes import ExitCode

            render_error(
                error=e, output_opts=output_opts, exit_code=ExitCode.GENERAL_ERROR, timing=timing
            )
        else:
            handle_error(e)


@zone.command(name="mount")
@click.argument("mount_path", type=str)
@click.argument("target_zone", type=str)
@click.option(
    "--parent-zone",
    type=str,
    default="default",
    show_default=True,
    help="Zone containing the mount point",
)
@click.option(
    "--hostname",
    type=str,
    envvar="NEXUS_HOSTNAME",
    default=None,
    help="This node's hostname (default: socket.gethostname())",
)
@click.option(
    "--data-dir",
    type=click.Path(),
    envvar="NEXUS_DATA_DIR",
    default="./nexus-data/zones",
    show_default=True,
    help="Base directory for zone databases",
)
@click.option(
    "--bind",
    type=str,
    envvar="NEXUS_BIND_ADDR",
    default=DEFAULT_GRPC_BIND_ADDR,
    show_default=True,
    help="gRPC bind address",
)
@REMOTE_URL_OPTION
@REMOTE_API_KEY_OPTION
@add_dry_run_option
def mount_zone_cmd(
    mount_path: str,
    target_zone: str,
    parent_zone: str,
    hostname: str | None,
    data_dir: str,
    bind: str,
    remote_url: str | None,
    remote_api_key: str | None,
    dry_run: bool,
) -> None:
    """Mount a zone at a path (DT_MOUNT).

    Creates a cross-zone mount point. Files under MOUNT_PATH will
    be routed to TARGET_ZONE's metadata store.

    NFS-style semantics: rejects if MOUNT_PATH already exists (no shadow).

    Examples:
        nexus zone mount /shared team-zone

        nexus zone mount /projects/alice alice-zone --parent-zone root

        nexus zone mount /shared team-zone --dry-run
    """
    _refuse_dropped_local_options(
        click.get_current_context(),
        hostname=hostname,
        data_dir=data_dir,
        bind=bind,
    )

    try:
        if dry_run:
            preview = dry_run_preview(
                "zone mount",
                path=mount_path,
                details={"target_zone": target_zone, "parent_zone": parent_zone},
            )
            render_dry_run(preview)
            return

        result = api_call(
            remote_url,
            remote_api_key,
            "POST",
            "/v2/zone-mounts",
            json_body={
                "parent_zone_id": parent_zone,
                "target_zone_id": target_zone,
                "path": mount_path,
            },
            idempotency_key=f"cli-mount-{uuid.uuid4().hex}",
        )

        console.print(
            f"[nexus.success]Mount of '{target_zone}' at '{mount_path}' in zone "
            f"'{parent_zone}' accepted (async)[/nexus.success]"
        )
        console.print("  Track it with: nexus zone wait <operation_id>")

        console.print(f"  Operation: {result.get('operation_id', 'unknown')}")
    except Exception as e:
        handle_error(e)


@zone.command(name="unmount")
@click.argument("mount_path", type=str)
@click.option(
    "--parent-zone",
    type=str,
    default="default",
    show_default=True,
    help="Zone containing the mount point",
)
@click.option(
    "--hostname",
    type=str,
    envvar="NEXUS_HOSTNAME",
    default=None,
    help="This node's hostname (default: socket.gethostname())",
)
@click.option(
    "--data-dir",
    type=click.Path(),
    envvar="NEXUS_DATA_DIR",
    default="./nexus-data/zones",
    show_default=True,
    help="Base directory for zone databases",
)
@click.option(
    "--bind",
    type=str,
    envvar="NEXUS_BIND_ADDR",
    default=DEFAULT_GRPC_BIND_ADDR,
    show_default=True,
    help="gRPC bind address",
)
@REMOTE_URL_OPTION
@REMOTE_API_KEY_OPTION
@add_dry_run_option
def unmount_zone_cmd(
    mount_path: str,
    parent_zone: str,
    hostname: str | None,
    data_dir: str,
    bind: str,
    remote_url: str | None,
    remote_api_key: str | None,
    dry_run: bool,
) -> None:
    """Remove a mount point (DT_MOUNT).

    Examples:
        nexus zone unmount /shared

        nexus zone unmount /projects/alice --parent-zone root

        nexus zone unmount /shared --dry-run
    """
    _refuse_dropped_local_options(
        click.get_current_context(),
        hostname=hostname,
        data_dir=data_dir,
        bind=bind,
    )

    try:
        if dry_run:
            preview = dry_run_preview(
                "zone unmount",
                path=mount_path,
                details={"parent_zone": parent_zone},
            )
            render_dry_run(preview)
            return

        # L-11: the server pages mounts (default limit 50) — follow
        # next_cursor until the target is found or the listing is exhausted.
        mount = None
        cursor = None
        while mount is None:
            query = f"/v2/zone-mounts?zone_id={parent_zone}"
            if cursor:
                query += f"&cursor={cursor}"
            listing = api_call(remote_url, remote_api_key, "GET", query)
            mount = next(
                (
                    item
                    for item in listing.get("mounts", [])
                    if item.get("parent_zone_id") == parent_zone and item.get("path") == mount_path
                ),
                None,
            )
            cursor = listing.get("next_cursor")
            if mount is None and not cursor:
                break
        if mount is None:
            raise RuntimeError(f"No mount at {parent_zone}:{mount_path}")
        result = api_call(
            remote_url,
            remote_api_key,
            "DELETE",
            f"/v2/zone-mounts/{mount['mount_id']}",
            idempotency_key=f"cli-unmount-{uuid.uuid4().hex}",
        )

        console.print(
            f"[nexus.success]Unmount of '{mount_path}' from zone '{parent_zone}' "
            "accepted (async)[/nexus.success]"
        )
        console.print("  Track it with: nexus zone wait <operation_id>")

        console.print(f"  Operation: {result.get('operation_id', 'unknown')}")
    except Exception as e:
        handle_error(e)


@zone.command(name="wait")
@click.argument("operation_id", type=str)
@REMOTE_URL_OPTION
@REMOTE_API_KEY_OPTION
def wait_operation_cmd(
    operation_id: str,
    remote_url: str | None,
    remote_api_key: str | None,
) -> None:
    """Poll a zone operation until it settles.

    L-11: the zone surface accepts mutations asynchronously (202 + operation);
    without a polling command the caller could not observe progress.
    """
    import time as _time

    try:
        deadline = _time.monotonic() + 120.0
        while True:
            op = api_call(remote_url, remote_api_key, "GET", f"/v2/zone-operations/{operation_id}")
            state = str(op.get("state") or "")
            console.print(f"operation {operation_id}: {state} ({op.get('step', '')})")
            if state == "waiting_dependency" and not op.get("retryable") and op.get("error"):
                raise RuntimeError(f"operation {operation_id} needs operator action: {op['error']}")
            if state == "succeeded" or (state == "failed" and not op.get("retryable")):
                if state == "failed":
                    raise RuntimeError(f"operation {operation_id} failed: {op.get('error')}")
                return
            if _time.monotonic() > deadline:
                raise RuntimeError(f"operation {operation_id} not settled in 120s")
            _time.sleep(1.0)
    except Exception as e:
        handle_error(e)


@zone.command(name="export")
@click.argument("zone_id", type=str)
@click.option(
    "-o",
    "--output",
    required=True,
    type=click.Path(dir_okay=False),
    help="Output path for .nexus bundle",
)
@click.option(
    "--include-content/--no-content",
    default=True,
    help="Include file content blobs (default: yes)",
)
@click.option(
    "--include-permissions/--no-permissions",
    default=True,
    help="Include ReBAC permissions (default: yes)",
)
@click.option(
    "--include-embeddings/--no-embeddings",
    default=False,
    help="Include vector embeddings (default: no)",
)
@click.option(
    "--include-deleted/--no-deleted",
    default=False,
    help="Include soft-deleted files (default: no)",
)
@click.option(
    "-p",
    "--path-prefix",
    default=None,
    help="Only export paths starting with this prefix",
)
@click.option(
    "--after",
    default=None,
    help="Only export files modified after this time (ISO format: 2025-01-01T00:00:00)",
)
@click.option(
    "--compression",
    type=click.IntRange(1, 9),
    default=6,
    help="Compression level 1-9 (default: 6)",
)
@click.option(
    "--include-mounts/--no-mounts",
    default=False,
    help="Include mount configurations (secrets are redacted; default: no, Issue #4083)",
)
@add_backend_options
def export_zone(
    zone_id: str,
    output: str,
    include_content: bool,
    include_permissions: bool,
    include_embeddings: bool,
    include_deleted: bool,
    path_prefix: str | None,
    after: str | None,
    compression: int,
    include_mounts: bool,
    remote_url: str | None,
    remote_api_key: str | None,
) -> None:
    """Export zone data to a portable .nexus bundle.

    Creates a complete export of zone data including:
    - File metadata (paths, timestamps, versions)
    - Content blobs (actual file data)
    - Permissions (ReBAC tuples)
    - Embeddings (optional)

    Examples:
        nexus zone export acme-corp -o /backup/acme.nexus

        nexus zone export acme-corp -o /backup/acme.nexus --path-prefix /workspace/

        nexus zone export acme-corp -o /backup/acme.nexus --after 2025-01-01T00:00:00
    """
    try:
        # Parse after time if provided
        after_time = None
        if after:
            try:
                after_time = datetime.fromisoformat(after)
                if after_time.tzinfo is None:
                    after_time = after_time.replace(tzinfo=UTC)
            except ValueError:
                console.print(f"[nexus.error]Error:[/nexus.error] Invalid date format: {after}")
                console.print("Use ISO format: 2025-01-01T00:00:00")
                sys.exit(1)
        # Normalise output path (absolute, no suffix munging — honor
        # whatever the caller passed).
        output_path = Path(output)
        if not output_path.is_absolute():
            output_path = output_path.resolve()

        # Prefer the server-side RPC when a remote URL is available.
        # Running the exporter locally requires direct access to the
        # zone's redb file, which is already held open by the running
        # server (docker + production). The RPC executes
        # ZoneExportService on the server — same process that owns the
        # metastore — and writes the bundle to a path the server can
        # see. Docker E2E test shares `/tmp` between CLI + server
        # containers; production deployments use a mounted backup
        # volume.
        from nexus.cli.config import resolve_connection
        from nexus.cli.utils import rpc_call

        resolved = resolve_connection(
            remote_url=remote_url,
            remote_api_key=remote_api_key,
        )
        console.print(f"[nexus.value]Exporting zone:[/nexus.value] {zone_id}")
        console.print(f"[nexus.path]Output:[/nexus.path] {output_path}")
        if resolved.is_remote:
            data = rpc_call(
                resolved.url,
                resolved.api_key,
                "federation_export_zone",
                zone_id=zone_id,
                output_path=str(output_path),
                include_content=include_content,
                include_permissions=include_permissions,
                include_embeddings=include_embeddings,
                include_deleted=include_deleted,
                path_prefix=path_prefix,
                include_mounts=include_mounts,
            )
            table = Table(title="Export Complete")
            table.add_column("Metric", style="nexus.value")
            table.add_column("Value", style="nexus.success")
            table.add_row("Files exported", f"{data.get('file_count', 0):,}")
            table.add_row("Total size", f"{data.get('total_size_bytes', 0):,} bytes")
            table.add_row("Bundle ID", str(data.get("bundle_id", ""))[:8] + "...")
            if include_mounts:
                table.add_row("Mounts exported", f"{data.get('mount_count', 0):,}")
            table.add_row("Output", str(output_path))
            console.print(table)
            return

        # Local-only path: load a bare kernel (only safe when no server
        # holds the redb open). Kept for offline snapshot workflows.
        import asyncio as _asyncio

        from nexus.bricks.portability import ZoneExportOptions, ZoneExportService

        nx: Any = _asyncio.run(get_filesystem(remote_url, remote_api_key))
        options = ZoneExportOptions(
            output_path=output_path,
            include_content=include_content,
            include_permissions=include_permissions,
            include_embeddings=include_embeddings,
            include_deleted=include_deleted,
            path_prefix=path_prefix,
            after_time=after_time if after else None,
            compression_level=compression,
            include_mounts=include_mounts,
        )

        # MountManager is built locally so the offline path can carry
        # mount configs alongside file data (Issue #4083). Only required
        # when --include-mounts is set; otherwise leave the service
        # without one to preserve back-compat.
        mount_manager = None
        if include_mounts:
            from nexus.bricks.mount.metastore_mount_store import MetastoreMountStore
            from nexus.bricks.mount.mount_manager import MountManager

            mount_manager = MountManager(MetastoreMountStore(nx))

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=console,
        ) as progress:
            task = progress.add_task("Exporting...", total=None)

            def update_progress(current: int, total: int) -> None:
                progress.update(task, description=f"Exporting... ({current}/{total} files)")

            service = ZoneExportService(cast(Any, nx), mount_manager=mount_manager)
            manifest = service.export_zone(zone_id, options, update_progress)

        nx.close()
        table = Table(title="Export Complete")
        table.add_column("Metric", style="nexus.value")
        table.add_column("Value", style="nexus.success")
        table.add_row("Files exported", f"{manifest.file_count:,}")
        table.add_row("Total size", f"{manifest.total_size_bytes:,} bytes")
        table.add_row("Content blobs", f"{manifest.content_blob_count:,}")
        table.add_row("Permissions", f"{manifest.permission_count:,}")
        table.add_row("Bundle ID", manifest.bundle_id[:8] + "...")
        if include_mounts:
            table.add_row("Mounts exported", f"{manifest.mount_count:,}")
        table.add_row("Output", str(output_path))
        if output_path.exists():
            table.add_row("Bundle size", f"{output_path.stat().st_size:,} bytes")
        console.print(table)

    except Exception as e:
        handle_error(e)


@zone.command(name="import")
@click.argument("bundle_path", type=click.Path(exists=True))
@click.option(
    "-t",
    "--target-zone",
    "--zone-id",
    "target_zone",
    default=None,
    help="Remap to different zone ID (default: preserve original)",
)
@click.option(
    "--conflict",
    type=click.Choice(["skip", "overwrite", "merge", "fail"]),
    default="skip",
    help="How to handle existing files (default: skip)",
)
@click.option(
    "--preserve-timestamps/--no-timestamps",
    default=True,
    help="Preserve original timestamps (default: yes)",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Preview changes without applying",
)
@click.option(
    "--import-permissions/--no-permissions",
    default=True,
    help="Import ReBAC permissions (default: yes)",
)
@click.option(
    "--path-remap",
    multiple=True,
    help="Path prefix remapping (format: old=new), can be repeated",
)
@click.option(
    "--mount-override",
    multiple=True,
    help=(
        "Re-inject a redacted mount field (format: MOUNT_ID:FIELD=VALUE), "
        "can be repeated. Required for any field the bundle redacted. "
        "Issue #4083."
    ),
)
@click.option(
    "--mount-overrides-file",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help=(
        "JSON file with mount overrides. Shape: "
        '{"<mount_id>": {"<field>": "<value>", ...}, ...}. '
        "Merges under any --mount-override flags (file values win on conflict)."
    ),
)
@click.option(
    "--restore-mounts/--no-restore-mounts",
    default=True,
    help="Restore mounts from bundle (default: yes; bundle without mounts.jsonl is unaffected)",
)
@add_backend_options
def import_zone(
    bundle_path: str,
    target_zone: str | None,
    conflict: str,
    preserve_timestamps: bool,
    dry_run: bool,
    import_permissions: bool,
    path_remap: tuple[str, ...],
    mount_override: tuple[str, ...],
    mount_overrides_file: str | None,
    restore_mounts: bool,
    remote_url: str | None,
    remote_api_key: str | None,
) -> None:
    """Import zone data from a .nexus bundle.

    Restores zone data including:
    - File metadata (paths, timestamps, versions)
    - Content blobs (actual file data)
    - Permissions (ReBAC tuples)

    Examples:
        nexus zone import /backup/acme.nexus

        nexus zone import /backup/acme.nexus --target-zone new-acme

        nexus zone import /backup/acme.nexus --conflict overwrite

        nexus zone import /backup/acme.nexus --path-remap /old/=/new/

        nexus zone import /backup/acme.nexus --dry-run
    """
    try:
        # Parse path remappings
        path_prefix_remap: dict[str, str] = {}
        for remap in path_remap:
            if "=" not in remap:
                console.print(
                    f"[nexus.error]Error:[/nexus.error] Invalid path remap format: {remap}"
                )
                console.print("Use format: old=new (e.g., --path-remap /old/=/new/)")
                sys.exit(1)
            old, new = remap.split("=", 1)
            path_prefix_remap[old] = new

        # Parse mount overrides — accumulate from --mount-override flags
        # first, then merge --mount-overrides-file on top (file wins on
        # collision). Per-flag format is MOUNT_ID:FIELD=VALUE so a single
        # override targets one field; the file form is a structured JSON
        # for multi-field overrides without one flag per field.
        #
        # SECURITY: --mount-override puts secret values in argv, which
        # leaks them via shell history, ps aux, audit logs, and CLI
        # telemetry before they reach the server. Warn loudly and
        # recommend --mount-overrides-file (which can carry strict file
        # permissions) for any real credential. The flag remains
        # supported for tests, scripts, and short-lived rotation keys.
        if mount_override:
            console.print(
                "[nexus.warning]Warning:[/nexus.warning] --mount-override puts "
                "credentials in argv (visible in shell history, ps aux, audit "
                "logs). For production secrets, prefer --mount-overrides-file "
                "with restrictive file permissions (chmod 600)."
            )
        mount_overrides: dict[str, dict[str, str]] = {}
        for override in mount_override:
            try:
                mid_field, value = override.split("=", 1)
                mid, field = mid_field.split(":", 1)
            except ValueError:
                console.print(
                    f"[nexus.error]Error:[/nexus.error] Invalid mount override format: {override}"
                )
                console.print("Use format: MOUNT_ID:FIELD=VALUE")
                sys.exit(1)
            mount_overrides.setdefault(mid, {})[field] = value
        if mount_overrides_file:
            import json as _json

            try:
                file_data = _json.loads(Path(mount_overrides_file).read_text())
            except Exception as exc:
                console.print(
                    f"[nexus.error]Error:[/nexus.error] Cannot parse {mount_overrides_file}: {exc}"
                )
                sys.exit(1)
            if not isinstance(file_data, dict):
                console.print(
                    f"[nexus.error]Error:[/nexus.error] "
                    f"{mount_overrides_file} must be a JSON object "
                    "(shape: {mount_id: {field: value}})"
                )
                sys.exit(1)
            for mid, fields in file_data.items():
                if not isinstance(fields, dict):
                    console.print(
                        f"[nexus.error]Error:[/nexus.error] "
                        f"mount_overrides[{mid!r}] must be an object "
                        "of field-name -> value"
                    )
                    sys.exit(1)
                mount_overrides.setdefault(mid, {}).update(fields)

        # Same remote-first routing as `nexus zone export` — lets a
        # running server own the write path to its live metastore
        # instead of the CLI trying to open the zone's redb in a
        # separate process.
        from nexus.cli.config import resolve_connection
        from nexus.cli.utils import rpc_call

        resolved = resolve_connection(
            remote_url=remote_url,
            remote_api_key=remote_api_key,
        )
        bundle_abs = str(Path(bundle_path).resolve())
        console.print(f"[nexus.path]Importing from:[/nexus.path] {bundle_abs}")
        if target_zone:
            console.print(f"[nexus.value]Target zone:[/nexus.value] {target_zone}")
        console.print(f"[nexus.value]Conflict mode:[/nexus.value] {conflict}")
        if resolved.is_remote:
            if dry_run:
                console.print("[nexus.warning]DRY RUN not supported via RPC yet[/nexus.warning]")
                sys.exit(2)
            data = rpc_call(
                resolved.url,
                resolved.api_key,
                "federation_import_zone",
                bundle_path=bundle_abs,
                target_zone=target_zone,
                conflict=conflict,
                preserve_timestamps=preserve_timestamps,
                import_permissions=import_permissions,
                path_prefix_remap=path_prefix_remap,
                restore_mounts=restore_mounts,
                mount_overrides=mount_overrides or None,
            )
            table = Table(title="Import Complete")
            table.add_column("Metric", style="nexus.value")
            table.add_column("Value", style="nexus.success")
            table.add_row("Files created", f"{data.get('files_created', 0):,}")
            table.add_row("Files updated", f"{data.get('files_updated', 0):,}")
            table.add_row("Files skipped", f"{data.get('files_skipped', 0):,}")
            table.add_row("Files failed", f"{data.get('files_failed', 0):,}")
            table.add_row("Permissions imported", f"{data.get('permissions_imported', 0):,}")
            console.print(table)

            # Surface mount-restore errors over the wire. Without this,
            # the CLI prints "Import Complete" even when mount restore
            # silently failed for half the bundle (Issue #4083 review).
            errors = data.get("errors") or []
            warnings = data.get("warnings") or []
            for w in warnings[:5]:
                console.print(f"[nexus.warning]warning:[/nexus.warning] {w}")
            non_info_errors = [e for e in errors if e.get("error_type") != "info"]
            if non_info_errors:
                console.print()
                console.print("[nexus.error]Errors:[/nexus.error]")
                for e in non_info_errors[:10]:
                    console.print(f"  - {e.get('path', '?')}: {e.get('message', '')}")
                if len(non_info_errors) > 10:
                    console.print(f"  ... and {len(non_info_errors) - 10} more")
                sys.exit(1)
            return

        # Local-only path kept for offline snapshot restore.
        import asyncio as _asyncio

        from nexus.bricks.portability import ConflictMode, ZoneImportOptions, ZoneImportService

        nx: Any = _asyncio.run(get_filesystem(remote_url, remote_api_key))

        # Configure import options
        conflict_mode = ConflictMode(conflict)
        options = ZoneImportOptions(
            bundle_path=Path(bundle_path),
            target_zone_id=target_zone,
            conflict_mode=conflict_mode,
            preserve_timestamps=preserve_timestamps,
            dry_run=dry_run,
            import_permissions=import_permissions,
            path_prefix_remap=path_prefix_remap,
            restore_mounts=restore_mounts,
            mount_overrides=mount_overrides or None,
        )

        # MountManager for offline restore (Issue #4083). Constructed
        # only when the caller opted into mount restore so existing
        # offline-snapshot workflows keep working unchanged.
        mount_manager = None
        if restore_mounts:
            from nexus.bricks.mount.metastore_mount_store import MetastoreMountStore
            from nexus.bricks.mount.mount_manager import MountManager

            mount_manager = MountManager(MetastoreMountStore(nx))

        # Show import configuration
        console.print(f"[nexus.path]Importing from:[/nexus.path] {bundle_path}")
        if target_zone:
            console.print(f"[nexus.value]Target zone:[/nexus.value] {target_zone}")
        console.print(f"[nexus.value]Conflict mode:[/nexus.value] {conflict}")
        if dry_run:
            console.print("[nexus.warning]DRY RUN - no changes will be made[/nexus.warning]")

        # Run import with progress
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=console,
        ) as progress:
            task = progress.add_task("Importing...", total=None)

            def update_progress(current: int, total: int, phase: str) -> None:
                progress.update(task, description=f"Importing {phase}... ({current}/{total})")

            service = ZoneImportService(cast(Any, nx), mount_manager=mount_manager)
            result = service.import_zone(options, update_progress)

        nx.close()

        # Show results
        console.print()
        table = Table(title="Import Complete" if result.success else "Import Failed")
        table.add_column("Metric", style="nexus.value")
        table.add_column("Value", style="nexus.success" if result.success else "nexus.error")

        table.add_row("Files created", f"{result.files_created:,}")
        table.add_row("Files updated", f"{result.files_updated:,}")
        table.add_row("Files skipped", f"{result.files_skipped:,}")
        table.add_row("Files failed", f"{result.files_failed:,}")
        table.add_row("", "")
        table.add_row("Content blobs imported", f"{result.content_blobs_imported:,}")
        table.add_row("Content blobs skipped", f"{result.content_blobs_skipped:,}")
        table.add_row("", "")
        table.add_row("Permissions imported", f"{result.permissions_imported:,}")
        table.add_row("Paths remapped", f"{result.paths_remapped:,}")
        table.add_row("", "")
        table.add_row("Duration", f"{result.duration_seconds:.2f}s")

        console.print(table)

        # Show errors if any
        if result.errors:
            console.print()
            console.print("[nexus.error]Errors:[/nexus.error]")
            for error in result.errors[:10]:  # Show first 10 errors
                console.print(f"  - {error.path}: {error.message}")
            if len(result.errors) > 10:
                console.print(f"  ... and {len(result.errors) - 10} more errors")
            sys.exit(1)

        # Show warnings if any
        if result.warnings:
            console.print()
            console.print("[nexus.warning]Warnings:[/nexus.warning]")
            for warning in result.warnings[:5]:
                console.print(f"  - {warning}")
            if len(result.warnings) > 5:
                console.print(f"  ... and {len(result.warnings) - 5} more warnings")

        if result.success:
            console.print()
            console.print("[nexus.success]✓ Import completed successfully[/nexus.success]")

    except Exception as e:
        handle_error(e)


@zone.command(name="inspect")
@click.argument("bundle_path", type=click.Path(exists=True))
def inspect_bundle_cmd(bundle_path: str) -> None:
    """Inspect a .nexus bundle and show its contents.

    Examples:
        nexus zone inspect /backup/acme.nexus
    """
    try:
        from nexus.bricks.portability import inspect_bundle

        info = inspect_bundle(bundle_path)

        table = Table(title=f"Bundle: {Path(bundle_path).name}")
        table.add_column("Property", style="nexus.value")
        table.add_column("Value", style="nexus.success")

        table.add_row("Bundle ID", info["bundle_id"][:8] + "...")
        table.add_row("Format Version", info["format_version"])
        table.add_row("Nexus Version", info["nexus_version"])
        table.add_row("Source Zone", info["source_zone_id"])
        table.add_row("Source Instance", info["source_instance"])
        table.add_row("Export Time", info["export_timestamp"])
        table.add_row("", "")
        table.add_row("File Count", f"{info['file_count']:,}")
        table.add_row("Total Size", f"{info['total_size_bytes']:,} bytes")
        table.add_row("Content Blobs", f"{info['content_blob_count']:,}")
        table.add_row("Permissions", f"{info['permission_count']:,}")
        table.add_row("", "")
        table.add_row("Include Content", str(info["include_content"]))
        table.add_row("Include Permissions", str(info["include_permissions"]))
        table.add_row("Include Embeddings", str(info["include_embeddings"]))
        table.add_row("", "")
        table.add_row("Files in Bundle", f"{info['bundle_files']:,}")

        console.print(table)

    except Exception as e:
        handle_error(e)


@zone.command(name="validate")
@click.argument("bundle_path", type=click.Path(exists=True))
def validate_bundle_cmd(bundle_path: str) -> None:
    """Validate a .nexus bundle integrity.

    Checks:
    - Manifest exists and is valid
    - Required files are present
    - Checksums match

    Examples:
        nexus zone validate /backup/acme.nexus
    """
    try:
        from nexus.bricks.portability import validate_bundle

        console.print(f"[nexus.path]Validating:[/nexus.path] {bundle_path}")

        is_valid, errors = validate_bundle(bundle_path)

        if is_valid:
            console.print("[nexus.success]✓ Bundle is valid[/nexus.success]")
        else:
            console.print("[nexus.error]✗ Bundle validation failed:[/nexus.error]")
            for error in errors:
                console.print(f"  - {error}")
            sys.exit(1)

    except Exception as e:
        handle_error(e)
