import json
import os
import sys
import threading
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import sparkwatch as sw

TIP = 1_000_000
NAMES = {
    # valid for ~1 more year
    "longlived": {"address": "aLong", "validUntil": TIP + sw.BLOCKS_PER_YEAR,
                  "additionalInfo": ""},
    # ~20 days left -> WARN at default thresholds
    "soon": {"address": "aSoon", "validUntil": TIP + 20 * 576, "additionalInfo": ""},
    # ~3 days left -> CRITICAL
    "criticalname": {"address": "aCrit", "validUntil": TIP + 3 * 576,
                     "additionalInfo": ""},
    # already past
    "gone": {"address": "aGone", "validUntil": TIP - 10, "additionalInfo": ""},
}


class FakeNodeHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        req = json.loads(self.rfile.read(length).decode())
        method, params = req["method"], req.get("params", [])
        if method == "getblockcount":
            result = TIP
        elif method == "getsparknamedata":
            result = NAMES.get(params[0].lower(),
                               {"address": "", "validUntil": 0, "additionalInfo": ""})
        elif method == "getsparknames":
            result = [dict(name=k, **v) for k, v in NAMES.items()]
        else:
            result = None
        body = json.dumps({"result": result, "error": None, "id": req.get("id")}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestFees(unittest.TestCase):
    def test_fee_schedule_matches_consensus(self):
        self.assertEqual(sw.fee_per_year("a"), 1000)
        self.assertEqual(sw.fee_per_year("ab"), 100)
        for n in (3, 4, 5):
            self.assertEqual(sw.fee_per_year("x" * n), 10)
        for n in (6, 12, 20):
            self.assertEqual(sw.fee_per_year("x" * n), 1)
        self.assertIsNone(sw.fee_per_year(""))
        self.assertIsNone(sw.fee_per_year("x" * 21))


class TestClassify(unittest.TestCase):
    def test_statuses(self):
        day = 576  # blocks per day at 150s
        self.assertEqual(sw.classify(90 * day), sw.STATUS_OK)
        self.assertEqual(sw.classify(20 * day), sw.STATUS_WARN)
        self.assertEqual(sw.classify(3 * day), sw.STATUS_CRITICAL)
        self.assertEqual(sw.classify(-1), sw.STATUS_EXPIRED)


class TestOffline(unittest.TestCase):
    def setUp(self):
        self.src = sw.OfflineSource.__new__(sw.OfflineSource)
        self.src.tip = TIP
        self.src._by_name = {k: dict(name=k, **v) for k, v in NAMES.items()}
        self.src._all = [dict(name=k, **v) for k, v in NAMES.items()]
        self.now = datetime(2026, 11, 29, tzinfo=timezone.utc)

    def test_records(self):
        r = sw.build_record("soon", self.src.get_name("soon"), TIP, self.now, 30, 7)
        self.assertEqual(r["status"], sw.STATUS_WARN)
        self.assertAlmostEqual(r["days_left"], 20.0, places=1)
        r = sw.build_record("gone", self.src.get_name("gone"), TIP, self.now, 30, 7)
        self.assertEqual(r["status"], sw.STATUS_EXPIRED)
        r = sw.build_record("nope", self.src.get_name("nope"), TIP, self.now, 30, 7)
        self.assertEqual(r["status"], sw.STATUS_NOT_FOUND)

    def test_exit_codes(self):
        recs = [sw.build_record(n, self.src.get_name(n), TIP, self.now, 30, 7)
                for n in ("longlived", "soon")]
        self.assertEqual(sw.worst_exit_code(recs), 1)
        recs.append(sw.build_record("gone", self.src.get_name("gone"),
                                    TIP, self.now, 30, 7))
        self.assertEqual(sw.worst_exit_code(recs), 2)

    def test_ics_has_alarms(self):
        recs = [sw.build_record("soon", self.src.get_name("soon"),
                                TIP, self.now, 30, 7)]
        ics = sw.make_ics(recs, self.now)
        self.assertIn("BEGIN:VCALENDAR", ics)
        self.assertIn("@soon expires", ics)
        self.assertEqual(ics.count("BEGIN:VALARM"), 3)
        self.assertIn("TRIGGER:-P30D", ics)


class TestFakeNode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), FakeNodeHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_rpc_roundtrip(self):
        node = sw.Node("http://127.0.0.1:%d" % self.port)
        src = sw.NodeSource(node)
        self.assertEqual(src.get_tip(), TIP)
        self.assertEqual(src.get_name("soon")["validUntil"], TIP + 20 * 576)
        self.assertIsNone(src.get_name("missing"))
        self.assertEqual(len(src.get_all()), len(NAMES))

    def test_cli_check_exit_code(self):
        url = "http://127.0.0.1:%d" % self.port
        self.assertEqual(sw.main(["--rpc-url", url, "check", "longlived"]), 0)
        self.assertEqual(sw.main(["--rpc-url", url, "check", "soon"]), 1)
        self.assertEqual(sw.main(["--rpc-url", url, "check", "criticalname"]), 2)
        self.assertEqual(sw.main(["--rpc-url", url, "check", "missing"]), 2)


class FakeExplorerHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/api/sparknames"):
            data = [dict(name=k, **v) for k, v in NAMES.items()]
        elif self.path.startswith("/api/status"):
            data = {"info": {"blocks": TIP}}
        else:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestExplorer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), FakeExplorerHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_explorer_roundtrip(self):
        src = sw.ExplorerSource(self.base)
        self.assertEqual(src.get_tip(), TIP)
        self.assertEqual(src.get_name("SOON")["validUntil"], TIP + 20 * 576)
        self.assertIsNone(src.get_name("missing"))
        self.assertEqual(len(src.get_all()), len(NAMES))


if __name__ == "__main__":
    unittest.main()
