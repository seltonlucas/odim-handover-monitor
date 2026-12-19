#!/usr/bin/env python3
"""Handover collector.

Each UE calls /report through its PDU session. The UPF masquerades the UE pool out of its N6 interface, so the
source address of a report is the N6 address of the UPF that carried it: it names the core and the data network.
The collector stamps every report with its own clock (one clock for both cores), keeps the records in memory and
in a JSON-lines file, and serves them back to the pipeline.
"""
import argparse
import ipaddress
import json
import re
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

IMSI = re.compile(r"^(?:imsi-)?([0-9]{15})$")
VIM = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
COUNTER = re.compile(r"^[0-9]{1,16}$")


def parse_report(query, source):
    """The fields of one report, or ValueError naming the first bad field. `query` is a parse_qs mapping."""

    def one(name, required=False):
        values = query.get(name, [])
        if len(values) > 1:
            raise ValueError("repeated field " + name)
        if not values or values[0] == "":
            if required:
                raise ValueError("missing field " + name)
            return None
        return values[0]

    match = IMSI.match(one("imsi", required=True))
    if not match:
        raise ValueError("bad imsi")
    try:
        ue_ip = str(ipaddress.IPv4Address(one("ue_ip", required=True)))
    except ValueError:
        raise ValueError("bad ue_ip") from None
    vim = one("vim") or ""
    if vim and not VIM.match(vim):
        raise ValueError("bad vim")
    fields = {"imsi": "imsi-" + match.group(1), "ue_ip": ue_ip, "source": source, "vim": vim}
    for name in ("seq", "ue_time"):
        value = one(name)
        if value is not None:
            if not COUNTER.match(value):
                raise ValueError("bad " + name)
            fields[name] = int(value)
    return fields


class Store:
    """The accepted records in arrival order. The index of a record is its position, counted from 1."""

    def __init__(self, path=None, clock=time.time, echo=None):
        self.records = []
        self.rejected = 0
        self.lock = threading.Lock()
        self.path = path
        self.clock = clock
        self.echo = echo

    def add(self, query, source):
        try:
            fields = parse_report(query, source)
        except ValueError:
            with self.lock:
                self.rejected += 1
            raise
        with self.lock:
            record = {"index": len(self.records) + 1, "t_ms": int(self.clock() * 1000)}
            record.update(fields)
            self.records.append(record)
            line = json.dumps(record, sort_keys=True)
            if self.path:
                with open(self.path, "a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
            if self.echo:
                self.echo.write(line + "\n")
                self.echo.flush()
        return record

    def after(self, index):
        with self.lock:
            return list(self.records[index:])

    def state(self):
        with self.lock:
            return {record["imsi"]: record for record in self.records}

    def counts(self):
        with self.lock:
            return len(self.records), self.rejected


def make_handler(store, clock=time.time):
    class Handler(BaseHTTPRequestHandler):
        server_version = "hm-collector"

        def do_GET(self):
            parts = urlsplit(self.path)
            query = parse_qs(parts.query, keep_blank_values=True)
            if parts.path == "/report":
                try:
                    record = store.add(query, self.client_address[0])
                except ValueError as error:
                    return self.reply(400, {"error": str(error)})
                return self.reply(200, record)
            if parts.path == "/records":
                after = query.get("after", ["0"])[0]
                if not COUNTER.match(after):
                    return self.reply(400, {"error": "bad after"})
                records = store.after(int(after))
                total, rejected = store.counts()
                return self.reply(200, {"records": records, "now_ms": int(clock() * 1000), "total": total, "rejected": rejected})
            if parts.path == "/state":
                return self.reply(200, store.state())
            if parts.path == "/healthz":
                total, rejected = store.counts()
                return self.reply(200, {"ok": True, "now_ms": int(clock() * 1000), "total": total, "rejected": rejected})
            return self.reply(404, {"error": "not found"})

        def reply(self, status, document):
            body = json.dumps(document, sort_keys=True).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass  # the records are the log

    return Handler


def make_server(host, port, store, clock=time.time):
    server = ThreadingHTTPServer((host, port), make_handler(store, clock))
    server.daemon_threads = True
    return server


def fetch(port, after, host="127.0.0.1", timeout=5):
    """The /records answer of the collector on this host, as text."""
    with urllib.request.urlopen("http://%s:%d/records?after=%d" % (host, port, after), timeout=timeout) as response:
        return response.read().decode("utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="answer reports and record them")
    serve.add_argument("--port", type=int, default=8080)
    serve.add_argument("--out", help="JSON-lines file that receives every accepted record")
    read = commands.add_parser("fetch", help="print the records after an index, read from the local collector")
    read.add_argument("--port", type=int, default=8080)
    read.add_argument("--after", type=int, default=0)
    args = parser.parse_args(argv)
    if args.command == "fetch":
        print(fetch(args.port, args.after))
        return 0
    server = make_server("0.0.0.0", args.port, Store(path=args.out, echo=sys.stdout))
    print(json.dumps({"collector": "listening", "port": args.port}), flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
