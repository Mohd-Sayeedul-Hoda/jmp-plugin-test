# JMP add-in design

**Date:** 2026-11-26. Server side: `tymeline-integration-srv` branch `feature/jmp-desktop`
(`docs/JMP-DESKTOP.md`, `docs/JMP_DESKTOP_HANDOFF.md`).

## Shape

```
JMP session
  └─ add-in (.jmpaddin) ── JSL menu: Tymeline > Pair / Connect / Status
       └─ embedded Python 3.11: jmp_agent
            WsClient (thread) ── wss ──> Tymeline plugin hub (JMPDesktop)
            CommandService ──> TableBackend
                                 ├─ JmpBackend   (inside JMP)  ← needs the trial
                                 └─ MemoryBackend (tests, `jmp-agent run --demo`)
```

The hub is a transport. It authenticates the token, holds the socket, enforces
leases (only `apply_plan` needs one) and forwards JSON. The add-in owns every
meaning: it validates plans, runs ops, and answers with the codes in
`protocol.py`.

## Decisions

- **Python, not JSL, for transport.** JMP 18+ embeds Python. JSL has no
  WebSocket client, and Python lets the transport and ops be tested in CI without
  JMP. JSL is used only where JMP needs it: the menu, and `run_jsl`.
- **One thread, one command at a time.** `websockets.sync` in a daemon thread. A
  JMP session does one thing at a time, so commands are not run in parallel.
- **Plans are atomic.** MemoryBackend applies to a copy and swaps it in. In JMP
  the same guarantee should come from one undo group (see below).
- **Metadata only.** `extract` and every reply carry column names, types and
  missing counts, never row values. `export` is the one deliberate exception and
  returns a file the person's AI Employee asked for.
- **Our own ops.** `fill_missing` semantics are defined in `ops.py`:
  `backward` = carry the previous value forward (LOCF), `forward` = take the next
  value (NOCB), `nearest` = the closer one, a tie takes the earlier. Rows are
  ordered by `order_by` within each `group_by` group, and values never cross groups.
  The server manifest should carry the same sentence so the AI Employee reads the
  same definition.

## Needs JMP (do not start before the trial)

Each item is an assumption to verify, not a fact:

1. **Installing `websockets` into JMP's Python.** Expected: `jmputils.jpip('install',
   'websockets')`, or vendor the wheel inside the `.jmpaddin`. Vendoring avoids
   needing network access at install time.
2. **Starting the agent.** Expected: `addin.def` plus a JSL menu that runs
   `Python Submit("import jmp_agent.jmp_entry; jmp_agent.jmp_entry.start()")`.
   Confirm that a Python thread keeps running after the submit returns.
3. **Main-thread rule.** JMP's API is likely not thread-safe. If so, the WsClient
   thread must hand each command to JMP's main thread, for example through a JSL
   `Schedule` poll, rather than call `jmp` directly.
4. **JmpBackend.**
   - `current_table`: name, file path, columns with data type, modeling type and
     missing counts, plus the selected columns.
   - `apply_plan`: each op as a JMP column operation, all inside one undo group.
     Roll back on failure.
   - `export`: `dt.save()` to a temp file as csv or jmp.
   - `run_jsl`: run the script against the current table. On failure, answer
     `jsl_failed` with JMP's log. The AI Employee retries at most 3 times.
5. **Pairing UI.** Expected: a JSL dialog that calls `jmp_agent.pairing.save_pairing`.
6. **Secret storage on Windows** (DPAPI) and macOS (Keychain). The file is chmod 600
   today, which does nothing on Windows.
7. **Test on JMP 18 and 19**, Windows and macOS.

## Server follow-ups

- Workforce: add the tool slug `jmp` and read `Capabilities("JMPDesktop")`. Then set
  `JMP_DESKTOP_TILE_ACTIVE=true` on stage.
- Manifest: done, `fill_missing` directions are defined in `op_params` (server commit "JMP manifest: define fill_missing directions").
- `run_checks` is forwarded by the hub for every family, so a JMP device can receive
  it. The add-in answers `not_supported`, which is correct. Gating it per platform
  is a hub change, not needed now.
