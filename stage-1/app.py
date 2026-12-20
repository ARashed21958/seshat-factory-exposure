"""Exposure service, stage 1. Standard library only.

State is a plain JSON-safe dict S. Durability: every accepted state change (and every
stored keyed refusal) is appended to a journal and fsynced before the response is sent.
On start the journal is replayed through the same code path.
"""
import hashlib
import json
import os
import re
import sys
import threading
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

PORT = int(os.environ.get("PORT", "8080"))
DATA_DIR = os.environ.get("DATA_DIR", "/data")
JOURNAL = os.path.join(DATA_DIR, "journal.jsonl")

LOCK = threading.RLock()
S = None
JF = None

ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
VER_RE = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")


class ApiError(Exception):
    def __init__(self, status, code, msg=""):
        self.status = status
        self.body = {"error": {"code": code, "message": msg or code}}


class Replay(Exception):
    def __init__(self, status, body):
        self.status = status
        self.body = body


def bad(msg="invalid request"):
    return ApiError(422, "validation_failed", msg)


def notfound(msg="not found"):
    return ApiError(404, "not_found", msg)


# ---------------------------------------------------------------- helpers
def is_int(x):
    return type(x) is int


def is_str(x):
    return isinstance(x, str)


@lru_cache(maxsize=None)
def vt(v):
    a, b, c = v.split(".")
    return (int(a), int(b), int(c))


def is_version(v):
    return is_str(v) and VER_RE.fullmatch(v) is not None


def is_id(v):
    return is_str(v) and ID_RE.fullmatch(v) is not None


def is_name(v):
    return is_str(v) and NAME_RE.fullmatch(v) is not None


def check_keys(o, required, optional=()):
    if not isinstance(o, dict):
        raise bad("object expected")
    for k in required:
        if k not in o:
            raise bad("missing field " + k)
    for k in o:
        if k not in required and k not in optional:
            raise bad("unknown field " + str(k))


def check_day(d):
    if not is_int(d) or d < 0:
        raise bad("day must be an integer >= 0")
    return d


def check_criticality(c):
    if not is_int(c) or not 1 <= c <= 5:
        raise bad("criticality must be 1..5")
    return c


def check_windows(w):
    if not isinstance(w, list) or not w or len(set(w)) != len(w):
        raise bad("windows must be a non-empty list of distinct integers")
    for x in w:
        if not is_int(x) or not 0 <= x <= 6:
            raise bad("windows entries must be 0..6")
    return list(w)


def in_ranges(v, ranges):
    t = vt(v)
    for r in ranges:
        lo, hi = r["introduced"], r["fixed"]
        if (lo is None or t >= vt(lo)) and (hi is None or t < vt(hi)):
            return True
    return False


def fix_offset(sev):
    if sev >= 90:
        return 7
    if sev >= 70:
        return 30
    if sev >= 40:
        return 90
    return 180


def weight(dep, adv, exp, d):
    w = dep["criticality"] * adv["severity"]
    if adv["exploited_day"] is not None and adv["exploited_day"] <= d:
        w *= 10
    if d > exp["fix_by"]:
        w *= 5
    return w


def new_state():
    return {"tokens": {}, "used": {}, "teams": {}, "deployments": {}, "releases": {},
            "advisories": {}, "adv_by_pkg": {}, "exposures": {}, "plans": {},
            "max_day": 0, "idem": {}}


def build_reset(b):
    check_keys(b, ["teams", "deployments", "feed_token", "scanner_token", "ops_token"])
    st = new_state()
    toks = st["tokens"]

    def addtok(t, who):
        if not is_str(t) or not t or t in toks:
            raise bad("tokens must be unique non-empty strings")
        toks[t] = who
        st["used"][t] = 1

    if not isinstance(b["teams"], list) or not isinstance(b["deployments"], list):
        raise bad("lists expected")
    for t in b["teams"]:
        check_keys(t, ["team_id", "token"])
        if not is_id(t["team_id"]) or t["team_id"] in st["teams"]:
            raise bad("bad or duplicate team_id")
        st["teams"][t["team_id"]] = 1
        addtok(t["token"], "team:" + t["team_id"])
    addtok(b["feed_token"], "feed")
    addtok(b["scanner_token"], "scanner")
    addtok(b["ops_token"], "ops")
    for d in b["deployments"]:
        check_keys(d, ["deployment_id", "team_id", "criticality", "windows"])
        if not is_id(d["deployment_id"]) or d["deployment_id"] in st["deployments"]:
            raise bad("bad or duplicate deployment_id")
        if not is_str(d["team_id"]) or d["team_id"] not in st["teams"]:
            raise bad("unknown team_id")
        st["deployments"][d["deployment_id"]] = {
            "deployment_id": d["deployment_id"], "team_id": d["team_id"],
            "criticality": check_criticality(d["criticality"]),
            "windows": check_windows(d["windows"]), "packages": {}, "last_scan_day": None}
    return st


