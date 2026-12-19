import importlib.util
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_collector():
    spec = importlib.util.spec_from_file_location("collector", ROOT / "collector" / "collector.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


collector = load_collector()


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        self.now += 0.25
        return self.now


class RunningCollector:
    """A collector on a free loopback port, with a file and a clock the test controls."""

    def __init__(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "records.jsonl"
        self.clock = FakeClock()
        self.store = collector.Store(path=str(self.path), clock=self.clock)
        self.server = collector.make_server("127.0.0.1", 0, self.store, clock=self.clock)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def get(self, path):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d%s" % (self.port, path), timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.directory.cleanup()


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.collector = RunningCollector()
        self.addCleanup(self.collector.close)

    def report(self, query):
        return self.collector.get("/report?" + query)

    def test_a_report_is_stamped_with_the_collector_clock_and_the_source_address(self):
        status, record = self.report("imsi=imsi-208930000000101&ue_ip=10.1.0.7&vim=cp&seq=3&ue_time=1700000000123")
        self.assertEqual(status, 200)
        self.assertEqual(record, {"index": 1, "t_ms": 1000250, "imsi": "imsi-208930000000101", "ue_ip": "10.1.0.7",
                                  "source": "127.0.0.1", "vim": "cp", "seq": 3, "ue_time": 1700000000123})

    def test_a_bare_imsi_is_stored_with_its_prefix(self):
        status, record = self.report("imsi=208930000000101&ue_ip=10.1.0.7")
        self.assertEqual((status, record["imsi"], record["vim"]), (200, "imsi-208930000000101", ""))
        self.assertNotIn("seq", record)

    def test_a_bad_report_is_refused_counted_and_not_stored(self):
        for query in ["ue_ip=10.1.0.7", "imsi=imsi-2089300000001&ue_ip=10.1.0.7", "imsi=208930000000101&ue_ip=10.1.0",
                      "imsi=208930000000101&ue_ip=10.1.0.7&vim=CP", "imsi=208930000000101&ue_ip=10.1.0.7&seq=-1",
                      "imsi=208930000000101&imsi=208930000000102&ue_ip=10.1.0.7"]:
            with self.subTest(query=query):
                status, body = self.report(query)
                self.assertEqual(status, 400)
                self.assertIn("error", body)
        status, health = self.collector.get("/healthz")
        self.assertEqual((health["total"], health["rejected"]), (0, 6))
        self.assertFalse(self.collector.path.exists())

    def test_records_after_an_index_returns_only_the_later_ones(self):
        for seq in range(1, 4):
            self.report("imsi=208930000000101&ue_ip=10.1.0.7&seq=%d" % seq)
        status, body = self.collector.get("/records?after=1")
        self.assertEqual(status, 200)
        self.assertEqual([record["seq"] for record in body["records"]], [2, 3])
        self.assertEqual(body["total"], 3)
        self.assertGreater(body["now_ms"], body["records"][-1]["t_ms"])
        self.assertEqual(self.collector.get("/records?after=x")[0], 400)

    def test_the_state_holds_the_latest_report_of_each_ue(self):
        self.report("imsi=208930000000101&ue_ip=10.1.0.7&vim=cp")
        self.report("imsi=208930000000102&ue_ip=10.1.0.8&vim=cp")
        self.report("imsi=208930000000101&ue_ip=10.1.0.9&vim=ho")
        status, state = self.collector.get("/state")
        self.assertEqual(status, 200)
        self.assertEqual({imsi: record["ue_ip"] for imsi, record in state.items()},
                         {"imsi-208930000000101": "10.1.0.9", "imsi-208930000000102": "10.1.0.8"})

    def test_every_accepted_record_is_appended_to_the_file(self):
        returned = [self.report("imsi=208930000000101&ue_ip=10.1.0.7&seq=%d" % seq)[1] for seq in range(1, 3)]
        lines = self.collector.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line) for line in lines], returned)

    def test_parallel_reports_get_distinct_consecutive_indexes(self):
        threads = [threading.Thread(target=self.report, args=("imsi=208930000000101&ue_ip=10.1.0.7&seq=%d" % seq,)) for seq in range(40)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        status, body = self.collector.get("/records?after=0")
        self.assertEqual(sorted(record["index"] for record in body["records"]), list(range(1, 41)))
        self.assertEqual(len(self.collector.path.read_text(encoding="utf-8").splitlines()), 40)

    def test_an_unknown_path_is_not_found(self):
        self.assertEqual(self.collector.get("/report/x")[0], 404)

    def test_fetch_reads_the_records_of_a_running_collector(self):
        self.report("imsi=208930000000101&ue_ip=10.1.0.7")
        body = json.loads(collector.fetch(self.collector.port, 0, host="127.0.0.1"))
        self.assertEqual([record["ue_ip"] for record in body["records"]], ["10.1.0.7"])


if __name__ == "__main__":
    unittest.main()
