import unittest

from scripts import hm_timeline

IMSI = "imsi-208930000000101"
SOURCES = {"10.7.230.212": "cp", "10.7.230.220": "ho"}


def reports(start, count, source, vim, ue_ip="10.1.0.1", step=100, imsi=IMSI):
    return [{"t_ms": start + step * i, "imsi": imsi, "ue_ip": ue_ip, "source": source, "vim": vim} for i in range(count)]


def numbered(records):
    for index, record in enumerate(records, 1):
        record["index"] = index
    return records


def scenario():
    records = numbered(reports(1000, 6, "10.7.230.212", "cp") + reports(4000, 6, "10.7.230.220", "ho", "10.1.0.2")
                       + reports(8000, 6, "10.7.230.212", "cp", "10.1.0.3"))
    actions = [{"kind": "start", "vim": "cp", "at_ms": 900}, {"kind": "stop", "vim": "cp", "at_ms": 1550},
               {"kind": "start", "vim": "ho", "at_ms": 1600}, {"kind": "stop", "vim": "ho", "at_ms": 4550},
               {"kind": "start", "vim": "cp", "at_ms": 4600}, {"kind": "stop", "vim": "cp", "at_ms": 8550}]
    return records, actions


class TimelineTests(unittest.TestCase):
    def test_periods_follow_the_core_that_carried_each_report(self):
        records, actions = scenario()
        timeline = hm_timeline.analyse(records, actions, SOURCES, IMSI)
        self.assertEqual([(period["vim"], period["first_ms"], period["last_ms"], period["reports"], period["ue_ips"]) for period in timeline["periods"]],
                         [("cp", 1000, 1500, 6, ["10.1.0.1"]), ("ho", 4000, 4500, 6, ["10.1.0.2"]), ("cp", 8000, 8500, 6, ["10.1.0.3"])])

    def test_each_start_is_timed_to_the_first_report_through_that_core(self):
        records, actions = scenario()
        timeline = hm_timeline.analyse(records, actions, SOURCES, IMSI)
        self.assertEqual([(entry["vim"], entry["attach_ms"], entry["ue_ip"]) for entry in timeline["attachments"]],
                         [("cp", 100, "10.1.0.1"), ("ho", 2400, "10.1.0.2"), ("cp", 3400, "10.1.0.3")])

    def test_a_handover_gap_runs_from_the_last_report_of_the_old_core_to_the_first_of_the_new(self):
        records, actions = scenario()
        handovers = hm_timeline.analyse(records, actions, SOURCES, IMSI)["handovers"]
        self.assertEqual([(entry["from"], entry["to"], entry["gap_ms"], entry["stop_to_first_ms"], entry["ue_ip_before"], entry["ue_ip_after"], entry["ok"])
                          for entry in handovers],
                         [("cp", "ho", 2500, 2450, "10.1.0.1", "10.1.0.2", True), ("ho", "cp", 3500, 3450, "10.1.0.2", "10.1.0.3", True)])

    def test_the_claims_hold_when_two_cores_carried_the_ue_and_every_step_was_seen(self):
        records, actions = scenario()
        checks = hm_timeline.analyse(records, actions, SOURCES, IMSI)["checks"]
        self.assertEqual(checks["cores_seen"], ["cp", "ho"])
        self.assertEqual(checks["ips_by_core"], {"cp": ["10.1.0.1", "10.1.0.3"], "ho": ["10.1.0.2"]})
        self.assertEqual((checks["declared_mismatch"], checks["unknown_sources"], checks["passed"]), (0, [], True))

    def test_a_handover_that_never_reached_the_new_core_fails(self):
        records, actions = scenario()
        records = [record for record in records if record["source"] != "10.7.230.220"]
        timeline = hm_timeline.analyse(numbered(records), actions, SOURCES, IMSI)
        first = timeline["handovers"][0]
        self.assertEqual((first["ok"], first["gap_ms"], first["first_to_ms"]), (False, None, None))
        self.assertIsNone(timeline["attachments"][1]["attach_ms"])
        self.assertFalse(timeline["checks"]["passed"])

    def test_a_report_through_a_core_other_than_the_one_its_ue_belongs_to_fails(self):
        records, actions = scenario()
        records[2]["vim"] = "ho"
        checks = hm_timeline.analyse(records, actions, SOURCES, IMSI)["checks"]
        self.assertEqual((checks["declared_mismatch"], checks["passed"]), (1, False))

    def test_an_unknown_source_and_other_ues_are_reported_apart(self):
        records, actions = scenario()
        records += numbered(reports(9000, 1, "10.7.230.99", "cp") + reports(9100, 2, "10.7.230.212", "cp", imsi="imsi-208930000000102"))
        timeline = hm_timeline.analyse(records, actions, SOURCES, IMSI)
        self.assertEqual(timeline["checks"]["unknown_sources"], ["10.7.230.99"])
        self.assertEqual(timeline["checks"]["other_ue_reports"], 2)
        self.assertEqual(timeline["records"], 19)
        self.assertFalse(timeline["checks"]["passed"])

    def test_the_summary_tabulates_the_handovers(self):
        records, actions = scenario()
        text = hm_timeline.summary(hm_timeline.analyse(records, actions, SOURCES, IMSI))
        self.assertIn(IMSI, text)
        self.assertIn("| 1 | cp | ho | 2500 | 2450 | 10.1.0.1 | 10.1.0.2 |", text)
        self.assertIn("| Verdict | passed |", text)
        self.assertTrue(text.isascii())


if __name__ == "__main__":
    unittest.main()
