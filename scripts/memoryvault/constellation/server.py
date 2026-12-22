"""The Brain — LAN web server. Stdlib only, read-only DB.

Endpoints:
  GET /                          explore mode
  GET /ambient                   ambient brain-wall mode
  GET /api/start?mode=...        pick a seed neuron (on-this-day weighted)
  GET /api/neighborhood?id=&k=   focused node + 1-hop neighbors + edges
  GET /api/photo?id=             side-panel detail (tags, why-related)
  GET /thumb/<sha16>.jpg         thumbnail
"""

import hmac
import html
import json
import random
import sqlite3
import sys
import tempfile
import traceback
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from .. import config
from ..db import connect
from . import auth

STATIC_DIR = Path(__file__).parent / "static"
DEFAULT_K = 8
# The /api/dbg beacon log. Never a hardcoded /tmp/: a Windows host has no such
# directory, and a telemetry beacon must not be able to 500 its route (RC
# 445/448) — the handler drops the line when the write raises OSError.
DBG_LOG = str(Path(tempfile.gettempdir()) / "constellation-dbg.log")

# What the tagger page may show and correct — the same photos the gallery
# shows: screened safe, and not curated away.
_TAGGER_VISIBLE = (
    "status IN ('screened','tagged','noted') AND id NOT IN "
    "(SELECT photo_id FROM tags WHERE dimension = 'curation' "
    "AND value IN ('Trash','Removed','Delete'))"
)


def _node(row) -> dict:
    keys = row.keys()
    kind = row["media_kind"] if "media_kind" in keys else "photo"
    n = {
        "id": row["id"],
        "thumb": f"/thumb/{row['sha256'][:16]}.jpg",
        "display": f"/display/{row['sha256'][:16]}.jpg",
        "taken_at": row["taken_at"],
        "label": (row["taken_at"] or "")[:10],
        "kind": kind,
    }
    if kind == "video":
        n["video"] = f"/video/{row['sha256'][:16]}"   # playable original
        if "duration" in keys and row["duration"]:
            n["duration"] = row["duration"]
    if "placard" in keys and row["placard"]:
        n["placard"] = row["placard"]
    return n


DISPLAY_MAX_PX = 2048


def _display_rendition(conn, sha16: str) -> Path | None:
    """Full-screen rendition: the original downscaled to <= 1600px JPEG,
    generated on first request and cached. Re-encoding also makes HEIC
    originals viewable in every browser."""
    out = config.LIBRARY_ROOT / "display" / f"{sha16}.jpg"
    if out.exists():
        return out
    row = conn.execute(
        "SELECT library_path FROM photos WHERE sha256 LIKE ?", (sha16 + "%",)
    ).fetchone()
    if not row or not row["library_path"]:
        return None
    src = config.LIBRARY_ROOT / row["library_path"]
    if not src.exists():
        return None
    from PIL import Image, ImageOps

    from ..describe import apply_orientation

    orientation = None
    try:
        o = conn.execute(
            "SELECT d.orientation FROM descriptions d JOIN photos p "
            "ON p.id = d.photo_id WHERE p.sha256 LIKE ?", (sha16 + "%",)
        ).fetchone()
        orientation = o["orientation"] if o else None
    except sqlite3.OperationalError:
        pass  # descriptions table not created yet
    out.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        im = apply_orientation(im, orientation)
        im.thumbnail((DISPLAY_MAX_PX, DISPLAY_MAX_PX))
        im.save(out, "JPEG", quality=88)
    return out


