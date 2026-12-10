"""Real CLI and child-process boundaries for the read-only fleet report."""

import json
import shutil
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from nexus.cli.main import main

# Each child may only return a prearranged read. A successful mutation or an
# extra invocation would leave an unexpected operation in the journal.
PROBE = """
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
operation = sys.argv[2]
with (root / "calls").open("a") as stream:
    stream.write(json.dumps(sys.argv[2:]) + "\\n")
spec = json.loads((root / "samples.json").read_text())
if operation == "observe-locks":
    keys = sys.argv[5:]
    if spec.get("fail_first_batch") and "/agents/actor-000/receiver.lock" in keys:
        sys.exit(1)
    print(json.dumps(dict(zone=sys.argv[4], endpoint="leader", observedAtUnixSecs=7,
        locks=[dict(key=k, unexpiredHolders=int(k == "/mounted/a/receiver.lock")) for k in keys])))
else:
    code, body = spec[operation]
    print(json.dumps(body))
    print("private diagnostic canary", file=sys.stderr)
    sys.exit(code)
"""


def report(tmp_path: Path, samples: dict, **options: object) -> tuple[int, dict, list]:
    script = tmp_path / "probe with spaces.py"
    script.write_text(PROBE)
    (tmp_path / "samples.json").write_text(json.dumps(samples))
    probe = [sys.executable, str(script), str(tmp_path)]
    config = tmp_path / "deployment.json"
    config.write_text(
        json.dumps(
            {
                "presence_zone": "z",
                "operator_argv": probe,
                "node_config": "private.json",
                "receiver_observers": {
                    name: [*probe, name] for name in samples if name.startswith("owner-")
                },
                **options,
            }
        )
    )
    result = CliRunner().invoke(main, ["agent", "report", str(config)], catch_exceptions=False)
    assert "private diagnostic canary" not in result.output
    return (
        result.exit_code,
        json.loads(result.output),
        [json.loads(s) for s in (tmp_path / "calls").read_text().splitlines()],
    )


def test_partial_sources_and_mounted_paths(tmp_path: Path) -> None:
    obs = {
        "actor": "a",
        "threadId": "t",
        "state": "delivery_blocked",
        "receiverAttached": True,
        "inputOwner": "client",
        "build": {"version": "1"},
    }
    samples = {
        "list-registered-agents": [0, {"endpoint": "seed", "agentNames": ["a", "b"]}],
        "list-runtime-presence": [
            1,
            {
                "zone": "z",
                "nodes": [
                    {
                        "endpoint": "seed",
                        "observedAt": "now",
                        "registryId": "r",
                        "agents": [{"agent": "a", "presence": "online"}],
                    },
                    {"endpoint": "peer", "observedAt": "now", "error": "failed"},
                ],
            },
        ],
        "list-zone-mounts": [
            0,
            {
                "endpoint": "seed",
                "mounts": [
                    {"zone": "mailboxes", "mountPath": "/agents", "targetSubtree": "/mounted"},
                    {"zone": "other", "mountPath": "/agents/b", "targetSubtree": "/"},
                ],
            },
        ],
        "owner-one": [0, {"state": "observing", "observedAt": "then", "agents": [obs]}],
        "owner-two": [
            0,
            {
                "state": "observing",
                "observedAt": "later",
                "agents": [{**obs, "threadId": "t2", "build": None}],
            },
        ],
        "owner-down": [1, {}],
    }
    code, body, calls = report(tmp_path, samples, peers=["peer"], expected_agents=["c"])
    assert code == 1
    a, b, c = body["agents"]
    assert a["agent"] == "a" and a["registered"] and a["presence"] == "online"
    assert [(r["observer"], r["receiverAttached"]) for r in a["receivers"]] == [
        ("owner-one", True),
        ("owner-two", True),
    ]
    assert a["receivers"][0]["inputOwner"] == "client"
    assert a["receivers"][0]["build"]["version"] == "1"
    assert a["receivers"][1]["build"] is None
    assert a["seat"]["holders"] == 1 and a["seat"]["endpoint"] == "leader"
    assert a["seat"]["zone"] == "mailboxes" and body["presenceZone"] == "z"
    assert b["seat"]["zone"] == "other" and b["seat"]["key"] == "/receiver.lock"
    assert b["presence"] == "unknown" and b["registered"]
    assert c["registered"] is False and c["seat"]["holders"] == 0
    assert {f["reason"] for f in body["failures"]} == {"unavailable"}
    assert len(calls) == len(samples) + 2


