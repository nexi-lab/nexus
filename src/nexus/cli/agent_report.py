"""Compose point-in-time facts from the Node operator and configured receiver observers."""

from collections import defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from itertools import batched
from pathlib import Path, PurePosixPath
from subprocess import DEVNULL, PIPE, TimeoutExpired, run
from typing import Annotated, Literal, Self, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    field_validator,
    model_validator,
)

Name = Annotated[str, Field(min_length=1)]
Argv = Annotated[list[Name], Field(min_length=1)]


class ReportConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    presence_zone: Name
    node_config: Name
    operator_argv: Argv = ["node", "runtime/bin/nexus-node-operator.mjs"]
    peers: list[Name] = []
    receiver_observers: dict[Name, Argv] = {}
    expected_agents: list[Name] = []
    agents_mount: str = "/agents"

    def operator(self, operation: str, *args: str) -> list[str]:
        return [*self.operator_argv, operation, self.node_config, *args]

    @field_validator("agents_mount")
    @classmethod
    def validate_mount(cls, path: str) -> str:
        if not _absolute_path(path):
            raise ValueError("agents_mount must be a canonical absolute VFS path")
        return path


def _absolute_path(value: str) -> bool:
    path = PurePosixPath(value)
    return path.root == "/" and ".." not in path.parts and str(path) == value


class Observation(BaseModel):
    model_config = ConfigDict(strict=True)


class Registration(Observation):
    endpoint: Name
    agentNames: list[Name]


class RuntimeAgent(Observation):
    agent: Name
    presence: Literal["online", "unknown"]


class RuntimeNode(Observation):
    endpoint: Name
    observedAt: Name
    registryId: Name
    agents: list[RuntimeAgent]


class UnavailableNode(Observation):
    endpoint: Name
    observedAt: Name
    error: Name


class Presence(Observation):
    zone: Name
    nodes: Annotated[list[UnavailableNode | RuntimeNode], Field(min_length=1)]


class Build(Observation):
    version: Name
    gitSha: Name | None = None


class Receiver(Observation):
    actor: Name
    threadId: Name
    state: Name
    receiverAttached: StrictBool | None
    inputOwner: Literal["session", "client"] | None = None
    build: Build | None = None

    @model_validator(mode="after")
    def retain_current_receiver_facts(self) -> Self:
        # Older observers can include the previous connection's input owner.
        if self.receiverAttached is not True:
            self.inputOwner = None
            self.build = None
        return self


class Owner(Observation):
    observedAt: Name
    state: Name
    agents: list[Receiver]


class Mount(Observation):
    zone: Name
    mountPath: Name
    targetSubtree: Name

    @field_validator("mountPath", "targetSubtree")
    @classmethod
    def validate_path(cls, value: str) -> str:
        if not _absolute_path(value):
            raise ValueError("invalid mount path")
        return value


class Mounts(Observation):
    endpoint: Name
    mounts: list[Mount]


class Lock(Observation):
    key: Name
    unexpiredHolders: Annotated[int, Field(ge=0)]


class Occupancy(Observation):
    zone: Name
    endpoint: Name
    observedAtUnixSecs: Annotated[int, Field(gt=0)]
    locks: list[Lock]


T = TypeVar("T", bound=Observation)


class SourceUnavailable(Exception):
    """Public diagnostic that contains no command line or process output."""


def _read(argv: list[str], schema: type[T], *, cwd: Path, partial: bool = False) -> T:
    try:
        result = run(
            argv, cwd=cwd, stdin=DEVNULL, stdout=PIPE, stderr=DEVNULL, timeout=20, check=False
        )
    except TimeoutExpired:
        raise SourceUnavailable("timed_out") from None
    except (OSError, ValueError):
        raise SourceUnavailable("could_not_start") from None
    if result.returncode and not (partial and result.returncode == 1 and result.stdout):
        raise SourceUnavailable("unavailable") from None
    try:
        value = schema.model_validate_json(result.stdout)
    except ValidationError:
        raise SourceUnavailable("invalid_response") from None
    if result.returncode and not (
        isinstance(value, Presence) and any(isinstance(n, UnavailableNode) for n in value.nodes)
    ):
        raise SourceUnavailable("incomplete_response")
    return value


def _seat_keys(
    config: ReportConfig, actors: list[str], mounts: Mounts
) -> dict[str, list[tuple[str, str]]]:
    """Resolve public receiver paths against the manifest sampled from this seed."""
    routes = sorted(mounts.mounts, key=lambda m: len(m.mountPath), reverse=True)
    if len({r.mountPath for r in routes}) != len(routes):
        raise SourceUnavailable("ambiguous_mounts")
    keys: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for agent in actors:
        if "/" in agent or "\x00" in agent or agent in {".", ".."}:
            continue
        public = PurePosixPath(config.agents_mount, agent, "receiver.lock")
        for route in routes:
            if public.is_relative_to(route.mountPath):
                key = PurePosixPath(route.targetSubtree, public.relative_to(route.mountPath))
                keys[route.zone].append((agent, str(key)))
                break
    return keys