class ConstellationDB:
    def __init__(self, db_path: Path):
        self.db_path = db_path

    def conn(self):
        return connect(self.db_path, readonly=True)

    # Category graph (the default view): neurons are tag values, dendrite
    # weights are photo co-occurrence counts. "None"-ish values are noise.
    _SKIP_VALUES = ("none", "unknown", "n/a", "", "no pets", "not funny",
                    "important", "good", "neutral", "casual", "solo",
                    "kept", "delete", "removed", "posing")

    # Whole dimensions that are pipeline bookkeeping, not memories. They were
    # also the largest neurons on screen (rescreen-passed alone was 33k photos,
    # bigger than any real category) and, because they co-occur with nearly
    # everything, they generated most of the graph's edges.
    _SKIP_DIMS = ("screen_check", "screencap_check", "curation_check",
                  "curation", "quality")

    # Individual values that are catch-alls or judgements rather than subjects.
    _SKIP_PAIRS = (("group_size", "no people"),
                   ("occasion", "everyday"),
                   ("sentiment", "why do we still have this"))

    _cat_cache: dict = {}

    _idx_cache: tuple | None = None

    def category_index(self, conn) -> dict:
        """Every category with its count — the Index overlay's data. No edge
        math (that's what makes categories() expensive), same skip filters,
        cached like the sphere's data."""
        import time as _t

        if self._idx_cache and _t.time() - self._idx_cache[0] < 600:
            return self._idx_cache[1]
        rows = conn.execute(
            "SELECT dimension, value, COUNT(*) c FROM tags "
            "WHERE dimension NOT IN ('curation', 'curation_reason') "
            "GROUP BY dimension, value HAVING c >= 2 ORDER BY c DESC"
        ).fetchall()
        cats = []
        for r in rows:
            dim = r["dimension"].strip().lower()
            val = r["value"].strip().lower()
            if dim in self._SKIP_DIMS or val in self._SKIP_VALUES:
                continue
            if (dim, val) in self._SKIP_PAIRS:
                continue
            cats.append({"dim": r["dimension"], "value": r["value"],
                         "count": r["c"]})
        total = conn.execute(
            "SELECT COUNT(*) c FROM photos WHERE status IN "
            "('screened','tagged','noted')").fetchone()["c"]
        result = {"categories": cats, "total": total}
        self._idx_cache = (_t.time(), result)
        return result

    def categories(self, conn, top: int = 40, min_count: int = 2, k: int = 6) -> dict:
        import time as _t

        ck = (top, min_count, k)
        hit = self._cat_cache.get(ck)
        if hit and _t.time() - hit[0] < 600:
            return hit[1]
        rows = conn.execute(
            "SELECT dimension, value, COUNT(*) AS c FROM tags "
            "WHERE dimension != 'curation_reason' "
            "GROUP BY dimension, value HAVING c >= ? ORDER BY c DESC LIMIT ?",
            (min_count, top * 4),
        ).fetchall()

        def keep(r) -> bool:
            dim = r["dimension"].strip().lower()
            val = r["value"].strip().lower()
            if dim in self._SKIP_DIMS or val in self._SKIP_VALUES:
                return False
            return (dim, val) not in self._SKIP_PAIRS

        nodes = [
            {"key": f"{r['dimension']}:{r['value']}", "dim": r["dimension"],
             "value": r["value"], "count": r["c"]}
            for r in rows if keep(r)
        ][:top]
        keys = {n["key"] for n in nodes}
        pairs = conn.execute(
            "SELECT t1.dimension d1, t1.value v1, t2.dimension d2, t2.value v2, "
            "COUNT(*) w FROM tags t1 JOIN tags t2 ON t1.photo_id = t2.photo_id "
            "AND (t1.dimension || ':' || t1.value) < (t2.dimension || ':' || t2.value) "
            "GROUP BY 1, 2, 3, 4 HAVING w >= 2 ORDER BY w DESC"
        ).fetchall()
        per_node: dict[str, int] = {}
        edges = []
        for p in pairs:
            a, b = f"{p['d1']}:{p['v1']}", f"{p['d2']}:{p['v2']}"
            if a not in keys or b not in keys:
                continue
            if per_node.get(a, 0) >= k and per_node.get(b, 0) >= k:
                continue
            per_node[a] = per_node.get(a, 0) + 1
            per_node[b] = per_node.get(b, 0) + 1
            edges.append({"a": a, "b": b, "weight": p["w"]})
        result = {"nodes": nodes, "edges": edges}
        self._cat_cache[ck] = (_t.time(), result)
        return result

    def category_photos(self, conn, dim: str, value: str, limit: int = 48,
                        offset: int = 0) -> dict:
        rows = conn.execute(
            "SELECT p.* FROM photos p JOIN tags t ON t.photo_id = p.id "
            "WHERE t.dimension = ? AND t.value = ? "
            "ORDER BY p.taken_at IS NULL, p.taken_at DESC LIMIT ? OFFSET ?",
            (dim, value, limit, offset),
        ).fetchall()
        total = conn.execute(
            "SELECT COUNT(*) c FROM tags WHERE dimension = ? AND value = ?",
            (dim, value),
        ).fetchone()["c"]
        return {"dim": dim, "value": value, "count": total,
                "photos": [_node(r) for r in rows]}

    _NOT_TRASH = (
        "AND id NOT IN (SELECT photo_id FROM tags "
        "WHERE dimension = 'curation' AND value IN ('Trash','Removed','Delete')) "
    )

    def progress(self, conn) -> dict:
        q = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
        discovered = q("SELECT COUNT(*) FROM files")
        ingested = q("SELECT COUNT(*) FROM photos")
        screened = q("SELECT COUNT(*) FROM photos "
                     "WHERE status IN ('screened','tagged','noted')")
        tagged = q("SELECT COUNT(*) FROM photos WHERE status IN ('tagged','noted')")
        trash = q("SELECT COUNT(DISTINCT photo_id) FROM tags "
                  "WHERE dimension = 'curation' AND value = 'Trash'")
        vaulted = int((conn.execute(
            "SELECT value FROM stats WHERE key = 'vaulted_total'"
        ).fetchone() or [0])[0])
        review = int((conn.execute(
            "SELECT value FROM stats WHERE key = 'review_total'"
        ).fetchone() or [0])[0])
        errors = q("SELECT COUNT(*) FROM errors WHERE resolved = 0")
        active = conn.execute(
            "SELECT stage, started_at FROM runs WHERE finished_at IS NULL "
            "ORDER BY id DESC LIMIT 1").fetchone()
        # quality sweeps: done vs live totals (photos can leave a sweep's
        # queue mid-run — vaulted, purged — so totals are computed fresh)
        visible = ("FROM photos WHERE status IN ('screened','tagged','noted') "
                   "AND library_path IS NOT NULL ")
        not_trash = ("AND id NOT IN (SELECT photo_id FROM tags WHERE "
                     "dimension = 'curation' AND value = 'Trash') ")
        retag_done = q("SELECT COUNT(DISTINCT photo_id) FROM tags "
                       "WHERE model_version LIKE '%@schema-2.0'")
        retag_total = q(f"SELECT COUNT(*) {visible}{not_trash}")
        rescue_done = q("SELECT COUNT(*) FROM tags "
                        "WHERE dimension = 'curation_check'")
        rescue_total = rescue_done + q(
            f"SELECT COUNT(*) {visible}"
            "AND id IN (SELECT photo_id FROM tags WHERE "
            " dimension = 'curation' AND value = 'Trash') "
            "AND id NOT IN (SELECT photo_id FROM tags WHERE "
            " dimension = 'curation_check')")
        rescreen_done = q("SELECT COUNT(*) FROM tags "
                          "WHERE dimension = 'screen_check'")
        rescreen_total = rescreen_done + q(
            f"SELECT COUNT(*) {visible}"
            "AND id NOT IN (SELECT photo_id FROM tags WHERE "
            " dimension = 'screen_check')")
        try:
            desc_done = q("SELECT COUNT(*) FROM descriptions")
            desc_total = desc_done + q(
                f"SELECT COUNT(*) {visible}{not_trash}"
                "AND id NOT IN (SELECT photo_id FROM descriptions)")
        except sqlite3.OperationalError:
            desc_done, desc_total = 0, 0
        sweeps = [
            {"key": "retag", "label": "Re-tag (schema v2)",
             "done": retag_done, "total": retag_total},
            {"key": "rescue", "label": "Trash rescue (7B review)",
             "done": rescue_done, "total": rescue_total},
            {"key": "rescreen", "label": "NSFW re-screen",
             "done": rescreen_done, "total": rescreen_total},
            {"key": "describe", "label": "Captions + OCR + orientation",
             "done": desc_done, "total": desc_total},
        ]
        # video processing funnel — files discovered as video, then how far
        # they've moved through ingest -> screen -> tag -> caption
        vid_files = q("SELECT COUNT(*) FROM files WHERE media_kind = 'video'")
        vid_ingested = q("SELECT COUNT(*) FROM photos WHERE media_kind = 'video'")
        vid_screened = q("SELECT COUNT(*) FROM photos WHERE media_kind = 'video' "
                         "AND status IN ('screened','tagged','noted')")
        vid_tagged = q("SELECT COUNT(*) FROM photos WHERE media_kind = 'video' "
                       "AND status IN ('tagged','noted')")
        try:
            vid_captioned = q("SELECT COUNT(*) FROM descriptions d "
                              "JOIN photos p ON p.id = d.photo_id "
                              "WHERE p.media_kind = 'video'")
        except sqlite3.OperationalError:
            vid_captioned = 0
        videos = {"discovered": vid_files, "ingested": vid_ingested,
                  "screened": vid_screened, "tagged": vid_tagged,
                  "captioned": vid_captioned}
        return {
            "sweeps": sweeps,
            "videos": videos,
            "discovered": discovered,
            "ingested": ingested,
            "screen_done": screened + vaulted + review,
            # what can actually appear on a wall: screened, still in the
            # library, not curated to Trash (vaulted/review never count)
            "viewable": retag_total,
            "screen_total": ingested,
            "tag_done": tagged,
            "tag_total": max(0, ingested - trash),
            "trash": trash, "vaulted": vaulted, "review": review,
            "errors": errors,
            "active_stage": active["stage"] if active else None,
        }

    def start_node(self, conn) -> int | None:
        # on-this-day is a nice seed SOMETIMES — preferring it always meant
        # every dead-ended walk reseeded from the same two dozen anniversary
        # photos and the show looped a handful of pictures forever
        row = None
        if random.random() < 0.3:
            today = datetime.now().strftime("%m-%d")
            row = conn.execute(
                "SELECT id FROM photos WHERE status IN ('screened','tagged','noted') "
                + self._NOT_TRASH +
                "AND substr(taken_at, 6, 5) = ? ORDER BY RANDOM() LIMIT 1",
                (today,),
            ).fetchone()
        if not row:
            row = conn.execute(
                "SELECT id FROM photos WHERE status IN ('screened','tagged','noted') "
                + self._NOT_TRASH + "ORDER BY RANDOM() LIMIT 1"
            ).fetchone()
        return row["id"] if row else None

    def neighborhood(self, conn, photo_id: int, k: int) -> dict:
        focus = conn.execute(
            "SELECT * FROM photos WHERE id = ?", (photo_id,)
        ).fetchone()
        if not focus:
            return {"nodes": [], "edges": [], "focus": None}

        edges = conn.execute(
            "SELECT * FROM photo_edges WHERE photo_id_a = ? OR photo_id_b = ? "
            "ORDER BY weight DESC",
            (photo_id, photo_id),
        ).fetchall()

        per_rel: dict[str, list] = {}
        picked = []
        for e in edges:
            rel = e["relation"]
            per_rel.setdefault(rel, [])
            if len(per_rel[rel]) < k:
                per_rel[rel].append(e)
                picked.append(e)

        ids = {photo_id}
        for e in picked:
            ids.add(e["photo_id_a"])
            ids.add(e["photo_id_b"])
        rows = conn.execute(
            f"SELECT * FROM photos WHERE id IN ({','.join('?' * len(ids))})",
            list(ids),
        ).fetchall()

        # edges among the neighbor set too, so the local web looks alive
        extra = conn.execute(
            f"SELECT * FROM photo_edges WHERE photo_id_a IN ({','.join('?' * len(ids))}) "
            f"AND photo_id_b IN ({','.join('?' * len(ids))})",
            list(ids) * 2,
        ).fetchall()

        return {
            "focus": photo_id,
            "nodes": [_node(r) for r in rows],
            "edges": [
                {"a": e["photo_id_a"], "b": e["photo_id_b"],
                 "relation": e["relation"], "weight": e["weight"]}
                for e in extra
            ],
        }

    def photo_detail(self, conn, photo_id: int) -> dict:
        row = conn.execute("SELECT * FROM photos WHERE id = ?", (photo_id,)).fetchone()
        if not row:
            return {}
        tags = {}
        for t in conn.execute(
            "SELECT dimension, value FROM tags WHERE photo_id = ?", (photo_id,)
        ):
            tags.setdefault(t["dimension"], []).append(t["value"])
        relations = {}
        for e in conn.execute(
            "SELECT relation, COUNT(*) AS n FROM photo_edges "
            "WHERE photo_id_a = ? OR photo_id_b = ? GROUP BY relation",
            (photo_id, photo_id),
        ):
            relations[e["relation"]] = e["n"]
        return {**_node(row), "tags": tags, "relations": relations}


