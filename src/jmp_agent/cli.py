"""jmp-agent command line.

  jmp-agent pair <TYM1 token>     store the pairing (token from the JMP tile)
  jmp-agent status                show the stored pairing (never the secret)
  jmp-agent unpair                forget the pairing
  jmp-agent run --demo FILE.csv   connect and serve FILE.csv as the data table,
                                  without JMP (for testing against stage)
  jmp-agent run                   connect using the JMP session (inside JMP only)

--token and --url override the stored pairing for one run.
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading

from jmp_agent import device_id, pairing
from jmp_agent.backend import JmpBackend, MemoryBackend
from jmp_agent.protocol import AgentError
from jmp_agent.service import CommandService
from jmp_agent.table import Table
from jmp_agent.ws_client import CONNECTED, STOPPED, WsClient


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="jmp-agent", description="Tymeline JMP add-in")
    sub = p.add_subparsers(dest="cmd", required=True)
    pair = sub.add_parser("pair", help="store a pairing token")
    pair.add_argument("token")
    sub.add_parser("status", help="show the stored pairing")
    sub.add_parser("unpair", help="forget the stored pairing")
    run = sub.add_parser("run", help="connect to Tymeline and serve commands")
    run.add_argument("--demo", metavar="CSV", help="serve this CSV instead of a JMP session")
    run.add_argument("--token", help="use this token instead of the stored pairing")
    run.add_argument("--url", help="override the connect URL in the token")
    run.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)

    if args.cmd == "pair":
        try:
            tok = pairing.parse_token(args.token)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        if not pairing.is_trusted_gateway(tok.url):
            print(pairing.UNTRUSTED_GATEWAY_MESSAGE, file=sys.stderr)
            return 2
        path = pairing.save_pairing(tok)
        print(f"Paired: {tok.safe()}\nSaved to {path}")
        return 0

    if args.cmd == "status":
        tok = pairing.load_pairing()
        print(f"Paired: {tok.safe()}" if tok else "Not paired. Run: jmp-agent pair <token>")
        return 0 if tok else 1

    if args.cmd == "unpair":
        print("Pairing removed." if pairing.clear_pairing() else "Nothing to remove.")
        return 0

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(message)s")
    try:
        tok = pairing.parse_token(args.token) if args.token else pairing.load_pairing()
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    if tok is None:
        print("Not paired. Run: jmp-agent pair <token>", file=sys.stderr)
        return 2

    if args.demo:
        table = Table.from_csv(args.demo)
        backend = MemoryBackend(table)
    else:
        try:
            backend = JmpBackend()
        except RuntimeError as exc:
            print(f"{exc}. Outside JMP, use: jmp-agent run --demo FILE.csv", file=sys.stderr)
            return 2

    client_ref: list[WsClient] = []
    service = CommandService(backend, connected=lambda: bool(client_ref) and client_ref[0].state == CONNECTED)

    def document() -> str:
        try:
            return backend.current_table().document
        except AgentError:
            return ""

    client = WsClient(tok, service, device_id.get_or_create(), url=args.url, notify=print, document=document)
    client_ref.append(client)

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, lambda *_: client.stop(timeout=0))
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, lambda *_: client.stop(timeout=0))
    final = client.run_forever()
    return 0 if final == STOPPED else 1


if __name__ == "__main__":
    sys.exit(main())
