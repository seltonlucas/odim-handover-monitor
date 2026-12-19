import ast
import io
import json
import re
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from scripts import hm_subscriber, hm_webui_agent

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SAMPLE = json.loads((FIXTURES / "webui-sample.json").read_text(encoding="utf-8"))
KEY = "a" * 32
OPC = "b" * 32
PASSWORD = "pw-not-in-output"
TOKEN = "token-not-in-output"
IMSI = "imsi-208930000000101"


class FakeWebUI:
    """The free5GC WebUI v4.0.0 as the agent sees it: login, sample, and subscribers that need the Token header."""

    def __init__(self):
        self.subscribers = {}
        self.requests = []
        self.forget = False  # answer 201 but keep nothing, as a broken WebUI could
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                fake.handle(self, "GET")

            def do_POST(self):
                fake.handle(self, "POST")

            def do_DELETE(self):
                fake.handle(self, "DELETE")

            def log_message(self, format, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def handle(self, handler, method):
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length else b""
        self.requests.append((method, handler.path, handler.headers.get("Token")))
        match = re.match(r"^/api/subscriber/(imsi-[0-9]{15})/([0-9]{5,6})$", handler.path)
        if method == "GET" and handler.path == "/api/sample":
            return self.reply(handler, 200, SAMPLE)
        if method == "POST" and handler.path == "/api/login":
            login = json.loads(body)
            if login == {"username": "admin", "password": PASSWORD}:
                return self.reply(handler, 200, {"access_token": TOKEN, "refresh_token": "", "token_type": ""})
            return self.reply(handler, 403, {})
        if not match:
            return self.reply(handler, 404, {})
        imsi = match.group(1)
        if method == "GET":
            stored = self.subscribers.get(imsi, {"ueId": imsi, "plmnID": match.group(2), "AuthenticationSubscription": {}})
            return self.reply(handler, 200, stored)
        if method == "DELETE":
            self.subscribers.pop(imsi, None)
            return self.reply(handler, 204, {})
        if handler.headers.get("Token") != TOKEN:
            return self.reply(handler, 401, {"cause": "Illegal Token (Relogin required)!"})
        try:
            document = json.loads(body)
        except ValueError:
            return self.reply(handler, 400, {"cause": "JSON format incorrect"})
        if not re.match(r"^msisdn-[0-9]+$", document["AccessAndMobilitySubscriptionData"]["gpsis"][0]):
            return self.reply(handler, 400, {"cause": "gpsi format incorrect (now only support MSISDN format)"})
        if imsi in self.subscribers:
            return self.reply(handler, 409, {"cause": imsi + " already exists"})
        if not self.forget:
            self.subscribers[imsi] = document
        return self.reply(handler, 201, {})

    def reply(self, handler, status, document):
        body = json.dumps(document).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def config(base, action="add", password=PASSWORD):
    return {"base": base, "username": "admin", "password": password, "plmn": "20893", "action": action,
            "subscribers": [{"imsi": IMSI, "key": KEY, "opc": OPC}]}


class PatchTests(unittest.TestCase):
    def test_the_sample_becomes_this_ue_with_an_opc_and_a_gpsi_of_its_own(self):
        document = hm_webui_agent.patch(SAMPLE, IMSI, "20893", KEY, OPC)
        auth = document["AuthenticationSubscription"]
        self.assertEqual((document["ueId"], document["plmnID"]), (IMSI, "20893"))
        self.assertEqual(auth["permanentKey"]["permanentKeyValue"], KEY)
        self.assertEqual(auth["opc"]["opcValue"], OPC)
        self.assertEqual(auth["milenage"]["op"]["opValue"], "")
        self.assertEqual((auth["sequenceNumber"], auth["authenticationMethod"]), ("16f3b3f70fc2", "5G_AKA"))
        self.assertEqual(document["AccessAndMobilitySubscriptionData"]["gpsis"], ["msisdn-0000000101"])
        self.assertEqual(document["SessionManagementSubscriptionData"], SAMPLE["SessionManagementSubscriptionData"])
        self.assertEqual(SAMPLE["AuthenticationSubscription"]["opc"]["opcValue"], "1" * 32, "the sample must stay untouched")

    def test_an_identity_outside_the_plmn_or_a_malformed_key_is_refused(self):
        for imsi, key in (("imsi-208940000000101", KEY), ("imsi-20893000000010", KEY), ("208930000000101", KEY), (IMSI, "a" * 31), (IMSI, "g" * 32)):
            with self.subTest(imsi=imsi, key=key):
                with self.assertRaises(ValueError):
                    hm_webui_agent.patch(SAMPLE, imsi, "20893", key, OPC)


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.webui = FakeWebUI()
        self.addCleanup(self.webui.close)

    def run_agent(self, configuration):
        out = io.StringIO()
        code = hm_webui_agent.main(configuration, out=out)
        return code, out.getvalue(), json.loads(out.getvalue())

    def assertNoSecret(self, text):
        for secret in (KEY, OPC, PASSWORD, TOKEN):
            self.assertFalse(secret in text, "a secret reached the output")

    def test_add_creates_the_subscriber_with_the_login_token_and_reads_it_back(self):
        code, text, result = self.run_agent(config(self.webui.base))
        self.assertEqual(code, 0)
        self.assertEqual(result["results"], [{"imsi": IMSI, "http": 201, "status": "created", "stored": True}])
        self.assertTrue(result["ok"])
        self.assertEqual(self.webui.subscribers[IMSI]["AuthenticationSubscription"]["opc"]["opcValue"], OPC)
        posted = [entry for entry in self.webui.requests if entry[0] == "POST" and entry[1].startswith("/api/subscriber/")]
        self.assertEqual(posted, [("POST", "/api/subscriber/%s/20893" % IMSI, TOKEN)])
        self.assertNoSecret(text)

    def test_a_creation_that_does_not_read_back_is_a_failure(self):
        self.webui.forget = True
        code, text, result = self.run_agent(config(self.webui.base))
        self.assertEqual((code, result["ok"], result["results"][0]["stored"]), (1, False, False))

    def test_an_existing_subscriber_is_reported_and_left_alone(self):
        self.webui.subscribers[IMSI] = {"marker": "theirs"}
        code, text, result = self.run_agent(config(self.webui.base))
        self.assertEqual((code, result["ok"], result["results"][0]["status"]), (1, False, "exists"))
        self.assertEqual(self.webui.subscribers[IMSI], {"marker": "theirs"})

    def test_a_refused_login_stops_before_any_change(self):
        code, text, result = self.run_agent(config(self.webui.base, password="wrong-password"))
        self.assertEqual((code, result["ok"]), (1, False))
        self.assertIn("login", result["error"])
        self.assertEqual(self.webui.subscribers, {})
        self.assertFalse("wrong-password" in text)

    def test_remove_deletes_the_subscriber(self):
        self.run_agent(config(self.webui.base))
        code, text, result = self.run_agent(config(self.webui.base, action="remove"))
        self.assertEqual((code, result["results"]), (0, [{"imsi": IMSI, "http": 204, "status": "removed"}]))
        self.assertEqual(self.webui.subscribers, {})

    def test_an_unreachable_webui_is_a_result_not_a_traceback(self):
        code, text, result = self.run_agent(config("http://127.0.0.1:9"))
        self.assertEqual((code, result["ok"]), (1, False))
        self.assertIn("URLError", result["error"])


class ProgramTests(unittest.TestCase):
    def test_the_agent_is_python_3_8_because_the_dbpython_image_runs_3_8(self):
        source = (Path(hm_webui_agent.__file__)).read_text(encoding="utf-8")
        ast.parse(source, feature_version=(3, 8))

    def test_the_program_runs_from_stdin_and_prints_one_result(self):
        webui = FakeWebUI()
        self.addCleanup(webui.close)
        text = hm_subscriber.program(config(webui.base))
        ast.parse(text, feature_version=(3, 8))
        completed = subprocess.run([sys.executable, "-"], input=text, capture_output=True, text=True, timeout=30)
        self.assertEqual(completed.returncode, 0, completed.stderr[-300:])
        result = hm_subscriber.parse(completed.stdout)
        self.assertEqual(result["results"][0]["status"], "created")
        for secret in (KEY, OPC, PASSWORD, TOKEN):
            self.assertFalse(secret in completed.stdout + completed.stderr)

    def test_parse_takes_the_last_json_line_and_refuses_silence(self):
        self.assertEqual(hm_subscriber.parse('noise\n{"ok": false}\n{"ok": true}\n'), {"ok": True})
        with self.assertRaises(hm_subscriber.SubscriberError):
            hm_subscriber.parse("Traceback\nboom\n")


if __name__ == "__main__":
    unittest.main()