def checksum(state):
    return hashlib.sha256(json.dumps(state, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def export_doc():
    state = json.loads(json.dumps(S))
    return {"format": "exposure-state", "version": 1, "state": state, "checksum": checksum(state)}


def build_import(doc):
    try:
        check_keys(doc, ["format", "version", "state", "checksum"])
        if doc["format"] != "exposure-state" or doc["version"] != 1:
            raise bad()
        st = doc["state"]
        if not isinstance(st, dict) or checksum(st) != doc["checksum"]:
            raise bad("checksum mismatch")
        if set(st) != set(new_state()):
            raise bad("bad state")
        return json.loads(json.dumps(st))
    except ApiError:
        raise
    except Exception:
        raise bad("invalid document")


# ---------------------------------------------------------------- views
def dep_view(dep):
    return {"deployment_id": dep["deployment_id"], "team_id": dep["team_id"],
            "criticality": dep["criticality"], "windows": dep["windows"],
            "packages": [{"package": p, "version": dep["packages"][p]} for p in sorted(dep["packages"])],
            "last_scan_day": dep["last_scan_day"]}


def adv_view(a):
    return {"advisory_id": a["advisory_id"], "package": a["package"],
            "ranges": [dict(r) for r in a["ranges"]], "severity": a["severity"],
            "likelihood": a["likelihood"], "published_day": a["published_day"],
            "exploited_day": a["exploited_day"]}


def exp_view(dep_id, aid, e):
    a = S["advisories"][aid]
    dep = S["deployments"][dep_id]
    return {"deployment_id": dep_id, "advisory_id": aid, "package": a["package"],
            "version": dep["packages"][a["package"]], "opened_day": e["opened_day"],
            "fix_by": e["fix_by"], "exploited": a["exploited_day"] is not None,
            "overdue": S["max_day"] > e["fix_by"]}


def recompute(dep_id, day):
    dep = S["deployments"][dep_id]
    old = S["exposures"].get(dep_id, {})
    new = {}
    for pkg, ver in dep["packages"].items():
        for aid in S["adv_by_pkg"].get(pkg, []):
            a = S["advisories"][aid]
            if in_ranges(ver, a["ranges"]):
                new[aid] = old.get(aid) or {"opened_day": day, "fix_by": day + fix_offset(a["severity"])}
    if new:
        S["exposures"][dep_id] = new
    else:
        S["exposures"].pop(dep_id, None)


# ---------------------------------------------------------------- context
class Ctx:
    def __init__(self, caller, method, path, key, raw):
        self.caller, self.method, self.path, self.key, self.raw = caller, method, path, key, raw
        self.gated = False
        self.day = None
        self.body = None

    def need_key(self):
        k = self.key
        if k is None or not 1 <= len(k) <= 200 or any(ord(c) < 32 or ord(c) == 127 for c in k):
            raise bad("Idempotency-Key required (1..200 chars)")

    def parse(self):
        try:
            def nan(_):
                raise ValueError("nan")
            self.body = json.loads(self.raw.decode("utf-8"), parse_constant=nan)
        except Exception:
            raise bad("malformed body")
        if not isinstance(self.body, dict):
            raise bad("object expected")
        return self.body

    def gate(self, day):
        sig = [self.method + " " + self.path, json.dumps(self.body, sort_keys=True, separators=(",", ":"))]
        ent = S["idem"].get(self.caller, {}).get(self.key)
        if ent is not None:
            if ent["sig"] == sig:
                raise Replay(ent["status"], ent["resp"])
            raise ApiError(409, "idempotency_key_reuse", "key used with a different request")
        self.sig = sig
        self.gated = True
        self.day = day
        if day < S["max_day"]:
            raise ApiError(409, "stale_time", "day is before the highest accepted day")


# ---------------------------------------------------------------- handlers
def h_token(c):
    c.need_key()
    b = c.parse()
    check_keys(b, ["day", "token"], ["team_id", "role", "feed", "scanner"])
    day = check_day(b["day"])
    if not is_str(b["token"]) or not b["token"]:
        raise bad("token must be a non-empty string")
    sel = [k for k in ("role", "feed", "scanner") if k in b]
    if len(sel) > 1:
        raise bad("name exactly one target")
    if "feed" in b and b["feed"] is not True or "scanner" in b and b["scanner"] is not True:
        raise bad("feed/scanner must be true")
    team = None
    if "role" in b:
        if b["role"] not in ("team", "feed", "scanner"):
            raise bad("bad role")
        target = b["role"]
    elif "feed" in b:
        target = "feed"
    elif "scanner" in b:
        target = "scanner"
    else:
        target = "team"
    if "team_id" in b and not is_str(b["team_id"]):
        raise bad("team_id must be a string")
    if target == "team":
        if "team_id" not in b:
            raise bad("team_id required")
        team = b["team_id"]
    c.gate(day)
    if team is not None or "team_id" in b:
        if b.get("team_id") not in S["teams"]:
            raise notfound("unknown team")
    if b["token"] in S["used"]:
        raise ApiError(409, "token_taken", "token already used")
    who = ("team:" + team) if target == "team" else target
    for t in [t for t, w in S["tokens"].items() if w == who]:
        del S["tokens"][t]
    S["tokens"][b["token"]] = who
    S["used"][b["token"]] = 1
    out = {"team_id": team, "day": day} if target == "team" else {"role": target, "day": day}
    return 200, {"token": out}


def h_release(c):
    c.need_key()
    b = c.parse()
    check_keys(b, ["package", "version", "day"])
    if not is_name(b["package"]) or not is_version(b["version"]):
        raise bad("bad package or version")
    day = check_day(b["day"])
    c.gate(day)
    lst = S["releases"].setdefault(b["package"], [])
    if b["version"] in lst:
        raise ApiError(409, "already_released", "already released")
    lst.append(b["version"])
    lst.sort(key=vt)
    return 201, {"release": {"package": b["package"], "version": b["version"], "day": day}}


def h_adv_create(c):
    c.need_key()
    b = c.parse()
    check_keys(b, ["advisory_id", "package", "ranges", "severity", "likelihood", "day"])
    if not is_id(b["advisory_id"]) or not is_name(b["package"]):
        raise bad("bad id or package")
    rs = b["ranges"]
    if not isinstance(rs, list) or not 1 <= len(rs) <= 10:
        raise bad("ranges must hold 1..10 entries")
    ranges = []
    for r in rs:
        check_keys(r, ["introduced", "fixed"])
        for k in ("introduced", "fixed"):
            if r[k] is not None and not is_version(r[k]):
                raise bad("bad version in range")
        if r["introduced"] is not None and r["fixed"] is not None and not vt(r["introduced"]) < vt(r["fixed"]):
            raise bad("introduced must be older than fixed")
        ranges.append({"introduced": r["introduced"], "fixed": r["fixed"]})
    if not is_int(b["severity"]) or not 0 <= b["severity"] <= 100:
        raise bad("bad severity")
    if not is_int(b["likelihood"]) or not 0 <= b["likelihood"] <= 1000:
        raise bad("bad likelihood")
    day = check_day(b["day"])
    c.gate(day)
    aid = b["advisory_id"]
    if aid in S["advisories"]:
        raise ApiError(409, "already_exists", "advisory exists")
    a = {"advisory_id": aid, "package": b["package"], "ranges": ranges, "severity": b["severity"],
         "likelihood": b["likelihood"], "published_day": day, "exploited_day": None}
    S["advisories"][aid] = a
    S["adv_by_pkg"].setdefault(a["package"], []).append(aid)
    for dep_id, dep in S["deployments"].items():
        v = dep["packages"].get(a["package"])
        if v is not None and in_ranges(v, ranges):
            S["exposures"].setdefault(dep_id, {})[aid] = {"opened_day": day, "fix_by": day + fix_offset(a["severity"])}
    return 201, {"advisory": adv_view(a)}


def h_adv_exploited(c, aid):
    if aid not in S["advisories"]:
        raise notfound("unknown advisory")
    c.need_key()
    b = c.parse()
    check_keys(b, ["day"])
    day = check_day(b["day"])
    c.gate(day)
    a = S["advisories"][aid]
    if a["exploited_day"] is not None:
        raise ApiError(409, "already_exploited", "already exploited")
    a["exploited_day"] = day
    return 200, {"advisory": adv_view(a)}


def h_scan(c, dep_id):
    if dep_id not in S["deployments"]:
        raise notfound("unknown deployment")
    c.need_key()
    b = c.parse()
    check_keys(b, ["day", "packages"])
    day = check_day(b["day"])
    if not isinstance(b["packages"], list):
        raise bad("packages must be a list")
    pk = {}
    for p in b["packages"]:
        check_keys(p, ["package", "version"])
        if not is_name(p["package"]) or not is_version(p["version"]):
            raise bad("bad package or version")
        if p["package"] in pk:
            raise bad("package listed twice")
        pk[p["package"]] = p["version"]
    c.gate(day)
    for p, v in pk.items():
        if v not in S["releases"].get(p, ()):
            raise ApiError(409, "unknown_release", "unknown release %s %s" % (p, v))
    dep = S["deployments"][dep_id]
    dep["packages"] = pk
    dep["last_scan_day"] = day
    recompute(dep_id, day)
    return 200, {"deployment": dep_view(dep)}


def h_change(c, dep_id):
    if dep_id not in S["deployments"]:
        raise notfound("unknown deployment")
    c.need_key()
    b = c.parse()
    check_keys(b, ["day"], ["criticality", "windows"])
    day = check_day(b["day"])
    if "criticality" not in b and "windows" not in b:
        raise bad("nothing to change")
    crit = check_criticality(b["criticality"]) if "criticality" in b else None
    win = check_windows(b["windows"]) if "windows" in b else None
    c.gate(day)
    dep = S["deployments"][dep_id]
    if crit is not None:
        dep["criticality"] = crit
    if win is not None:
        dep["windows"] = win
    return 200, {"deployment": dep_view(dep)}


def h_plan(c):
    c.need_key()
    b = c.parse()
    check_keys(b, ["day", "slots"])
    day = check_day(b["day"])
    if not is_int(b["slots"]) or not 0 <= b["slots"] <= 1000:
        raise bad("slots must be 0..1000")
    slots = b["slots"]
    c.gate(day)
    if str(day) in S["plans"]:
        raise ApiError(409, "already_planned", "day already planned")
    cands = []
    for dep_id, exps in S["exposures"].items():
        dep = S["deployments"][dep_id]
        if day % 7 not in dep["windows"]:
            continue
        for aid, e in exps.items():
            cands.append((-weight(dep, S["advisories"][aid], e, day), dep_id, aid))
    cands.sort()
    chosen = set()
    ups = []
    for _, dep_id, aid in cands:
        if len(ups) >= slots:
            break
        a = S["advisories"][aid]
        pkg = a["package"]
        if (dep_id, pkg) in chosen:
            continue
        cur = vt(S["deployments"][dep_id]["packages"][pkg])
        for v in S["releases"].get(pkg, ()):
            if vt(v) > cur and not in_ranges(v, a["ranges"]):
                chosen.add((dep_id, pkg))
                ups.append({"deployment_id": dep_id, "package": pkg, "version": v})
                break
    plan = {"day": day, "slots": slots, "upgrades": ups}
    S["plans"][str(day)] = plan
    return 201, {"plan": plan}


def g_adv(c, aid):
    a = S["advisories"].get(aid)
    if a is None:
        raise notfound("unknown advisory")
    return 200, {"advisory": adv_view(a)}


def g_dep(c, dep_id):
    dep = S["deployments"].get(dep_id)
    if dep is None or (c.caller.startswith("team:") and dep["team_id"] != c.caller[5:]):
        raise notfound("unknown deployment")
    return 200, {"deployment": dep_view(dep)}


def g_exposures(c, query):
    team = c.caller[5:] if c.caller.startswith("team:") else None
    q = {}
    for k, v in query.items():
        if len(v) != 1:
            raise bad("repeated parameter")
        q[k] = v[0]
    dep_f = q.get("deployment_id")
    if dep_f is not None:
        d = S["deployments"].get(dep_f)
        if d is None or (team is not None and d["team_id"] != team):
            raise notfound("unknown deployment")
    limit = 100
    if "limit" in q:
        if not re.fullmatch(r"[0-9]{1,9}", q["limit"]) or not 1 <= int(q["limit"]) <= 500:
            raise bad("limit out of range")
        limit = int(q["limit"])
    after = None
    if "after" in q:
        parts = q["after"].split("/")
        if len(parts) != 2 or not is_id(parts[0]) or not is_id(parts[1]):
            raise bad("bad after")
        after = (parts[0], parts[1])
    rows = []
    for dep_id, exps in S["exposures"].items():
        if dep_f is not None and dep_id != dep_f:
            continue
        if team is not None and S["deployments"][dep_id]["team_id"] != team:
            continue
        for aid in exps:
            if after is None or (dep_id, aid) > after:
                rows.append((dep_id, aid))
    rows.sort()
    page = rows[:limit]
    return 200, {"exposures": [exp_view(d, a, S["exposures"][d][a]) for d, a in page],
                 "has_more": len(rows) > limit}


def g_summary(c):
    d = S["max_day"]
    n = od = ex = risk = 0
    for dep_id, exps in S["exposures"].items():
        dep = S["deployments"][dep_id]
        for aid, e in exps.items():
            a = S["advisories"][aid]
            n += 1
            if d > e["fix_by"]:
                od += 1
            if a["exploited_day"] is not None:
                ex += 1
            risk += weight(dep, a, e, d)
    return 200, {"day": d, "open_exposures": n, "overdue": od, "exploited_open": ex, "risk": risk}


ADV_PATH = re.compile(r"/advisories/([^/]*)")
ADV_EXP_PATH = re.compile(r"/advisories/([^/]*)/exploited")
DEP_PATH = re.compile(r"/deployments/([^/]*)")
DEP_SUB_PATH = re.compile(r"/deployments/([^/]*)/(scans|changes)")

STATIC = {
    ("POST", "/tokens"): (("ops",), h_token),
    ("POST", "/releases"): (("feed",), h_release),
    ("POST", "/advisories"): (("feed",), h_adv_create),
    ("POST", "/plans"): (("ops",), h_plan),
    ("GET", "/exposures"): (("team", "ops"), "exposures"),
    ("GET", "/summary"): (("ops",), g_summary),
}


def route(method, path):
    """Return (roles, fn, args) or None."""
    r = STATIC.get((method, path))
    if r:
        return r[0], r[1], ()
    m = ADV_EXP_PATH.fullmatch(path)
    if m and method == "POST":
        return ("feed",), h_adv_exploited, (m.group(1),)
    m = ADV_PATH.fullmatch(path)
    if m and method == "GET":
        return ("ops",), g_adv, (m.group(1),)
    m = DEP_SUB_PATH.fullmatch(path)
    if m and method == "POST":
        return (("scanner",), h_scan, (m.group(1),)) if m.group(2) == "scans" else (("ops",), h_change, (m.group(1),))
    m = DEP_PATH.fullmatch(path)
    if m and method == "GET":
        return ("team", "ops"), g_dep, (m.group(1),)
    return None


def dispatch(caller, method, path, query, key, raw):
    """Run one authenticated request. Returns (status, body, journal?)."""
    r = route(method, path)
    if r is None:
        return 404, {"error": {"code": "not_found", "message": "no such route"}}, False
    roles, fn, args = r
    if caller.split(":")[0] not in roles:
        return 403, {"error": {"code": "forbidden", "message": "not allowed"}}, False
    c = Ctx(caller, method, path, key, raw)
    try:
        if fn == "exposures":
            status, body = g_exposures(c, query)
        elif method == "GET":
            status, body = fn(c, *args) if args else fn(c)
        else:
            status, body = fn(c, *args)
    except Replay as rp:
        return rp.status, rp.body, False
    except ApiError as e:
        status, body = e.status, e.body
    if not c.gated:
        return status, body, False
    if status in (200, 201):
        S["max_day"] = max(S["max_day"], c.day)
    S["idem"].setdefault(caller, {})[c.key] = {"sig": c.sig, "status": status, "resp": body}
    return status, body, True


def route_exists(method, path):
    return route(method, path) is not None


# ---------------------------------------------------------------- persistence
def fsync_dir():
    try:
        fd = os.open(DATA_DIR, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except Exception:
        pass


def journal_append(rec):
    JF.write((json.dumps(rec, separators=(",", ":")) + "\n").encode())
    JF.flush()
    os.fsync(JF.fileno())


def journal_rewrite(rec):
    global JF
    tmp = JOURNAL + ".tmp"
    with open(tmp, "wb") as f:
        f.write((json.dumps(rec, separators=(",", ":")) + "\n").encode())
        f.flush()
        os.fsync(f.fileno())
    JF.close()
    os.replace(tmp, JOURNAL)
    fsync_dir()
    JF = open(JOURNAL, "ab")


def load():
    global S, JF
    os.makedirs(DATA_DIR, exist_ok=True)
    S = new_state()
    good = 0
    if os.path.exists(JOURNAL):
        with open(JOURNAL, "rb") as f:
            data = f.read()
        pos = 0
        while pos < len(data):
            nl = data.find(b"\n", pos)
            if nl < 0:
                break
            try:
                rec = json.loads(data[pos:nl].decode())
                op = rec["op"]
                if op == "reset":
                    S = build_reset(rec["body"])
                elif op == "import":
                    S = build_import(rec["doc"])
                else:
                    dispatch(rec["caller"], rec["method"], rec["path"], {}, rec["key"], rec["raw"].encode())
            except Exception as e:  # torn or unreadable tail
                print("journal stop:", repr(e), file=sys.stderr)
                break
            pos = nl + 1
            good = pos
        if good != len(data):
            with open(JOURNAL, "r+b") as f:
                f.truncate(good)
                f.flush()
                os.fsync(f.fileno())
    JF = open(JOURNAL, "ab")
    fsync_dir()


# ---------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, *a):
        pass

    def send_json(self, status, obj):
        data = b"" if obj is None else json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(status)
        if obj is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def err(self, status, code, msg=""):
        self.send_json(status, {"error": {"code": code, "message": msg or code}})

    def do_GET(self):
        self.handle_req("GET")

    def do_POST(self):
        self.handle_req("POST")

    def do_PUT(self):
        self.handle_req("PUT")

    def do_DELETE(self):
        self.handle_req("DELETE")

    def do_PATCH(self):
        self.handle_req("PATCH")

    def handle_req(self, method):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n > 0 else b""
            u = urlsplit(self.path)
            path = u.path
            if method == "GET" and path == "/health":
                return self.send_json(200, {"status": "ok"})
            if path.startswith("/_test/"):
                return self.test_endpoint(method, path, raw)
            if not route_exists(method, path):
                return self.err(404, "not_found", "no such route")
            auth = self.headers.get("Authorization") or ""
            token = auth[7:] if auth.startswith("Bearer ") else None
            query = parse_qs(u.query, keep_blank_values=True)
            key = self.headers.get("Idempotency-Key")
            with LOCK:
                caller = S["tokens"].get(token) if token is not None else None
                if caller is None:
                    return self.err(401, "unauthenticated", "missing or unknown token")
                status, body, journal = dispatch(caller, method, path, query, key, raw)
                if journal:
                    journal_append({"op": "req", "caller": caller, "method": method, "path": path,
                                    "key": key, "raw": raw.decode("utf-8")})
            self.send_json(status, body)
        except Exception as e:  # pragma: no cover
            import traceback
            traceback.print_exc()
            try:
                self.err(500, "internal_error", repr(e))
            except Exception:
                pass

    def test_endpoint(self, method, path, raw):
        global S
        with LOCK:
            if method == "GET" and path == "/_test/export":
                return self.send_json(200, export_doc())
            if method == "POST" and path in ("/_test/reset", "/_test/import"):
                try:
                    body = json.loads(raw.decode("utf-8"))
                    if path == "/_test/reset":
                        new = build_reset(body)
                        rec = {"op": "reset", "body": body}
                    else:
                        new = build_import(body)
                        rec = {"op": "import", "doc": body}
                except ApiError as e:
                    return self.send_json(e.status, e.body)
                except Exception:
                    return self.err(422, "validation_failed", "invalid body")
                journal_rewrite(rec)
                S = new
                return self.send_json(204, None)
        self.err(404, "not_found", "no such route")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256
    allow_reuse_address = True


def main():
    load()
    Server(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