DEBUG_TAG = b'<script src="/static/debug.js" defer></script>'
NAV_TAG = b'<script src="/static/nav.js" defer></script>'

# Every HTML page the server answers, and the file behind it. Served before
# the DB is opened (see do_GET) so no page can 500/503 on library state.
PAGES: dict[str, str] = {
    "/": "index.html", "/ambient": "index.html", "/memories": "index.html",
    "/menu": "menu.html", "/home": "menu.html", "/start": "start.html",
    "/wall": "wall.html",
    "/gallery": "gallery.html", "/people": "people.html",
    "/person": "person.html", "/node": "node.html",
    "/curation": "curation.html", "/progress": "progress.html",
    "/tagger": "tagger.html",
}


def page_bytes(path: str) -> bytes:
    """The page shell for `path`, read as UTF-8 bytes.

    Never Path.read_text() without an encoding: on Windows that decodes with
    the ANSI code page (cp1252), and index.html's UTF-8 bytes (0x90 in an
    emoji) made `/` answer 500 on every Windows install (task #388)."""
    page = (STATIC_DIR / PAGES[path]).read_bytes()
    if PAGES[path] == "index.html":
        # stamp asset URLs with their mtime: a reloaded page always
        # references the current JS/CSS, defeating mobile Chrome's
        # heuristic subresource cache (stale constellation.js bit us twice)
        for asset in ("constellation.css", "constellation.js"):
            v = int((STATIC_DIR / asset).stat().st_mtime)
            page = page.replace(f"/static/{asset}".encode(),
                                f"/static/{asset}?v={v}".encode())
    return page