def _observe_seats(
    config: ReportConfig, roster: list[str], manifest: Mounts, failures: list[dict], *, cwd: Path
) -> dict[str, dict]:
    groups = _seat_keys(config, roster, manifest)
    unresolved = len(roster) - sum(map(len, groups.values()))
    if unresolved:
        failures.append({"source": "seats", "reason": "unresolved_zone_path", "count": unresolved})
    seats = {}
    for zone, group in groups.items():
        for entries in batched(group, 64):
            paths = [path for _, path in entries]
            try:
                occupancy = _read(
                    config.operator("observe-locks", zone, *paths), Occupancy, cwd=cwd
                )
                if occupancy.zone != zone or [lock.key for lock in occupancy.locks] != paths:
                    raise SourceUnavailable("invalid_scope")
                for (agent, _), lock in zip(entries, occupancy.locks, strict=True):
                    seats[agent] = {
                        "holders": lock.unexpiredHolders,
                        "endpoint": occupancy.endpoint,
                        "zone": zone,
                        "key": lock.key,
                        "observedAtUnixSecs": occupancy.observedAtUnixSecs,
                    }
            except SourceUnavailable as exc:
                failures.append(
                    {
                        "source": "seats",
                        "zone": zone,
                        "firstAgent": entries[0][0],
                        "lastAgent": entries[-1][0],
                        "reason": str(exc),
                    }
                )
    return seats


def collect(config: ReportConfig, *, cwd: Path) -> dict:
    failures: list[dict] = []
    hosts: dict[str, dict] = {}
    nodes: dict[str, dict] = {}
    online: dict[str, list[str]] = defaultdict(list)
    receivers: dict[str, list[dict]] = defaultdict(list)
    registered: set[str] | None = None
    registration: dict | None = None
    manifest: Mounts | None = None
    seats: dict[str, dict] = {}
    actors = set(config.expected_agents)
    with ThreadPoolExecutor(max_workers=6) as threads:
        sources: list[tuple[str, str, Future[Observation]]] = [
            (
                "registrations",
                "",
                threads.submit(
                    _read, config.operator("list-registered-agents"), Registration, cwd=cwd
                ),
            ),
            (
                "runtime",
                "",
                threads.submit(
                    _read,
                    config.operator("list-runtime-presence", config.presence_zone, *config.peers),
                    Presence,
                    cwd=cwd,
                    partial=True,
                ),
            ),
            (
                "mounts",
                "",
                threads.submit(_read, config.operator("list-zone-mounts"), Mounts, cwd=cwd),
            ),
        ]
        sources.extend(
            ("receiver", name, threads.submit(_read, argv, Owner, cwd=cwd))
            for name, argv in config.receiver_observers.items()
        )
        for source, name, task in sources:
            try:
                sample = task.result()
                if isinstance(sample, Registration):
                    registered = set(sample.agentNames)
                    actors.update(registered)
                    registration = {
                        "endpoint": sample.endpoint,
                        "receivedAt": datetime.now(UTC).isoformat(),
                    }
                elif isinstance(sample, Presence):
                    endpoints = {node.endpoint for node in sample.nodes}
                    if sample.zone != config.presence_zone or len(endpoints) != len(sample.nodes):
                        raise SourceUnavailable("invalid_scope")
                    for missing in sorted(set(config.peers) - endpoints):
                        failures.append(
                            {"source": source, "endpoint": missing, "reason": "not_reported"}
                        )
                    for node in sample.nodes:
                        nodes[node.endpoint] = {"observedAt": node.observedAt}
                        if isinstance(node, UnavailableNode):
                            failures.append(
                                {
                                    "source": source,
                                    "endpoint": node.endpoint,
                                    "reason": "unavailable",
                                }
                            )
                            continue
                        nodes[node.endpoint]["registryId"] = node.registryId
                        for runtime in node.agents:
                            actors.add(runtime.agent)
                            if runtime.presence == "online":
                                online[runtime.agent].append(node.endpoint)
                elif isinstance(sample, Owner):
                    hosts[name] = {"observedAt": sample.observedAt, "state": sample.state}
                    if sample.state != "observing":
                        failures.append(
                            {"source": source, "observer": name, "reason": "owner_not_ready"}
                        )
                    for row in sample.agents:
                        actors.add(row.actor)
                        receivers[row.actor].append(
                            {"observer": name, **row.model_dump(exclude={"actor"})}
                        )
                elif isinstance(sample, Mounts):
                    manifest = sample
            except SourceUnavailable as exc:
                failures.append(
                    {"source": source, **({"observer": name} if name else {}), "reason": str(exc)}
                )

    roster = sorted(actors)
    if manifest and roster:
        try:
            seats = _observe_seats(config, roster, manifest, failures, cwd=cwd)
        except SourceUnavailable as exc:
            failures.append({"source": "mounts", "reason": str(exc)})
    return {
        "presenceZone": config.presence_zone,
        "registration": registration,
        "mountEndpoint": manifest.endpoint if manifest else None,
        "runtimeNodes": nodes,
        "receiverObservers": hosts,
        "failures": failures,
        "agents": [
            {
                "agent": agent,
                "registered": agent in registered if registered is not None else None,
                "presence": "online" if agent in online else "unknown",
                "onlineAt": online.get(agent, []),
                "receivers": receivers.get(agent, []),
                "seat": seats.get(agent),
            }
            for agent in roster
        ],
    }
