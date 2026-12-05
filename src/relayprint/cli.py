"""``relayprint`` command: quick checks and printing from a terminal.

    relayprint printers
    relayprint print 12 invoice.pdf --wait
    relayprint jobs --limit 20
    relayprint job 42

Credentials come from ``--api-key``/``RELAYPRINT_API_KEY`` and ``--base-url``/``RELAYPRINT_BASE_URL``.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, List, Optional, Sequence

from . import errors
from ._version import __version__
from .client import RelayPrint
from .models import Model


def _table(rows: List[List[Any]], headers: List[str]) -> str:
    cells = [headers] + [[("" if c is None else str(c)) for c in r] for r in rows]
    widths = [max(len(r[i]) for r in cells) for i in range(len(headers))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in cells]
    lines.insert(1, "  ".join("-" * w for w in widths))
    return "\n".join(lines)


def _json(obj: Any) -> str:
    def conv(o: Any) -> Any:
        if isinstance(o, Model):
            return o.to_dict()
        if isinstance(o, list):
            return [conv(x) for x in o]
        return o
    return json.dumps(conv(obj), indent=2, default=str)


def _printer_arg(rp: RelayPrint, value: str) -> int:
    if value.isdigit():
        return int(value)
    return rp.find_printer(value).id


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="relayprint", description="Relay Print API from the command line.")
    ap.add_argument("--api-key", help="API key (default: $RELAYPRINT_API_KEY)")
    ap.add_argument("--base-url", help="server address (default: $RELAYPRINT_BASE_URL or the hosted service)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of tables")
    ap.add_argument("--version", action="version", version=f"relayprint {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("info", help="server name and version")
    sub.add_parser("whoami", help="the account behind the API key")
    sub.add_parser("computers", help="list computers")
    sub.add_parser("printers", help="list printers")
    p_jobs = sub.add_parser("jobs", help="list recent print jobs")
    p_jobs.add_argument("--limit", type=int, default=20)
    p_job = sub.add_parser("job", help="show a print job and its history")
    p_job.add_argument("id", type=int)
    p_cancel = sub.add_parser("cancel", help="cancel a print job")
    p_cancel.add_argument("id", type=int)
    p_print = sub.add_parser("print", help="print a PDF, raw file, URL or test page")
    p_print.add_argument("printer", help="printer id or name")
    p_print.add_argument("document", nargs="?", help="file path or http(s) URL (omit with --test-page)")
    p_print.add_argument("--raw", action="store_true", help="send the file/URL to the printer as-is")
    p_print.add_argument("--test-page", action="store_true")
    p_print.add_argument("--title")
    p_print.add_argument("--qty", type=int, default=1)
    p_print.add_argument("--wait", action="store_true", help="wait until the job finishes")
    p_print.add_argument("--timeout", type=float, default=120)

    args = ap.parse_args(argv)
    try:
        with RelayPrint(args.api_key, base_url=args.base_url) as rp:
            return _run(rp, args)
    except errors.RelayPrintError as e:
        print(f"relayprint: {e}", file=sys.stderr)
        return 1


def _run(rp: RelayPrint, args: argparse.Namespace) -> int:
    out = print
    if args.cmd == "info":
        i = rp.info()
        out(_json(i) if args.json else f"{i.service} {i.version} at {i.url} (sign-ups {'open' if i.allow_signup else 'closed'})")
    elif args.cmd == "whoami":
        w = rp.whoami()
        out(_json(w) if args.json else f"{w.account.name} <{w.account.email}> ({w.account.role}): {w.computers} computers, {w.printers} printers, {w.jobs} jobs")
    elif args.cmd == "computers":
        cs = rp.computers.list()
        out(_json(cs) if args.json else _table([[c.id, c.name, c.os, c.state, c.client_version] for c in cs], ["ID", "NAME", "OS", "STATE", "CLIENT"]))
    elif args.cmd == "printers":
        ps = rp.printers.list()
        out(_json(ps) if args.json else _table([[p.id, p.name, p.computer_id, p.state, "yes" if p.default else "", "yes" if p.shared else "no"] for p in ps],
                                               ["ID", "NAME", "COMPUTER", "STATE", "DEFAULT", "SHARED"]))
    elif args.cmd == "jobs":
        js = list(rp.printjobs.iterate(limit=args.limit))
        out(_json(js) if args.json else _table([[j.id, j.title, j.printer_name, str(j.state), j.created_at.strftime("%Y-%m-%d %H:%M") if j.created_at else ""] for j in js],
                                               ["ID", "TITLE", "PRINTER", "STATE", "CREATED (UTC)"]))
    elif args.cmd == "job":
        j, hist = rp.printjobs.get(args.id), rp.printjobs.states(args.id)
        if args.json:
            out(_json({"job": j, "states": hist}))
        else:
            out(f"#{j.id} {j.title!r} on {j.printer_name} ({j.computer_name}): {j.state}" + (f" - {j.message}" if j.message else ""))
            for e in hist:
                out(f"  {e.at_datetime:%Y-%m-%d %H:%M:%S}  {e.state}  {e.message}")
    elif args.cmd == "cancel":
        rp.printjobs.cancel(args.id)
        out(f"Cancelled job {args.id}")
    elif args.cmd == "print":
        printer = _printer_arg(rp, args.printer)
        if args.test_page:
            job_id = rp.printjobs.print_test_page(printer)
        elif not args.document:
            print("relayprint: give a document, or --test-page", file=sys.stderr)
            return 2
        elif args.document.startswith(("http://", "https://")):
            job_id = rp.printjobs.print_url(printer, args.document, raw=args.raw, title=args.title, qty=args.qty)
        elif args.raw:
            job_id = rp.printjobs.print_raw(printer, args.document, title=args.title, qty=args.qty)
        else:
            job_id = rp.printjobs.print_pdf(printer, args.document, title=args.title, qty=args.qty)
        out(f"Queued job {job_id}")
        if args.wait:
            job = rp.printjobs.wait(job_id, timeout=args.timeout, on_change=lambda j: out(f"  {j.state}" + (f": {j.message}" if j.message else "")))
            out(f"Job {job.id} {job.state}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
