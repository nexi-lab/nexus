# Observing agents in a deployment

Run `nexus agent report deployment.json` on an operator host to read the selected attendance zone's runtime inventories, the seats on the published mailbox mounts, the control zone's permanent names, and the receiver observers you select. The command writes one JSON document to stdout. Exit status 1 with a document means some sources failed. Start with its `failures` list and retain the verified rows.

Install Node.js 18 or later. In the directory containing `deployment.json`, install the versioned Node client from the Nexus VFS release channel. Version 0.8.15 includes `list-registered-agents`, `list-runtime-presence`, `list-zone-mounts` and `observe-locks`.

```sh
npm install --save-exact https://sudowork-runtime-1309794936.cos.accelerate.myqcloud.com/nexus-vfs/clients/node/0.8.15/nexus-ai-fs-vfs-client-0.8.15.tgz
```

Keep `package.json` and `package-lock.json` with the deployment. Run `npm ci` in that directory to install the same operator and dependencies on another host.

Choose a seed that publishes the federation mounts for the agents' public paths. Create an owner-only `operator.json` with that endpoint and the paths to the operator's mTLS credentials.

```json
{
  "endpoint": "seed.example:2126",
  "tls": {
    "ca": "/path/to/ca.pem",
    "cert": "/path/to/node.pem",
    "key": "/path/to/node-key.pem"
  }
}
```

In `deployment.json`, set `presence_zone` to the zone where agents publish attendance. Each mailbox mount declaration selects the zone for its seat query. The zone leader must support lock observation for the report to return a holder count. During a rolling upgrade, an older leader can leave `seat` unknown even when every runtime registry responds.

```json
{
  "presence_zone": "root",
  "node_config": "operator.json",
  "operator_argv": ["node", "node_modules/@nexus-ai-fs/vfs-client/bin/nexus-node-operator.mjs"]
}
```

If the deployment already supplies a self-contained operator at `runtime/bin/nexus-node-operator.mjs` beside `deployment.json`, the report uses that path by default when `operator_argv` is omitted.

For several hosts, add the runtime endpoints to `peers`. Configure one existing-owner observer per bridge. An operator may also supply expected names to show during loss of all observations.

```json
{
  "presence_zone": "root",
  "node_config": "/etc/nexus/operator.json",
  "operator_argv": ["node", "node_modules/@nexus-ai-fs/vfs-client/bin/nexus-node-operator.mjs"],
  "peers": ["other-node.example:2126"],
  "expected_agents": ["editor"],
  "receiver_observers": {
    "desktop": ["scode-acp-bridge", "--observe-codex-owner", "--config", "/home/operator/.config/bridge.json"],
    "remote-desktop": ["ssh", "-o", "BatchMode=yes", "managed-desktop", "observe-local-codex"]
  }
}
```

Install the SudoCode SDK containing `--observe-codex-owner` on each receiver host. The remote example uses an operator-provided command that invokes that same bridge option with its absolute local config path. Both commands use the host's own credentials. Command arrays in the deployment file are trusted operator configuration and run under the user's account. Child processes start in the deployment file’s directory. For an operator installed elsewhere, set `operator_argv` to an argument array such as `["node", "/opt/nexus/runtime/bin/nexus-node-operator.mjs"]`. The public agents mount defaults to `/agents` and can be set with `agents_mount`.

| Field | Meaning |
| --- | --- |
| `registered` | The name was present at the control-zone quorum read. A missing quorum read yields null. This fact alone cannot verify a particular operation's issuance or the possession of its credential. |
| `presence`, `onlineAt` | A named registry observed the agent online in the selected zone. Absence of a positive observation yields unknown. The sample time for each endpoint is in `runtimeNodes`. |
| `receivers` | Each listed thread carries the named observer's attachment, delivery state, input owner and build when reported by the connected process. Several threads or hosts can report the same actor. An empty array means there was no receiver evidence from those observers. Old bridges may leave attachment or build unknown. |
| `seat` | Unexpired holders of the exclusive receiver lock, sampled using the zone leader's clock at the resolved zone key. A standby process or a healthy client-owned v3 receiver can have zero holders. A null value means the seat could not be observed. |

The readings have individual sample times. A move or disconnect during the command can affect them independently. Receiver observations cover the configured processes. Two interactive `scode` sessions using the same actor can exchange the receiver seat while the report continues to show one holder. When neither session has a configured observer, `receivers` stays empty throughout that handoff. Run `/status` and `/version` inside each running terminal to see its receiver role and build.