@pytest.mark.parametrize("attachment", [False, None])
def test_unavailable_quorum_preserves_receiver_evidence(
    tmp_path: Path, attachment: bool | None
) -> None:
    samples = {
        key: [1, {}]
        for key in ("list-registered-agents", "list-runtime-presence", "list-zone-mounts")
    }
    samples["owner-local"] = [
        0,
        {
            "observedAt": "now",
            "state": "observing",
            "agents": [
                {
                    "actor": "a",
                    "threadId": "t",
                    "receiverAttached": attachment,
                    "inputOwner": "client",
                    "build": {"version": "previous"},
                    "state": "delivery_blocked",
                }
            ],
        },
    ]
    code, body, calls = report(tmp_path, samples)
    assert code == 1 and len(calls) == 4
    (row,) = body["agents"]
    assert row["registered"] is None and row["presence"] == "unknown" and row["seat"] is None
    assert row["receivers"][0]["state"] == "delivery_blocked"
    assert row["receivers"][0]["receiverAttached"] is attachment
    assert row["receivers"][0]["inputOwner"] is None
    assert row["receivers"][0]["build"] is None


def test_confirmed_empty_snapshot_and_cloud_only(tmp_path: Path) -> None:
    samples = {
        "list-registered-agents": [0, {"endpoint": "seed", "agentNames": []}],
        "list-runtime-presence": [
            0,
            {
                "zone": "z",
                "nodes": [
                    {"endpoint": "seed", "observedAt": "now", "registryId": "r", "agents": []}
                ],
            },
        ],
        "list-zone-mounts": [0, {"endpoint": "seed", "mounts": []}],
    }
    code, body, calls = report(tmp_path, samples)
    assert code == 0 and body["agents"] == [] and body["failures"] == [] and len(calls) == 3


def test_later_seat_batch_survives_failure(tmp_path: Path) -> None:
    agents = [f"actor-{i:03}" for i in range(65)]
    samples = {
        "fail_first_batch": True,
        "list-registered-agents": [0, {"endpoint": "seed", "agentNames": agents}],
        "list-runtime-presence": [
            0,
            {
                "zone": "z",
                "nodes": [
                    {"endpoint": "seed", "observedAt": "now", "registryId": "r", "agents": []}
                ],
            },
        ],
        "list-zone-mounts": [
            0,
            {"endpoint": "seed", "mounts": [{"zone": "z", "mountPath": "/", "targetSubtree": "/"}]},
        ],
    }
    code, body, calls = report(tmp_path, samples)
    assert code == 1 and len(calls) == 5 and len(body["agents"]) == 65
    assert all(a["seat"] is None for a in body["agents"][:-1])
    assert body["agents"][-1]["seat"]["holders"] == 0


def test_missing_mount_keeps_online_actor_without_reading_guessed_key(tmp_path: Path) -> None:
    samples = {
        "list-registered-agents": [0, {"endpoint": "seed", "agentNames": ["a"]}],
        "list-runtime-presence": [
            0,
            {
                "zone": "z",
                "nodes": [
                    {
                        "endpoint": "seed",
                        "observedAt": "now",
                        "registryId": "r",
                        "agents": [{"agent": "a", "presence": "online"}],
                    }
                ],
            },
        ],
        "list-zone-mounts": [
            0,
            {
                "endpoint": "seed",
                "mounts": [{"zone": "z", "mountPath": "/agents-old", "targetSubtree": "/"}],
            },
        ],
    }
    code, body, calls = report(tmp_path, samples)
    (row,) = body["agents"]
    assert code == 1 and len(calls) == 3
    assert row["registered"] and row["presence"] == "online" and row["seat"] is None
    assert body["failures"] == [{"source": "seats", "reason": "unresolved_zone_path", "count": 1}]


def test_default_operator_uses_packaged_runtime_beside_config(tmp_path: Path) -> None:
    if shutil.which("node") is None:
        pytest.skip("Node.js is required to execute the operator")
    deployment = tmp_path / "operator installation"
    entry = deployment / "runtime/bin/nexus-node-operator.mjs"
    entry.parent.mkdir(parents=True)
    entry.write_text(
        """import { readFileSync } from "node:fs";
const [operation, config] = process.argv.slice(2);
const { endpoint } = JSON.parse(readFileSync(config, "utf8"));
const samples = {
  "list-registered-agents": {endpoint, agentNames: []},
  "list-runtime-presence": {zone: "root", nodes: [{endpoint, observedAt: "now", registryId: "r", agents: []}]},
  "list-zone-mounts": {endpoint, mounts: []}
};
console.log(JSON.stringify(samples[operation]));
"""
    )
    (deployment / "node.json").write_text(json.dumps({"endpoint": "seed"}))
    config = deployment / "deployment.json"
    config.write_text(json.dumps({"presence_zone": "root", "node_config": "node.json"}))

    result = CliRunner().invoke(main, ["agent", "report", str(config)], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["failures"] == [] and body["registration"]["endpoint"] == "seed"
