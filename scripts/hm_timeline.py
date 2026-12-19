"""Turn the collector's records and the pipeline's actions into the handover timeline.

All times are collector-clock milliseconds. A record names the core that carried it through its source address
(the UPF N6 address); the actions are the pipeline's start and stop commands, placed on the collector clock.
"""

UNKNOWN = "unknown"


def label(record, sources):
    return sources.get(record["source"], UNKNOWN)


def periods(records, sources):
    """Consecutive runs of reports carried by the same core."""
    result = []
    for record in records:
        vim = label(record, sources)
        if not result or result[-1]["vim"] != vim:
            result.append({"vim": vim, "first_ms": record["t_ms"], "last_ms": record["t_ms"], "reports": 0, "ue_ips": []})
        current = result[-1]
        current["last_ms"] = record["t_ms"]
        current["reports"] += 1
        if record["ue_ip"] not in current["ue_ips"]:
            current["ue_ips"].append(record["ue_ip"])
    return result


def first(records, sources, vim, low, high):
    for record in records:
        if label(record, sources) == vim and low <= record["t_ms"] <= high:
            return record
    return None


def last(records, sources, vim, low, high):
    found = None
    for record in records:
        if label(record, sources) == vim and low <= record["t_ms"] < high:
            found = record
    return found


def attachments(records, actions, sources):
    result = []
    for position, action in enumerate(actions):
        if action["kind"] != "start":
            continue
        high = actions[position + 1]["at_ms"] if position + 1 < len(actions) else float("inf")
        record = first(records, sources, action["vim"], action["at_ms"], high)
        result.append({"vim": action["vim"], "start_ms": action["at_ms"], "first_report_ms": record["t_ms"] if record else None,
                       "attach_ms": record["t_ms"] - action["at_ms"] if record else None, "ue_ip": record["ue_ip"] if record else None})
    return result


def handovers(records, actions, sources):
    """A stop on one core followed by a start on another. The gap is the data-plane interruption the collector saw."""
    result = []
    for position in range(len(actions) - 1):
        stop, start = actions[position], actions[position + 1]
        if stop["kind"] != "stop" or start["kind"] != "start" or stop["vim"] == start["vim"]:
            continue
        began = max([action["at_ms"] for action in actions[:position] if action["kind"] == "start" and action["vim"] == stop["vim"]] or [float("-inf")])
        high = actions[position + 2]["at_ms"] if position + 2 < len(actions) else float("inf")
        after = first(records, sources, start["vim"], start["at_ms"], high)
        before = last(records, sources, stop["vim"], began, after["t_ms"] if after else start["at_ms"])
        ok = bool(before and after)
        result.append({"from": stop["vim"], "to": start["vim"], "stop_ms": stop["at_ms"], "start_ms": start["at_ms"],
                       "last_from_ms": before["t_ms"] if before else None, "first_to_ms": after["t_ms"] if after else None,
                       "gap_ms": after["t_ms"] - before["t_ms"] if ok else None,
                       "stop_to_first_ms": after["t_ms"] - stop["at_ms"] if after else None,
                       "ue_ip_before": before["ue_ip"] if before else None, "ue_ip_after": after["ue_ip"] if after else None, "ok": ok})
    return result


def analyse(records, actions, sources, imsi):
    ordered = sorted(records, key=lambda record: (record["t_ms"], record.get("index", 0)))
    mine = [record for record in ordered if record["imsi"] == imsi]
    known = [record for record in mine if label(record, sources) != UNKNOWN]
    ips = {}
    for record in known:
        addresses = ips.setdefault(label(record, sources), [])
        if record["ue_ip"] not in addresses:
            addresses.append(record["ue_ip"])
    timeline = {"imsi": imsi, "sources": sources, "actions": actions, "records": len(mine), "periods": periods(mine, sources),
                "attachments": attachments(mine, actions, sources), "handovers": handovers(mine, actions, sources)}
    checks = {"cores_seen": sorted(ips), "ips_by_core": {vim: sorted(addresses) for vim, addresses in sorted(ips.items())},
              "declared_mismatch": sum(1 for record in known if record["vim"] and record["vim"] != label(record, sources)),
              "unknown_sources": sorted({record["source"] for record in mine} - set(sources)),
              "other_ue_reports": len(ordered) - len(mine)}
    checks["passed"] = (len(checks["cores_seen"]) >= 2 and checks["declared_mismatch"] == 0 and not checks["unknown_sources"]
                        and bool(timeline["handovers"]) and all(entry["ok"] for entry in timeline["handovers"])
                        and all(entry["attach_ms"] is not None for entry in timeline["attachments"]))
    timeline["checks"] = checks
    return timeline


def cell(value):
    return "-" if value is None else str(value)


def summary(timeline):
    """Markdown for the job summary and the evidence."""
    checks = timeline["checks"]
    lines = ["## Handover monitor: %s" % timeline["imsi"], "",
             "| Check | Result |", "|---|---|",
             "| Cores that carried the UE | %s |" % (", ".join(checks["cores_seen"]) or "-"),
             "| UE addresses per core | %s |" % (", ".join("%s %s" % (vim, " ".join(ips)) for vim, ips in checks["ips_by_core"].items()) or "-"),
             "| Reports whose declared VIM is not the carrying core | %d |" % checks["declared_mismatch"],
             "| Reports from unknown sources | %s |" % (", ".join(checks["unknown_sources"]) or "0"),
             "| Reports of other UEs | %d |" % checks["other_ue_reports"],
             "| Verdict | %s |" % ("passed" if checks["passed"] else "failed"), "",
             "| # | From | To | Gap (ms) | Stop to first report (ms) | UE address before | UE address after |",
             "|---|---|---|---|---|---|---|"]
    for number, entry in enumerate(timeline["handovers"], 1):
        lines.append("| %d | %s | %s | %s | %s | %s | %s |" % (number, entry["from"], entry["to"], cell(entry["gap_ms"]),
                                                             cell(entry["stop_to_first_ms"]), cell(entry["ue_ip_before"]), cell(entry["ue_ip_after"])))
    lines += ["", "| Start | Core | Start to first report (ms) | UE address |", "|---|---|---|---|"]
    for number, entry in enumerate(timeline["attachments"], 1):
        lines.append("| %d | %s | %s | %s |" % (number, entry["vim"], cell(entry["attach_ms"]), cell(entry["ue_ip"])))
    return "\n".join(lines) + "\n"
