# jmp-plugin — Tymeline JMP add-in

Connects a person's JMP session to Tymeline so an AI Employee can read a data table's
column metadata and apply data-prep plans to it. Row values never leave the computer.

This is a client of the desktop plugin hub in `tymeline-integration-srv`
(platform `JMPDesktop`, protocol `agent_ws_v1`, plan schema `jmp_ops_v1`). The
server's capability manifest (`pkg/services/plugingateway/capabilities_jmp.go`) is
the contract; this repo implements it.

## Status

| Part | State |
|---|---|
| Pairing (TYM1 token, trusted-gateway rule, pairing file) | done, tested |
| WebSocket client (hello, ping, commands, backoff, stop on 401) | done, tested against a fake hub and the real Go hub |
| `jmp_ops_v1` ops: `create_order`, `fill_missing`, `to_numeric` | done in Python on an in-memory table, tested |
| `get_status`, `extract`, `apply_plan`, `export` | done for the in-memory backend |
| Inside JMP (`JmpBackend`, `run_jsl`, `.jmpaddin`) | **not started: needs the JMP trial.** See `docs/DESIGN.md` |

## Quick start (no JMP needed)

```sh
uv venv -p 3.11 .venv            # JMP 18 embeds Python 3.11
uv pip install -p .venv -e '.[dev]'
.venv/bin/pytest -q
```

Run against stage with a CSV standing in for the JMP table:

1. In Tymeline, open the JMP tile (needs `JMP_DESKTOP_TILE_ACTIVE=true` on the
   server), click Complete Setup and copy the token.
2. Pair and run:

   ```sh
   .venv/bin/jmp-agent pair 'TYM1....'
   .venv/bin/jmp-agent run --demo examples/runs.csv
   ```

3. The workstation appears under the JMP integration's devices. Commands sent by the
   AI Employee (or the gRPC `ExecutePluginCommand`) act on `examples/runs.csv` in
   memory; the file on disk is not changed.

`jmp-agent status` shows the pairing (never the secret); `jmp-agent unpair` forgets it.
`--token` and `--url` override the stored pairing for one run.

## Layout

```
src/jmp_agent/
  protocol.py   wire constants, error codes, AgentError
  pairing.py    TYM1 token parsing, trusted gateways, pairing file
  ws_client.py  agent_ws_v1 client (threaded, websockets.sync)
  service.py    command -> backend call -> reply payload
  backend.py    MemoryBackend (tests, demo) and JmpBackend (stub until the trial)
  ops.py        jmp_ops_v1 validation and reference implementations
  table.py      in-memory table with JMP's column vocabulary
  cli.py        jmp-agent
tests/unit/     pytest; test_manifest_conformance.py checks against the server
tests/fixtures/jmp_manifest.json   exported from tymeline-integration-srv
```

## Refreshing the manifest fixture

When `capabilities_jmp.go` changes, re-export the fixture and rerun the tests. From
`tymeline-integration-srv`, a throwaway `main` that prints
`plugingateway.Capabilities("JMPDesktop")` (platform, protocol_version, the
`jmp_ops_v1` vocabulary, and each capability's name, requires_lease, input and
output schema) into `tests/fixtures/jmp_manifest.json`. The conformance test then
fails on any op, field, command or lease mismatch.

## Licensing note

The ops are written from the manifest's contract. Do not read or copy JMP-Tools
code: `fill-missing-cells` and several other functions there are GPL-3.0.