DENY_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} \u2014 Constellation</title>
<style>body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b1020;
color:#e2e8f0;font:16px/1.5 -apple-system,'Segoe UI',Roboto,sans-serif}}
main{{max-width:34rem;padding:2rem}}h1{{font-size:1.4rem;color:#fbbf24}}
a{{color:#93c5fd}}</style></head>
<body><main><h1>{title}</h1><p>{text}</p>
<p><a href="/">Home</a> \u00b7 <a href="/menu">Menu</a></p></main></body></html>
"""


def _with_nav(page: bytes) -> bytes:
    """Inject the global way-home control (static/nav.js) into every HTML
    page, so no surface (curation, progress, a deep link) traps a person."""
    if NAV_TAG in page or b"</body>" not in page:
        return page
    return page.replace(b"</body>", NAV_TAG + b"\n</body>", 1)


def _with_debug_console(page: bytes) -> bytes:
    """Every served page gets the Debug Console include (Ctrl+Shift+D). The
    overlay's data endpoint is PIN-gated; the script itself is inert until
    toggled."""
    if DEBUG_TAG in page or b"</body>" not in page:
        return page
    return page.replace(b"</body>", DEBUG_TAG + b"\n</body>", 1)


def debug_state(db_path, since: str | None) -> dict:
    """GET /api/debug/state payload (fleet debug-console contract v1)."""
    from . import debugchecks, debuglog
    return {"product": "constellation",
            "now": datetime.now(timezone.utc).isoformat(
                timespec="microseconds").replace("+00:00", "Z"),
            "log": debuglog.entries(since),
            "checks": debugchecks.run_checks(db_path)}


class Handler(BaseHTTPRequestHandler):
    condb: ConstellationDB = None  # set by serve()

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body: bytes, ctype: str):
        if ctype == "text/html" and code == 200:
            body = _with_debug_console(_with_nav(body))
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # Thumbs/renditions are content-addressed (sha-named) — cache hard.
        # Everything else must revalidate: mobile Chrome's heuristic caching
        # served stale app JS through reloads without this.
        if self.path.startswith(("/thumb/", "/display/")):
            self.send_header("Cache-Control", "public, max-age=604800, immutable")
        else:
            self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj):
        self._send(200, json.dumps(obj).encode(), "application/json")

    # ── access control (V2 CP1) ─────────────────────────────────────────

    def _client(self) -> str:
        return self.client_address[0] if self.client_address else "?"

    def _is_tls(self) -> bool:
        # native TLS listener (the default install) or the loopback TLS proxy
        if getattr(self.server, "is_tls", False):
            return True
        return auth.request_is_tls(self._client(), self.headers)

    def _https_url(self, path: str) -> str | None:
        port = getattr(self.server, "tls_port", None)
        if not port:
            return None
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        if not host or any(c in host for c in "/\\ @"):
            return None
        return f"https://{host}:{port}{path}"

    def _cookies(self) -> dict:
        return auth.parse_cookies(self.headers.get("Cookie"))

    def _session(self):
        return auth.SESSIONS.get(self._cookies().get(auth.SESSION_COOKIE))

    def _deny(self, code: int, error: str, **extra):
        body = json.dumps({"error": error, **extra}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if "retry_after" in extra:
            self.send_header("Retry-After", str(extra["retry_after"]))
        self.end_headers()
        self.wfile.write(body)

    def _wants_page(self, path: str) -> bool:
        return (self.command == "GET" and path in PAGES
                and "text/html" in (self.headers.get("Accept") or ""))

    def _deny_page(self, code: int, title: str, text: str):
        """A denial a person can read, with a way home — never raw JSON in a
        browser tab. Text is fixed server copy, escaped anyway."""
        body = DENY_PAGE.format(title=html.escape(title), text=html.escape(text)).encode()
        body = _with_nav(body)
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _gate(self, path: str) -> bool:
        """True = go ahead. Otherwise the response has been sent."""
        cls = auth.classify(path)
        if cls is None:
            self._send(404, b"not found", "text/plain")
            return False
        if cls == auth.OPEN:
            return True
        if auth.require_tls() and not self._is_tls():
            target = self._https_url(self.path)
            if target and self.command == "GET" and not path.startswith("/api/"):
                self.send_response(308)
                self.send_header("Location", target)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return False
            if self._wants_page(path):
                self._deny_page(403, "This page needs the secure address",
                                "Private pages only open over https://, so the family PIN "
                                "never travels unencrypted. Open Constellation's https:// "
                                "address on this device, or ask the adult who set it up to "
                                "install the family certificate from this address: /ca.pem.")
                return False
            self._deny(403, "https required", https=target,
                       hint="open the https:// address; the PIN never travels unencrypted")
            return False
        if not auth.pin_configured():
            if self._wants_page(path):
                self._deny_page(503, "The family PIN isn't set yet",
                                "An adult needs to finish setup (mvault pin set) before "
                                "private pages can open.")
                return False
            self._deny(503, "family PIN not set", hint="run: mvault pin set")
            return False
        sess = self._session()
        if not sess:
            if self.command == "GET" and not path.startswith("/api/") \
                    and "text/html" in (self.headers.get("Accept") or ""):
                self.send_response(303)
                self.send_header("Location", f"/login?next={path}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return False
            self._deny(401, "family PIN required")
            return False
        if cls == auth.PIN_WRITE:
            got = self.headers.get(auth.CSRF_HEADER, "")
            if not got or not hmac.compare_digest(got, sess.csrf):
                self._deny(403, "csrf check failed")
                return False
        return True

    def _read_json_body(self, limit: int = 4096) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > limit:
            return {}
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _set_session_cookies(self, token: str, csrf: str):
        secure = "; Secure" if self._is_tls() else ""
        self.send_header("Set-Cookie", f"{auth.SESSION_COOKIE}={token}; Path=/; "
                         f"HttpOnly; SameSite=Strict; Max-Age={auth.ABSOLUTE_S}{secure}")
        # readable by the page's JS: it echoes this in the CSRF header
        self.send_header("Set-Cookie", f"{auth.CSRF_COOKIE}={csrf}; Path=/; "
                         f"SameSite=Strict; Max-Age={auth.ABSOLUTE_S}{secure}")

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/auth/login":
            if auth.require_tls() and not self._is_tls():
                self._deny(403, "https required")
                return
            if not auth.pin_configured():
                self._deny(503, "family PIN not set", hint="run: mvault pin set")
                return
            client = self._client()
            wait = auth.LOCKOUT.retry_after(client)
            if wait:
                self._deny(429, "too many tries", retry_after=wait)
                return
            pin = str(self._read_json_body().get("pin", ""))
            if not auth.check_pin(pin):
                auth.LOCKOUT.fail(client)
                self._deny(401, "wrong PIN")
                return
            auth.LOCKOUT.success(client)
            token, csrf = auth.SESSIONS.create()
            body = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._set_session_cookies(token, csrf)
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/auth/logout":
            auth.SESSIONS.revoke(self._cookies().get(auth.SESSION_COOKIE))
            self.send_response(204)
            self.send_header("Set-Cookie", f"{auth.SESSION_COOKIE}=; Path=/; Max-Age=0")
            self.send_header("Set-Cookie", f"{auth.CSRF_COOKIE}=; Path=/; Max-Age=0")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path == "/api/photo/tags":
            # A person's corrections from the tagger page. The same gate as
            # every other mutation: classification table, TLS, family PIN
            # session, CSRF header — _gate() refuses before the handler if any
            # of them are missing.
            if not self._gate(path):
                return
            from .. import tag as tagmod
            body = self._read_json_body()
            pid = str(body.get("photo_id", ""))
            tags = body.get("tags")
            if not pid.isdigit() or not isinstance(tags, dict) or not tags:
                self._deny(400, "no correction in this request")
                return
            wconn = connect(config.DB_PATH)
            try:
                # only a photo the tagger page would list can be corrected:
                # trashed, removed, vaulted and purged rows answer 404
                if wconn.execute("SELECT 1 FROM photos WHERE id = ? AND "
                                 + _TAGGER_VISIBLE,
                                 (int(pid),)).fetchone() is None:
                    self._deny(404, "no such photo")
                    return
                try:
                    stored = tagmod.store_human_tags(wconn, int(pid), tags)
                except ValueError as e:
                    self._send(400, json.dumps({"error": str(e)}).encode(),
                               "application/json")
                    return
            finally:
                wconn.close()
            self._json({"ok": True,
                        "stored": [{"dimension": d, "value": v}
                                   for d, v in stored]})
        else:
            self._send(404 if auth.classify(path) is None else 405,
                       b"not found", "text/plain")

    _VIDEO_CTYPE = {".mp4": "video/mp4", ".mov": "video/quicktime",
                    ".m4v": "video/x-m4v", ".webm": "video/webm",
                    ".3gp": "video/3gpp", ".avi": "video/x-msvideo"}

    def _serve_range(self, path):
        """Serve a file honoring a single Range request (206), so <video> can
        seek without downloading the whole clip. Falls back to full 200."""
        size = path.stat().st_size
        ctype = self._VIDEO_CTYPE.get(path.suffix.lower(), "application/octet-stream")
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        partial = False
        if rng and rng.startswith("bytes="):
            try:
                s, e = rng[6:].split("-", 1)
                start = int(s) if s else 0
                end = int(e) if e else size - 1
                end = min(end, size - 1)
                partial = 0 <= start <= end
            except ValueError:
                partial = False
        with open(path, "rb") as f:
            if partial:
                f.seek(start)
                body = f.read(end - start + 1)
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                body = f.read()
                self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=604800")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # player closed the connection (seek/stop) — normal

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if not self._gate(url.path):
            return
        if url.path == "/ca.pem":
            from . import tls
            ca = tls.paths()["ca_cert"]
            if ca.exists():
                self._send(200, ca.read_bytes(), "application/x-pem-file")
            else:
                self._send(404, b"no family certificate yet", "text/plain")
            return
        if url.path == "/login":
            self._send(200, (STATIC_DIR / "login.html").read_bytes(), "text/html")
            return
        if url.path == "/api/vault/folders":
            self._json({"folders": list(config.VAULT_FOLDERS)})
            return
        if url.path == "/api/setup/where":
            # "where do my photos live?" for the getting-started page. Paths
            # only (PIN-gated); answered before the DB opens so a fresh
            # install with no library yet still gets an answer.
            # Observational only: vault.state() never creates folders
            # (is_mounted() does in dir mode, so it must not be used here).
            from .. import vault as vaultmod
            try:
                vs = vaultmod.state()
            except Exception:  # noqa: BLE001 — a probe, never a crash
                vs = {"mode": config.VAULT_MODE, "available": False,
                      "encrypted": False, "state": "unknown"}
            self._json({
                "library": str(config.LIBRARY_ROOT),
                "originals": str(config.LIBRARY_ROOT / "originals"),
                "vault": str(config.VAULT_MOUNT),
                "vault_mode": vs["mode"],
                "vault_open": bool(vs["available"]),
                "vault_encrypted": bool(vs["encrypted"]),
                "vault_state": vs["state"],
                "vault_folders": list(config.VAULT_FOLDERS),
            })
            return
        if url.path == "/api/auth/status":
            self._json({"pin_set": auth.pin_configured(),
                        "signed_in": self._session() is not None,
                        "https": self._is_tls(),
                        "https_required": auth.require_tls(),
                        "share_enabled": auth.share_enabled()})
            return
        if url.path in ("/api/auth/login", "/api/auth/logout"):
            self._send(405, b"use POST", "text/plain")
            return
        if url.path == "/api/debug/state":
            # answered before the DB is opened: "the DB is down" is exactly
            # what the console must be able to report
            since = (q.get("since", [""])[0] or "").strip() or None
            body = json.dumps(debug_state(self.condb.db_path, since)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if url.path == "/api/photo/share" and not auth.share_enabled():
            self._deny(404, "sharing is off", hint="an adult can enable it in settings")
            return
        if url.path.startswith("/static/"):
            # page assets, like the shells below, never need the library
            f = STATIC_DIR / Path(url.path).name
            if f.is_file():
                ctype = ("text/css" if f.suffix == ".css" else
                         "image/png" if f.suffix == ".png" else
                         "application/javascript")
                self._send(200, f.read_bytes(), ctype)
            else:
                self._send(404, b"not found", "text/plain")
            return
        if url.path in PAGES:
            # Page shells never touch the DB: a missing/empty/locked library
            # must still give a human a page with a way home, and each page's
            # own API calls report "db unavailable" in place (task #388).
            self._send(200, page_bytes(url.path), "text/html")
            return
        try:
            conn = self.condb.conn()
        except sqlite3.OperationalError as e:
            # JSON so the frontend's res.ok/json() path degrades cleanly
            print(f"[constellation] 503 db unavailable: {e}", file=sys.stderr, flush=True)
            self._send(503, b'{"error": "db unavailable"}', "application/json")
            return
        try:
            if url.path == "/manifest.json":
                self._send(200, (STATIC_DIR / "manifest.json").read_bytes(),
                           "application/manifest+json")
            elif url.path == "/favicon.ico":
                # Chrome asks for this before it reads any <link rel="icon">,
                # and a 404 here is what left the desktop app window wearing a
                # generic globe. PNG bytes under an .ico name are fine.
                self._send(200, (STATIC_DIR / "icon-192.png").read_bytes(),
                           "image/png")
            elif url.path == "/sw.js":
                # served from the root so the service worker scope covers "/"
                self._send(200, (STATIC_DIR / "sw.js").read_bytes(),
                           "application/javascript")
            elif url.path == "/api/dbg":
                # fire-and-forget telemetry: a missing or unwritable log
                # directory drops the line, never the route (a 500 here is
                # what RC 445/448 hit where /tmp/ didn't exist).
                ua = self.headers.get("User-Agent", "?")
                try:
                    with open(DBG_LOG, "a") as fh:
                        fh.write(f"{url.query} UA={ua}\n")
                except OSError:
                    pass
                self._send(204, b"", "text/plain")
            elif url.path == "/api/people":
                rows = conn.execute(
                    "SELECT c.id, c.label, COUNT(f.id) n, "
                    " (SELECT f2.id FROM faces f2 WHERE f2.cluster_id = c.id "
                    "   ORDER BY f2.quality DESC LIMIT 1) fid "
                    "FROM face_clusters c JOIN faces f ON f.cluster_id = c.id "
                    "GROUP BY c.id HAVING n >= 2 ORDER BY n DESC LIMIT 120"
                ).fetchall()
                self._json({"clusters": [
                    {"id": r["id"], "label": r["label"], "count": r["n"],
                     "face": f"/face/{r['fid']}.jpg" if r["fid"] else None}
                    for r in rows]})
            elif url.path == "/api/person":
                # every face crop currently driving this name's people tag
                label = q.get("label", [""])[0].strip()
                rows = conn.execute(
                    "SELECT f.id, f.photo_id, p.sha256 "
                    "FROM faces f JOIN face_clusters c ON c.id = f.cluster_id "
                    "JOIN photos p ON p.id = f.photo_id "
                    "WHERE c.label = ? ORDER BY f.quality DESC LIMIT 1200",
                    (label,)).fetchall()
                self._json({"label": label, "faces": [
                    {"id": r["id"], "face": f"/face/{r['id']}.jpg",
                     "photo": f"/display/{r['sha256'][:16]}.jpg"}
                    for r in rows]})
            elif url.path == "/api/people/notthem":
                from ..faces import ban_face

                fid = int(q["face"][0])
                wconn = connect(config.DB_PATH)
                try:
                    self._json(ban_face(wconn, fid))
                finally:
                    wconn.close()
            elif url.path == "/api/people/removeall":
                # bulk-remove a labeled person's photos to the restorable
                # Removed bin. mode=solo touches only photos where every
                # detected face is theirs (family shots with the kids stay);
                # mode=all takes every photo carrying their people tag or a
                # face in their clusters. dry=1 just counts.
                label = q.get("label", [""])[0].strip()
                mode = q.get("mode", ["solo"])[0]
                dry = q.get("dry", ["0"])[0] == "1"
                if not label:
                    self._send(400, b'{"error": "label required"}',
                               "application/json")
                    return
                cids = [r["id"] for r in conn.execute(
                    "SELECT id FROM face_clusters WHERE label = ?",
                    (label,)).fetchall()]
                inc = ",".join("?" * len(cids)) or "NULL"
                if mode == "solo":
                    if not cids:
                        self._json({"label": label, "mode": mode, "count": 0})
                        return
                    rows = conn.execute(
                        f"SELECT photo_id FROM faces GROUP BY photo_id "
                        f"HAVING SUM(CASE WHEN cluster_id IN ({inc}) "
                        f"  THEN 1 ELSE 0 END) > 0 "
                        f"AND SUM(CASE WHEN cluster_id IN ({inc}) "
                        f"  THEN 0 ELSE 1 END) = 0", (*cids, *cids)).fetchall()
                else:
                    rows = conn.execute(
                        f"SELECT DISTINCT photo_id FROM ("
                        f"SELECT photo_id FROM tags WHERE dimension='people' "
                        f"  AND value = ? "
                        f"UNION SELECT photo_id FROM faces "
                        f"  WHERE cluster_id IN ({inc}))",
                        (label, *cids)).fetchall()
                pids = [r["photo_id"] for r in rows]
                if dry:
                    self._json({"label": label, "mode": mode,
                                "count": len(pids)})
                    return
                wconn = connect(config.DB_PATH)
                try:
                    for pid in pids:
                        wconn.execute(
                            "DELETE FROM tags WHERE photo_id = ? AND "
                            "dimension IN ('curation','curation_reason')",
                            (pid,))
                        wconn.execute(
                            "INSERT OR IGNORE INTO tags (photo_id, dimension, "
                            "value, confidence, model_version) VALUES "
                            "(?, 'curation', 'Removed', 1.0, 'user-1.0')",
                            (pid,))
                        wconn.execute(
                            "INSERT OR IGNORE INTO tags (photo_id, dimension, "
                            "value, confidence, model_version) VALUES "
                            "(?, 'curation_reason', ?, 1.0, 'user-1.0')",
                            (pid, f"person-removed:{label}"))
                    wconn.commit()
                finally:
                    wconn.close()
                self._json({"label": label, "mode": mode,
                            "removed": len(pids)})
            elif url.path == "/api/people/label":
                from ..faces import label_cluster

                cid = int(q["cluster"][0])
                label = q.get("label", [""])[0].strip()
                wconn = connect(config.DB_PATH)
                try:
                    self._json(label_cluster(wconn, cid, label))
                finally:
                    wconn.close()
            elif url.path == "/api/tagger":
                # Tagger page data. Without ?photo= → the newest correctable
                # photos; with it → that photo's current tags (with provenance)
                # and the schema dimensions a hand may correct.
                from .. import tag as tagmod
                pid = (q.get("photo", [""])[0] or "").strip()
                if not pid:
                    rows = conn.execute(
                        "SELECT id, sha256, taken_at FROM photos "
                        "WHERE " + _TAGGER_VISIBLE + " "
                        "ORDER BY taken_at IS NULL, taken_at DESC, id DESC LIMIT 60"
                    ).fetchall()
                    self._json({"recent": [_node(r) for r in rows]})
                    return
                if not pid.isdigit():
                    self._deny(404, "no such photo")
                    return
                row = conn.execute(
                    "SELECT id, sha256, taken_at, media_kind FROM photos "
                    "WHERE id = ? AND " + _TAGGER_VISIBLE,
                    (int(pid),)).fetchone()
                if row is None:
                    self._deny(404, "no such photo")
                    return
                tags: dict = {}
                for r in conn.execute(
                        "SELECT dimension, value, model_version, source FROM tags "
                        "WHERE photo_id = ? ORDER BY dimension, value", (int(pid),)):
                    d = tags.setdefault(r["dimension"],
                                        {"values": [], "source": "machine",
                                         "model_version": r["model_version"]})
                    d["values"].append(r["value"])
                    if (r["source"] or "machine") == "human":
                        d["source"] = "human"
                self._json({"photo": _node(row), "tags": tags,
                            "editable": tagmod.editable_dims()})
            elif url.path == "/api/gallery":
                off = int(q.get("offset", [0])[0])
                lim = min(200, int(q.get("limit", [120])[0]))
                search = (q.get("search", [""])[0] or "").strip()
                where = (
                    "WHERE status IN ('screened','tagged','noted') AND id NOT IN "
                    "  (SELECT photo_id FROM tags WHERE dimension = 'curation' "
                    "   AND value IN ('Trash','Removed','Delete')) "
                )
                params: list = []
                # every space-separated term must match a tag value, a
                # dimension name, or the photo's date — AND semantics, so
                # "alex birthday 2019" narrows the way you'd expect
                has_desc = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='descriptions'").fetchone()
                for term in search.split()[:6]:
                    where += (
                        "AND (id IN (SELECT photo_id FROM tags WHERE "
                        "  dimension != 'curation_reason' AND "
                        "  value NOT IN ('No Pets', 'Not Funny', 'Important', "
                        "  'Good', 'Neutral', 'Casual', 'Solo', 'Posing') AND "
                        "  (value LIKE ? OR dimension LIKE ?)) "
                        "  OR taken_at LIKE ? "
                    )
                    like = f"%{term}%"
                    params += [like, like, like]
                    if has_desc:
                        # free-text layer: captions + text read off the photo
                        where += (
                            "OR id IN (SELECT photo_id FROM descriptions "
                            "  WHERE caption LIKE ? OR ocr_text LIKE ?) "
                        )
                        params += [like, like]
                    where += ") "
                order_sql = ("ORDER BY RANDOM() "
                             if q.get("order", [""])[0] == "random" else
                             "ORDER BY taken_at IS NULL, taken_at DESC, "
                             "id DESC ")
                # gallery placard (the wall's label plates) when the sweep
                # has written one — subselect so absence costs nothing
                has_plc = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='placards'").fetchone()
                plc_col = (", (SELECT placard FROM placards pl "
                           "WHERE pl.photo_id = photos.id) placard "
                           if has_plc else "")
                rows = conn.execute(
                    f"SELECT id, sha256, taken_at, media_kind, duration"
                    f"{plc_col} "
                    f"FROM photos {where} "
                    + order_sql
                    + "LIMIT ? OFFSET ?", (*params, lim, off)).fetchall()
                total = conn.execute(
                    f"SELECT COUNT(*) c FROM photos {where}", params
                ).fetchone()["c"]
                self._json({"total": total, "offset": off,
                            "photos": [_node(r) for r in rows]})
            elif url.path == "/api/purge":
                # PERMANENT deletion of everything in a bin. Requires the
                # typed confirmation to have reached the client first.
                binv = q.get("bin", [""])[0]
                if binv not in ("Trash", "Removed", "Delete") or \
                        q.get("confirm", [""])[0] != "DELETE":
                    self._send(400, b'{"error": "bad request"}',
                               "application/json")
                else:
                    # Order matters. This used to unlink the files first and
                    # delete rows afterwards, so when the row delete hit a
                    # foreign key it had already destroyed the originals and
                    # left the library half-purged. The database work now
                    # commits FIRST, and files are only removed once the rows
                    # they belong to are certainly gone.
                    wconn = connect(config.DB_PATH)
                    doomed = []
                    try:
                        wconn.execute(
                            "CREATE TABLE IF NOT EXISTS purged ("
                            "sha256 TEXT PRIMARY KEY, ts TEXT)")
                        # purge only what the current filtered view contains:
                        # the page filters by reason, so the button must too
                        preason = (q.get("reason", [""])[0] or "").strip()
                        psql = ("SELECT p.id, p.sha256, p.library_path FROM "
                                "photos p JOIN tags t ON t.photo_id = p.id "
                                "WHERE t.dimension = 'curation' AND t.value = ? ")
                        pargs: list = [binv]
                        if preason:
                            psql += ("AND EXISTS (SELECT 1 FROM tags r WHERE "
                                     "r.photo_id = p.id AND r.dimension = "
                                     "'curation_reason' AND r.value = ?) ")
                            pargs.append(preason)
                        rows = wconn.execute(psql, pargs).fetchall()
                        for r in rows:
                            face_ids = [
                                fc["id"] for fc in wconn.execute(
                                    "SELECT id FROM faces WHERE photo_id = ?",
                                    (r["id"],)).fetchall()]
                            # Children first, and in dependency order.
                            # duplicate_members hangs off files(id) and
                            # duplicate_groups(id), not photos — deleting a
                            # photo's files with member rows still pointing at
                            # them is one of the ways this raised FOREIGN KEY
                            # constraint failed; embeddings and
                            # duplicate_groups were simply never deleted.
                            wconn.execute(
                                "DELETE FROM duplicate_members WHERE file_id "
                                "IN (SELECT id FROM files WHERE photo_id = ?)",
                                (r["id"],))
                            wconn.execute(
                                "DELETE FROM duplicate_members WHERE group_id "
                                "IN (SELECT id FROM duplicate_groups WHERE "
                                "keeper_photo_id = ?)", (r["id"],))
                            for tbl, col in (("duplicate_groups",
                                              "keeper_photo_id"),
                                             ("tags", "photo_id"),
                                             ("faces", "photo_id"),
                                             ("files", "photo_id"),
                                             ("embeddings", "photo_id"),
                                             ("descriptions", "photo_id")):
                                try:
                                    wconn.execute(
                                        f"DELETE FROM {tbl} WHERE {col} = ?",
                                        (r["id"],))
                                except sqlite3.OperationalError:
                                    pass        # table absent in this schema
                            wconn.execute(
                                "DELETE FROM photo_edges WHERE "
                                "photo_id_a = ? OR photo_id_b = ?",
                                (r["id"], r["id"]))
                            wconn.execute(
                                "INSERT OR IGNORE INTO purged VALUES "
                                "(?, datetime('now'))", (r["sha256"],))
                            wconn.execute(
                                "DELETE FROM photos WHERE id = ?", (r["id"],))
                            doomed.append((r["sha256"], r["library_path"],
                                           face_ids))
                        wconn.commit()
                    except Exception:
                        wconn.rollback()    # nothing deleted, nothing unlinked
                        raise
                    finally:
                        wconn.close()
                    # committed — now the files may go
                    for sha, lib, face_ids in doomed:
                        targets = [
                            config.LIBRARY_ROOT / (lib or "x"),
                            config.LIBRARY_ROOT / "thumbnails" / f"{sha[:16]}.jpg",
                            config.LIBRARY_ROOT / "display" / f"{sha[:16]}.jpg",
                        ] + [config.LIBRARY_ROOT / "face-crops" / f"{i}.jpg"
                             for i in face_ids]
                        for f in targets:
                            try:
                                f.unlink()
                            except OSError:
                                pass
                    self._json({"purged": len(doomed), "bin": binv})
            elif url.path == "/api/purged":
                try:
                    rows = conn.execute("SELECT sha256 FROM purged").fetchall()
                    self._json({"shas": [r["sha256"] for r in rows]})
                except sqlite3.OperationalError:
                    self._json({"shas": []})
            elif url.path == "/api/photo/share":
                # email one photo from the family address. LAN-triggered,
                # human-initiated, one photo per call — the recipient box in
                # the UI is the only input.
                pid = int(q["id"][0])
                to = q.get("to", [""])[0].strip()
                if "@" not in to or "." not in to.split("@")[-1]:
                    self._send(400, b'{"error": "bad address"}',
                               "application/json")
                    return
                if not (config.SMTP_USER and config.SMTP_PASS):
                    self._send(503, json.dumps(
                        {"error": "email not configured"}).encode(),
                        "application/json")
                    return
                row = conn.execute(
                    "SELECT sha256, taken_at FROM photos WHERE id = ?",
                    (pid,)).fetchone()
                if not row:
                    self._send(404, b'{"error": "no such photo"}',
                               "application/json")
                    return
                jpg = _display_rendition(conn, row["sha256"][:16])
                if not jpg:
                    self._send(404, b'{"error": "photo file missing"}',
                               "application/json")
                    return
                caption = ""
                try:
                    c = conn.execute(
                        "SELECT caption FROM descriptions WHERE photo_id = ?",
                        (pid,)).fetchone()
                    caption = (c["caption"] or "") if c else ""
                except sqlite3.OperationalError:
                    pass
                import smtplib
                from email.message import EmailMessage

                msg = EmailMessage()
                msg["Subject"] = "A photo shared from our family Memory Vault"
                msg["From"] = config.SHARE_FROM or config.SMTP_USER
                msg["To"] = to
                body = "Sharing a photo from our family collection."
                if row["taken_at"]:
                    body += f"\nTaken: {row['taken_at'][:10]}"
                if caption:
                    body += f"\n{caption}"
                msg.set_content(body)
                msg.add_attachment(jpg.read_bytes(), maintype="image",
                                   subtype="jpeg", filename="photo.jpg")
                try:
                    with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT,
                                      timeout=25) as s:
                        s.starttls()
                        s.login(config.SMTP_USER, config.SMTP_PASS)
                        s.send_message(msg)
                except Exception as e:
                    print(f"[constellation] share failed: {e!r}", file=sys.stderr,
                          flush=True)
                    self._send(502, json.dumps(
                        {"error": "send failed"}).encode(), "application/json")
                    return
                self._json({"sent": to, "photo": pid})
            elif url.path == "/api/photo/vault":
                # move a photo into the encrypted personal vault — becomes the
                # ONLY copy under our control; scrubs library files + DB rows
                from .. import vault as vaultmod
                pid = int(q["id"][0])
                if not vaultmod.is_mounted():
                    self._send(409, json.dumps(
                        {"error": "vault locked"}).encode(), "application/json")
                    return
                dest = q.get("dest", [""])[0]
                if dest not in config.VAULT_FOLDERS:
                    dest = None
                wconn = connect(config.DB_PATH)
                try:
                    vaultmod.route_to_vault(wconn, pid, review=False, dest=dest)
                    wconn.commit()
                finally:
                    wconn.close()
                self._json({"vaulted": pid, "dest": dest or "vault root"})
            elif url.path == "/api/photo/markdelete":
                # flag for the permanent-delete bin; actual deletion still
                # requires the typed-DELETE purge on /curation
                pid = int(q["id"][0])
                wconn = connect(config.DB_PATH)
                try:
                    wconn.execute(
                        "DELETE FROM tags WHERE photo_id = ? AND dimension IN "
                        "('curation', 'curation_reason')", (pid,))
                    wconn.execute(
                        "INSERT OR IGNORE INTO tags (photo_id, dimension, "
                        "value, confidence, model_version) VALUES "
                        "(?, 'curation', 'Delete', 1.0, 'user-1.0')", (pid,))
                    wconn.execute(
                        "INSERT OR IGNORE INTO tags (photo_id, dimension, "
                        "value, confidence, model_version) VALUES "
                        "(?, 'curation_reason', 'user-marked-delete', 1.0, "
                        "'user-1.0')", (pid,))
                    wconn.commit()
                finally:
                    wconn.close()
                self._json({"marked": pid})
            elif url.path == "/api/vaulted":
                try:
                    rows = conn.execute("SELECT sha256 FROM vaulted").fetchall()
                    self._json({"shas": [r["sha256"] for r in rows]})
                except sqlite3.OperationalError:
                    self._json({"shas": []})
            elif url.path == "/api/photo/remove":
                pid = int(q["id"][0])
                wconn = connect(config.DB_PATH)
                try:
                    wconn.execute(
                        "INSERT OR IGNORE INTO tags (photo_id, dimension, "
                        "value, confidence, model_version) VALUES "
                        "(?, 'curation', 'Removed', 1.0, 'user-1.0')", (pid,))
                    wconn.execute(
                        "INSERT OR IGNORE INTO tags (photo_id, dimension, "
                        "value, confidence, model_version) VALUES "
                        "(?, 'curation_reason', 'user-removed', 1.0, "
                        "'user-1.0')", (pid,))
                    wconn.commit()
                finally:
                    wconn.close()
                self._json({"removed": pid})
            elif url.path == "/api/curation":
                off = int(q.get("offset", [0])[0])
                lim = min(200, int(q.get("limit", [60])[0]))
                binv = q.get("v", ["Trash"])[0]
                if binv not in ("Trash", "Removed", "Delete"):
                    binv = "Trash"
                # optional reason filter — a bin of several thousand is only
                # reviewable one reason at a time ("show me just the receipts")
                reason = (q.get("reason", [""])[0] or "").strip()
                sql = (
                    "SELECT p.id, p.sha256, p.width, p.height, "
                    " (SELECT value FROM tags WHERE photo_id = p.id "
                    "  AND dimension = 'curation_reason') AS reason "
                    "FROM photos p JOIN tags t ON t.photo_id = p.id "
                    "WHERE t.dimension = 'curation' AND t.value = ? ")
                params: list = [binv]
                csql = ("SELECT COUNT(*) c FROM photos p JOIN tags t "
                        "ON t.photo_id = p.id WHERE t.dimension = 'curation' "
                        "AND t.value = ? ")
                cparams: list = [binv]
                if reason:
                    clause = ("AND EXISTS (SELECT 1 FROM tags r WHERE "
                              "r.photo_id = p.id AND r.dimension = "
                              "'curation_reason' AND r.value = ?) ")
                    sql += clause
                    csql += clause
                    params.append(reason)
                    cparams.append(reason)
                sql += "ORDER BY p.width * p.height DESC LIMIT ? OFFSET ?"
                params += [lim, off]
                rows = conn.execute(sql, params).fetchall()
                total = conn.execute(csql, cparams).fetchone()["c"]
                # what reasons exist in this bin, for the filter chips
                reasons = [
                    {"value": r["value"], "count": r["c"]}
                    for r in conn.execute(
                        "SELECT r.value, COUNT(*) c FROM tags r "
                        "JOIN tags t ON t.photo_id = r.photo_id "
                        "AND t.dimension = 'curation' AND t.value = ? "
                        "WHERE r.dimension = 'curation_reason' "
                        "GROUP BY r.value ORDER BY c DESC", (binv,))]
                self._json({"total": total, "offset": off,
                            "reason": reason, "reasons": reasons, "photos": [
                    {"id": r["id"], "thumb": f"/thumb/{r['sha256'][:16]}.jpg",
                     "display": f"/display/{r['sha256'][:16]}.jpg",
                     "dims": f"{r['width']}x{r['height']}",
                     "reason": r["reason"] or "?"} for r in rows]})
            elif url.path == "/api/curation/restore":
                # 'Kept' (not a row delete): a bare restore would boomerang —
                # the nightly heuristics re-examine untagged photos and would
                # re-flag the same signals. Kept is a permanent human override.
                pid = int(q["id"][0])
                wconn = connect(config.DB_PATH)
                try:
                    wconn.execute(
                        "DELETE FROM tags WHERE photo_id = ? AND dimension IN "
                        "('curation', 'curation_reason')", (pid,))
                    wconn.execute(
                        "INSERT OR IGNORE INTO tags (photo_id, dimension, "
                        "value, confidence, model_version) VALUES "
                        "(?, 'curation', 'Kept', 1.0, 'user-1.0')", (pid,))
                    wconn.execute(
                        "INSERT OR IGNORE INTO tags (photo_id, dimension, "
                        "value, confidence, model_version) VALUES "
                        "(?, 'curation_reason', 'user-restored', 1.0, "
                        "'user-1.0')", (pid,))
                    wconn.commit()
                finally:
                    wconn.close()
                self._json({"restored": pid})
            elif url.path == "/api/progress":
                self._json(self.condb.progress(conn))
            elif url.path == "/api/categories":
                top = max(6, min(80, int(q.get("top", [40])[0])))
                self._json(self.condb.categories(conn, top=top))
            elif url.path == "/api/index":
                # the Index overlay: every category, no edge math
                self._json(self.condb.category_index(conn))
            elif url.path == "/api/category":
                self._json(self.condb.category_photos(
                    conn, q["dim"][0], q["value"][0],
                    limit=min(200, int(q.get("limit", [48])[0])),
                    offset=int(q.get("offset", [0])[0])))
            elif url.path == "/api/catphoto":
                # one random presentable photo for a node face; family=1
                # draws from the whole library
                if q.get("family"):
                    row = conn.execute(
                        "SELECT id, sha256 FROM photos WHERE status IN "
                        "('screened','tagged','noted') " + self.condb._NOT_TRASH +
                        "ORDER BY RANDOM() LIMIT 1").fetchone()
                else:
                    row = conn.execute(
                        "SELECT p.id, p.sha256 FROM photos p JOIN tags t "
                        "ON t.photo_id = p.id WHERE t.dimension = ? "
                        "AND t.value = ? AND p.status IN "
                        "('screened','tagged','noted') AND p.id NOT IN "
                        "(SELECT photo_id FROM tags WHERE dimension='curation' "
                        " AND value IN ('Trash','Removed','Delete')) "
                        "ORDER BY RANDOM() LIMIT 1",
                        (q["dim"][0], q["value"][0])).fetchone()
                self._json({"id": row["id"] if row else None,
                            "thumb": f"/thumb/{row['sha256'][:16]}.jpg"
                                     if row else None})
            elif url.path == "/api/family":
                total = conn.execute(
                    "SELECT COUNT(*) c FROM photos WHERE status IN "
                    "('screened','tagged','noted') AND id NOT IN "
                    "(SELECT photo_id FROM tags WHERE dimension='curation' "
                    " AND value='Trash')").fetchone()["c"]
                span = conn.execute(
                    "SELECT MIN(substr(taken_at,1,4)) a, "
                    "MAX(substr(taken_at,1,4)) b FROM photos "
                    "WHERE taken_at IS NOT NULL").fetchone()
                people = conn.execute(
                    "SELECT value, COUNT(*) c FROM tags "
                    "WHERE dimension='people' AND value NOT IN "
                    "('None','Unknown') GROUP BY value ORDER BY c DESC "
                    "LIMIT 12").fetchall()
                recent = conn.execute(
                    "SELECT * FROM photos WHERE status IN "
                    "('screened','tagged','noted') AND taken_at IS NOT NULL "
                    "AND id NOT IN (SELECT photo_id FROM tags WHERE "
                    "dimension='curation' AND value='Trash') "
                    "ORDER BY taken_at DESC LIMIT 24").fetchall()
                self._json({
                    "total": total,
                    "from": span["a"], "to": span["b"],
                    "people": [{"name": r["value"], "count": r["c"]}
                               for r in people],
                    "photos": [_node(r) for r in recent]})
            elif url.path == "/api/intersect":
                rows = conn.execute(
                    "SELECT p.* FROM photos p "
                    "JOIN tags t1 ON t1.photo_id = p.id AND t1.dimension = ? "
                    " AND t1.value = ? "
                    "JOIN tags t2 ON t2.photo_id = p.id AND t2.dimension = ? "
                    " AND t2.value = ? "
                    "ORDER BY p.taken_at IS NULL, p.taken_at DESC LIMIT 60",
                    (q["d1"][0], q["v1"][0], q["d2"][0], q["v2"][0])).fetchall()
                total = conn.execute(
                    "SELECT COUNT(*) c FROM photos p "
                    "JOIN tags t1 ON t1.photo_id = p.id AND t1.dimension = ? "
                    " AND t1.value = ? "
                    "JOIN tags t2 ON t2.photo_id = p.id AND t2.dimension = ? "
                    " AND t2.value = ?",
                    (q["d1"][0], q["v1"][0], q["d2"][0], q["v2"][0])
                ).fetchone()["c"]
                self._json({"count": total, "photos": [_node(r) for r in rows]})
            elif url.path == "/api/start":
                self._json({"id": self.condb.start_node(conn)})
            elif url.path == "/api/neighborhood":
                pid = int(q["id"][0])
                k = int(q.get("k", [DEFAULT_K])[0])
                self._json(self.condb.neighborhood(conn, pid, k))
            elif url.path == "/api/photo":
                self._json(self.condb.photo_detail(conn, int(q["id"][0])))
            elif url.path.startswith("/thumb/"):
                f = config.LIBRARY_ROOT / "thumbnails" / Path(url.path).name
                if f.exists():
                    self._send(200, f.read_bytes(), "image/jpeg")
                else:
                    self._send(404, b"not found", "text/plain")
            elif url.path.startswith("/face/"):
                fid = int(Path(url.path).stem)
                row = conn.execute(
                    "SELECT f.bbox, p.sha256, p.width, p.height, "
                    "p.library_path FROM faces f JOIN photos p "
                    "ON p.id = f.photo_id WHERE f.id = ?", (fid,)).fetchone()
                if not row:
                    self._send(404, b"not found", "text/plain")
                else:
                    out = config.LIBRARY_ROOT / "face-crops" / f"{fid}.jpg"
                    if not out.exists():
                        from PIL import Image, ImageOps

                        out.parent.mkdir(parents=True, exist_ok=True)
                        x1, y1, x2, y2 = json.loads(row["bbox"])
                        src = config.LIBRARY_ROOT / row["library_path"]
                        with Image.open(src) as im:
                            im = ImageOps.exif_transpose(im).convert("RGB")
                            # bbox is in detection space (long side <= 1600)
                            sc = max(im.width, im.height) / min(
                                1600, max(im.width, im.height))
                            cx, cy = (x1 + x2) / 2 * sc, (y1 + y2) / 2 * sc
                            half = max(x2 - x1, y2 - y1) * sc * 0.95
                            box = (max(0, int(cx - half)), max(0, int(cy - half)),
                                   min(im.width, int(cx + half)),
                                   min(im.height, int(cy + half)))
                            im.crop(box).resize((220, 220)).save(
                                out, "JPEG", quality=88)
                    self._send(200, out.read_bytes(), "image/jpeg")
            elif url.path.startswith("/display/"):
                sha16 = Path(url.path).stem
                f = _display_rendition(conn, sha16) if sha16.isalnum() else None
                if f:
                    self._send(200, f.read_bytes(), "image/jpeg")
                else:
                    self._send(404, b"not found", "text/plain")
            elif url.path.startswith("/video/"):
                sha16 = Path(url.path).name.split(".")[0]
                row = conn.execute(
                    "SELECT library_path FROM photos WHERE sha256 LIKE ? "
                    "AND media_kind = 'video'", (sha16 + "%",)).fetchone() \
                    if sha16.isalnum() else None
                vf = (config.LIBRARY_ROOT / row["library_path"]) if row else None
                if vf and vf.exists():
                    self._serve_range(vf)
                else:
                    self._send(404, b"not found", "text/plain")
            else:
                self._send(404, b"not found", "text/plain")
        except sqlite3.OperationalError as e:
            if "locked" in str(e) or "busy" in str(e):
                # a background sweep held the library past busy_timeout — not
                # a bug, so no traceback; a JSON 503 lets every frontend
                # degrade the same way ("busy, try again"), never a raw 500
                print(f"[constellation] 503 {url.path}: {e}", file=sys.stderr, flush=True)
                self._send(503, b'{"error": "library busy"}', "application/json")
            else:
                print(f"[constellation] 500 {url.path}: {e}", file=sys.stderr, flush=True)
                traceback.print_exc()
                self._send(500, b'{"error": "internal"}', "application/json")
        except Exception as e:
            print(f"[constellation] 500 {url.path}: {e}", file=sys.stderr, flush=True)
            traceback.print_exc()
            self._send(500, b'{"error": "internal"}', "application/json")
        finally:
            conn.close()


class _QuietTLSServer(ThreadingHTTPServer):
    """A device that doesn't trust the family CA yet (or a port scanner) fails
    the handshake. That's expected on a home network, not an error worth a
    traceback in the family's logs."""

    def handle_error(self, request, client_address):
        import ssl

        exc = sys.exc_info()[1]
        if isinstance(exc, (ssl.SSLError, ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def serve(host: str = "0.0.0.0", port: int = 8484, db_path: Path | None = None,
          tls_port: int | None = 8485):
    """Serve the open picture-frame surfaces on `port` (plain HTTP, so any TV
    browser works) and everything on `tls_port` over HTTPS with the family
    certificate. Private surfaces on the HTTP port redirect to HTTPS."""
    import threading

    from . import debuglog, tls

    debuglog.install_tap()
    Handler.condb = ConstellationDB(db_path or config.DB_PATH)
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.is_tls = False
    httpd.tls_port = None
    servers = [httpd]
    if tls_port and tls.configured():
        try:
            httpsd = _QuietTLSServer((host, tls_port), Handler)
            httpsd.socket = tls.server_context().wrap_socket(httpsd.socket, server_side=True)
        except OSError as e:
            # a busy port must never take the picture frame down with it
            print(f"Constellation: HTTPS port {tls_port} unavailable ({e}); "
                  "private pages stay locked", file=sys.stderr, flush=True)
        else:
            httpsd.is_tls = True
            httpsd.tls_port = tls_port
            httpd.tls_port = tls_port
            servers.append(httpsd)
            print(f"Constellation: https://{host}:{tls_port}/ (family PIN pages)")
    elif tls_port:
        print("Constellation: no family certificate yet (run: mvault tls init); "
              "private pages stay locked until it exists")
    print(f"Constellation: http://{host}:{port}/  (wall / memories / ambient)")
    for extra in servers[1:]:
        threading.Thread(target=extra.serve_forever, daemon=True).start()
    httpd.serve_forever()
