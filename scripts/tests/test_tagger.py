"""Task #379: the tagger page, and the gate around it.

Pins down, over real HTTP:
- every tagger route is in the fail-closed classification table: /tagger and
  GET /api/tagger are PIN reads, POST /api/photo/tags is a PIN + CSRF write —
  the same gate every other mutation answers to (auth same as wall routes);
- without a session the page redirects to /login and the APIs refuse;
- a signed-in correction stores source=human tags, replaces every tag in the
  corrected dimension, survives a machine re-tag, and a correction the
  tagger would never write (people, curation, free text) is refused with
  nothing changed;
- the page shell serves signed-in, redirects unsigned, and carries the way
  home like every other page.

Run: python3 -m pytest tests/test_tagger.py -q
"""

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memoryvault import config, db  # noqa: E402
from memoryvault import tag as tagmod  # noqa: E402
from memoryvault.constellation import auth  # noqa: E402
from memoryvault.constellation import server as srv  # noqa: E402

PIN = "7431"
TLS = {"X-Forwarded-Proto": "https"}
HTML = {"Accept": "text/html,application/xhtml+xml"}


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="mv-tagger-"))
        cls._saved = (config.LIBRARY_ROOT, config.DB_PATH)
        config.LIBRARY_ROOT = cls.tmp / "library"
        config.DB_PATH = config.LIBRARY_ROOT / "photos.db"
        db.init(config.DB_PATH).close()
        os.environ["MEMORYVAULT_PIN_FILE"] = str(cls.tmp / "pin.json")
        os.environ.pop("MEMORYVAULT_REQUIRE_TLS", None)
        cls._saved_db = srv.Handler.condb
        srv.Handler.condb = srv.ConstellationDB(config.DB_PATH)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        srv.Handler.condb = cls._saved_db
        config.LIBRARY_ROOT, config.DB_PATH = cls._saved
        os.environ.pop("MEMORYVAULT_PIN_FILE", None)

    def setUp(self):
        auth.SESSIONS.clear()
        auth.LOCKOUT.clear()
        auth.set_pin(PIN)
        wconn = db.connect(config.DB_PATH)
        try:
            wconn.execute("DELETE FROM tags")
            wconn.execute("DELETE FROM photos")
            wconn.execute(
                "INSERT INTO photos(sha256,status,created_at,taken_at) "
                "VALUES ('abc123','tagged','now','2019-07-01')")
            wconn.commit()
            self.photo_id = wconn.execute(
                "SELECT id FROM photos").fetchone()[0]
        finally:
            wconn.close()

    # ── plumbing ────────────────────────────────────────────────────────

    def req(self, method, path, headers=None, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = json.dumps(body).encode() if body is not None else None
        h = dict(headers or {})
        if data is not None:
            h["Content-Type"] = "application/json"
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        return (r.status, dict(r.getheaders()), r.read(),
                r.msg.get_all("Set-Cookie") or [])

    def signIn(self):
        status, _, _, cookies = self.req("POST", "/api/auth/login", TLS,
                                         {"pin": PIN})
        self.assertEqual(status, 200)
        jar = {}
        for c in cookies:
            k, v = c.split(";", 1)[0].split("=", 1)
            jar[k] = v
        return {"Cookie": "; ".join(f"{k}={v}" for k, v in jar.items()), **TLS}

    def session(self):
        """Signed-in headers: session cookie + the CSRF token the page's JS
        echoes from its readable mv_csrf cookie."""
        h = self.signIn()
        jar = dict(p.split("=", 1) for p in h["Cookie"].split("; "))
        return {**h, auth.CSRF_HEADER: jar[auth.CSRF_COOKIE]}

    def tag_rows(self, dimension=None):
        with db.connect(config.DB_PATH, readonly=True) as conn:
            sql = "SELECT dimension,value,source FROM tags"
            rows = conn.execute(
                sql + (" WHERE dimension = ?" if dimension else "") +
                " ORDER BY dimension, value",
                (dimension,) if dimension else ()).fetchall()
        return [tuple(r)[1:] for r in rows]

    def machine_retag(self, raw):
        """Run the real pipeline store over a fresh connection, like the
        nightly tag worker would."""
        conn = db.connect(config.DB_PATH)
        try:
            tagmod.store_tags(conn, self.photo_id, raw, tagmod.load_schema(),
                              "2019-07-01", replace=True)
            conn.commit()
        finally:
            conn.close()


class ClassificationTest(_Base):
    def test_expected_classification_is_exact(self):
        self.assertEqual(auth.classify("/tagger"), auth.PIN)
        self.assertEqual(auth.classify("/api/tagger"), auth.PIN)
        self.assertEqual(auth.classify("/api/photo/tags"), auth.PIN_WRITE)

    def test_served_routes_match_the_table(self):
        # the same source-scan discipline test_auth uses: the dispatcher's
        # own branch conditions must all appear in the classification table
        import re
        src = Path(srv.__file__).read_text(encoding="utf-8")
        exact = set(re.findall(r'url\.path == "([^"]+)"', src))
        exact |= set(re.findall(r'path == "([^"]+)"', src))
        exact |= set(srv.PAGES)
        missing = sorted(p for p in exact if auth.classify(p) is None)
        self.assertEqual(missing, [], f"unclassified: {missing}")


class GateTest(_Base):
    def test_page_redirects_to_login_without_session(self):
        status, headers, _, _ = self.req("GET", "/tagger", {**TLS, **HTML})
        self.assertEqual(status, 303)
        self.assertTrue(headers["Location"].startswith("/login?next=/tagger"))

    def test_read_and_write_refuse_without_session(self):
        self.assertEqual(self.req("GET", "/api/tagger", TLS)[0], 401)
        self.assertEqual(self.req("POST", "/api/photo/tags", TLS,
                                  {"photo_id": self.photo_id, "tags": {}})[0], 401)
        self.assertEqual(self.tag_rows(), [], "a refusing write stored nothing")

    def test_write_with_session_but_without_csrf_is_refused(self):
        h = self.signIn()
        for csrf in (None, "nope"):
            headers = {**h, **({auth.CSRF_HEADER: csrf} if csrf else {})}
            status, *_ = self.req(
                "POST", "/api/photo/tags", headers,
                {"photo_id": self.photo_id, "tags": {"occasion": "Birthday"}})
            self.assertEqual(status, 403, csrf)
        self.assertEqual(self.tag_rows(), [])

    def test_read_does_not_need_the_csrf_header(self):
        status, *_ = self.req("GET", f"/api/tagger?photo={self.photo_id}",
                                self.signIn())
        self.assertEqual(status, 200)

    def test_post_to_a_read_route_is_405(self):
        status, *_ = self.req("POST", "/api/tagger", self.session(), {})
        self.assertEqual(status, 405)


class TaggerFlowTest(_Base):
    def setUp(self):
        super().setUp()
        self.signed = self.session()
        self.machine_retag({"occasion": "Graduation"})

    def test_signed_in_read_describes_the_photo(self):
        status, headers, body, _ = self.req("GET", "/api/tagger?photo=%d"
                                         % self.photo_id, self.signed)
        self.assertEqual(status, 200)
        d = json.loads(body)
        self.assertEqual(d["photo"]["id"], self.photo_id)
        self.assertEqual(d["tags"]["occasion"]["values"], ["Graduation"])
        self.assertEqual(d["tags"]["occasion"]["source"], "machine")
        for dim in ("occasion", "location", "emotion", "year"):
            self.assertIn(dim, d["editable"])
        self.assertNotIn("people", d["editable"])
        self.assertNotIn("curation", d["editable"])

    def test_unknown_photo_is_404(self):
        self.assertEqual(
            self.req("GET", "/api/tagger?photo=999999", self.signed)[0], 404)
        self.assertEqual(
            self.req("POST", "/api/photo/tags", self.signed,
                     {"photo_id": 999999, "tags": {"occasion": "Birthday"}})[0],
            404)

    def test_correction_stored_as_human_and_survives_retag(self):
        status, _, body, _ = self.req(
            "POST", "/api/photo/tags", self.signed,
            {"photo_id": self.photo_id, "tags": {"occasion": "Birthday"}})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body),
                         {"ok": True, "stored": [{"dimension": "occasion",
                                                  "value": "Birthday"}]})
        self.assertEqual([v for v, s in self.tag_rows("occasion")],
                         ["Birthday"])
        self.assertEqual(sorted(self.tag_rows("occasion"))[0][1], "human")
        # nothing else moved — the EXIF year is still the machine's
        self.assertEqual([(v, s) for v, s in self.tag_rows("year")],
                         [("2019", "machine")])
        # the nightly worker re-runs with the new schema version…
        self.machine_retag({"occasion": "Graduation"})
        # …and the person's answer still stands
        status, _, body, _ = self.req("GET", "/api/tagger?photo=%d"
                                   % self.photo_id, self.signed)
        d = json.loads(body)
        self.assertEqual(d["tags"]["occasion"]["values"], ["Birthday"])
        self.assertEqual(d["tags"]["occasion"]["source"], "human")

    def test_multi_dimension_correction(self):
        self.machine_retag({"emotion": ["Neutral"],
                            "activity": ["Reading"]})
        status, *_ = self.req(
            "POST", "/api/photo/tags", self.signed,
            {"photo_id": self.photo_id, "tags": {"emotion": ["Joyful", "Proud"]}})
        self.assertEqual(status, 200)
        human = sorted(v for v, s in self.tag_rows("emotion") if s == "human")
        self.assertEqual(human, ["Joyful", "Proud"])
        self.assertEqual([v for v, s in self.tag_rows("activity")], ["Reading"])

    def test_year_correction_replaces_the_photo_date(self):
        self.machine_retag({})  # stamps the EXIF year
        self.assertEqual([v for v, s in self.tag_rows("year")], ["2019"])
        status, *_ = self.req("POST", "/api/photo/tags", self.signed,
                                {"photo_id": self.photo_id,
                                 "tags": {"year": "1987"}})
        self.assertEqual(status, 200)
        self.assertEqual([(v, s) for v, s in self.tag_rows("year")],
                         [("1987", "human")])
        self.machine_retag({})  # EXIF speaks again — the human year wins
        self.assertEqual(sorted(self.tag_rows("year")),
                         [("1987", "human")])

    def test_refused_corrections_change_nothing(self):
        self.machine_retag({"occasion": "Graduation"})
        before = self.tag_rows()
        for bad in ({"people": "Bailey"}, {"curation": "Trash"},
                    {"occasion": "Not A Value"}, {"occasion": []},
                    {"year": "87"}, {"year": []},
                    {"occasion": "Birthday", "people": "Bailey"},
                    # the schema's value counts hold for a direct POST too
                    {"occasion": ["Graduation", "Birthday"]},
                    {"emotion": ["Joyful", "Tender", "Funny", "Proud",
                                 "Chaotic"]},
                    {"year": ["1999", "2004"]},
                    {"occasion": "Birthday", "activity": ["Sports", "Cooking",
                                                          "Gaming"]},
                    {"occasion": [["Birthday"]]}):
            with self.subTest(bad=bad):
                status, _, body, _ = self.req(
                    "POST", "/api/photo/tags", self.signed,
                    {"photo_id": self.photo_id, "tags": bad})
                self.assertEqual(status, 400, bad)
                self.assertIn("error", json.loads(body))
        self.assertEqual(self.tag_rows(), before,
                         "a refused correction changed the library")

    def test_a_multi_dimension_takes_up_to_its_max(self):
        status, *_ = self.req(
            "POST", "/api/photo/tags", self.signed,
            {"photo_id": self.photo_id,
             "tags": {"emotion": ["Joyful", "Tender", "Funny"]}})
        self.assertEqual(status, 200)
        self.assertEqual([v for v, s in self.tag_rows("emotion")],
                         ["Funny", "Joyful", "Tender"])

    def test_a_repeated_value_is_stored_once(self):
        status, _, body, _ = self.req(
            "POST", "/api/photo/tags", self.signed,
            {"photo_id": self.photo_id,
             "tags": {"occasion": ["Birthday", "Birthday"],
                      "emotion": ["Joyful", "Joyful", "Proud", "Proud"],
                      "year": ["1987", "1987"]}})
        self.assertEqual(status, 200)
        self.assertEqual(
            [(s["dimension"], s["value"]) for s in json.loads(body)["stored"]],
            [("occasion", "Birthday"), ("emotion", "Joyful"),
             ("emotion", "Proud"), ("year", "1987")])
        self.assertEqual(self.tag_rows("occasion"), [("Birthday", "human")])
        self.assertEqual(self.tag_rows("emotion"),
                         [("Joyful", "human"), ("Proud", "human")])
        self.assertEqual(self.tag_rows("year"), [("1987", "human")])

    def test_a_photo_the_page_would_not_list_is_404(self):
        """Trashed, removed, vaulted and purged photos are hidden from the
        recent list; asking for one by id reads and corrects nothing."""
        hidden = []
        wconn = db.connect(config.DB_PATH)
        try:
            for i, status in enumerate(("vaulted", "purged", "review",
                                        "discovered")):
                cur = wconn.execute(
                    "INSERT INTO photos(sha256,status,created_at,taken_at) "
                    "VALUES (?,?,'now','2019-07-01')", (f"st{i}", status))
                hidden.append((status, cur.lastrowid))
            for i, curation in enumerate(("Trash", "Removed", "Delete")):
                cur = wconn.execute(
                    "INSERT INTO photos(sha256,status,created_at,taken_at) "
                    "VALUES (?,'tagged','now','2019-07-01')", (f"cu{i}",))
                wconn.execute(
                    "INSERT INTO tags(photo_id,dimension,value,confidence,"
                    "model_version,source) VALUES (?,?,?,?,?,?)",
                    (cur.lastrowid, "curation", curation, 1.0, "test", "machine"))
                hidden.append((curation, cur.lastrowid))
            wconn.commit()
        finally:
            wconn.close()
        before = self.tag_rows()
        status, _, body, _ = self.req("GET", "/api/tagger", self.signed)
        self.assertEqual(status, 200)
        self.assertEqual([p["id"] for p in json.loads(body)["recent"]],
                         [self.photo_id])
        for why, pid in hidden:
            with self.subTest(hidden=why):
                self.assertEqual(
                    self.req("GET", "/api/tagger?photo=%d" % pid,
                             self.signed)[0], 404)
                self.assertEqual(
                    self.req("POST", "/api/photo/tags", self.signed,
                             {"photo_id": pid,
                              "tags": {"occasion": "Birthday"}})[0], 404)
        self.assertEqual(self.tag_rows(), before,
                         "a hidden photo was corrected")

    def test_empty_payload_is_400(self):
        status, *_ = self.req("POST", "/api/photo/tags", self.signed,
                                {"photo_id": self.photo_id, "tags": {}})
        self.assertEqual(status, 400)
        status, *_ = self.req("POST", "/api/photo/tags", self.signed, {})
        self.assertEqual(status, 400)


class PageShellTest(_Base):
    def test_page_serves_signed_in_with_the_way_home(self):
        status, headers, body, _ = self.req("GET", "/tagger",
                                         {**HTML, **self.session()})
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn(srv.NAV_TAG, body)
        self.assertIn(b'href="/menu"', body)

    def test_page_shell_needs_no_db(self):
        # a missing/locked library still gives a person the page
        config.DB_PATH = self.tmp / "not-there.db"
        try:
            status, _, body, _ = self.req("GET", "/tagger",
                                          {**TLS, **HTML})
            self.assertEqual(status, 303)  # still gated, never a 500
        finally:
            config.DB_PATH = self._saved[1]


if __name__ == "__main__":
    unittest.main()
