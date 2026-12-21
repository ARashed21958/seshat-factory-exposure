"""Exposure service, stage 4. Standard library only.

State is a plain JSON-safe dict S. Durability: every accepted state change (and every
stored keyed refusal) is appended to a journal and fsynced before the response is sent.
On start the journal is replayed through the same code path.
A package is keyed "<ecosystem> <name>" (pkey) inside the state.
"""
import hashlib
import json
import os
import re
import sys
import threading
import time
from functools import lru_cache, total_ordering
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

PORT = int(os.environ.get("PORT", "8080"))
DATA_DIR = os.environ.get("DATA_DIR", "/data")
JOURNAL = os.path.join(DATA_DIR, "journal.jsonl")

LOCK = threading.RLock()
S = None
KCACHE = {}
READK = None   # while answering a `known` read: the number of accepted requests it may see
JF = None

ECOS = ("plain", "wren", "heron", "crane")
ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
NUM = r"(?:0|[1-9][0-9]{0,8})"
PLAIN_RE = re.compile(r"(%s)\.(%s)\.(%s)" % (NUM, NUM, NUM))
IDENTS = r"[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*"
WREN_RE = re.compile(r"(%s)\.(%s)\.(%s)(?:-(%s))?(?:\+(%s))?" % (NUM, NUM, NUM, IDENTS, IDENTS))
NUM_RE = re.compile(NUM)
HERON_RE = re.compile(r"(?:(%s)!)?(%s(?:\.%s){0,4})(?:(a|b|rc)(%s)|\.(post|dev)(%s))?" % (NUM, NUM, NUM, NUM, NUM))
CR_EPOCH = re.compile(r"(%s):(.*)" % NUM, re.S)
CR_CHARS = re.compile(r"[0-9A-Za-z.+~]+")
CR_PAIRS = re.compile(r"([^0-9]*)([0-9]*)")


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


# ---------------------------------------------------------------- versions
def _crane_weight(ch):
    if ch == "~":
        return -1
    if ch == ".":
        return 200
    if ch == "+":
        return 300
    return ord(ch)


def _crane_part(s):
    out = []
    for nd, dg in CR_PAIRS.findall(s):
        out.append((tuple(_crane_weight(c) for c in nd) + (0,), int(dg) if dg else 0))
    while out and out[-1] == ((0,), 0):
        out.pop()
    return out


_PAD = ((0,), 0)


def _cmp_parts(a, b):
    for i in range(max(len(a), len(b))):
        x = a[i] if i < len(a) else _PAD
        y = b[i] if i < len(b) else _PAD
        if x != y:
            return -1 if x < y else 1
    return 0


@total_ordering
class CraneKey:
    __slots__ = ("e", "up", "rev")

    def __init__(self, e, up, rev):
        self.e, self.up, self.rev = e, up, rev

    def cmp(self, o):
        if self.e != o.e:
            return -1 if self.e < o.e else 1
        return _cmp_parts(self.up, o.up) or _cmp_parts(self.rev, o.rev)

    def __eq__(self, o):
        return self.cmp(o) == 0

    def __lt__(self, o):
        return self.cmp(o) < 0

    def __hash__(self):
        return hash(self.e)


def _parse_plain(t):
    m = PLAIN_RE.fullmatch(t)
    return tuple(int(x) for x in m.groups()) if m else None


def _parse_wren(t):
    m = WREN_RE.fullmatch(t)
    if not m:
        return None
    core = tuple(int(x) for x in m.groups()[:3])
    pre = m.group(4)
    if pre is None:
        return core + ((1,),)
    ids = []
    for i in pre.split("."):
        if i.isdigit() and i.isascii():
            if not NUM_RE.fullmatch(i):
                return None
            ids.append((1, int(i)))
        else:
            ids.append((0, i))
    return core + ((0, tuple(ids)),)


_SUFFIX = {"dev": 0, "a": 1, "b": 2, "rc": 3, None: 4, "post": 5}


def _parse_heron(t):
    m = HERON_RE.fullmatch(t)
    if not m:
        return None
    ep = int(m.group(1)) if m.group(1) else 0
    rel = [int(x) for x in m.group(2).split(".")]
    while rel and rel[-1] == 0:
        rel.pop()
    kind = m.group(3) or m.group(5)
    num = m.group(4) or m.group(6)
    return (ep, tuple(rel), _SUFFIX[kind], int(num) if num else 0)


def _parse_crane(t):
    ep = 0
    m = CR_EPOCH.fullmatch(t)
    if m:
        ep, t = int(m.group(1)), m.group(2)
    if "-" in t:
        up, rev = t.split("-", 1)
    else:
        up, rev = t, "0"
    if not up or not ("0" <= up[0] <= "9"):
        return None
    if not CR_CHARS.fullmatch(up) or not CR_CHARS.fullmatch(rev):
        return None
    if re.search(r"[0-9]{10}", up) or re.search(r"[0-9]{10}", rev):
        return None
    return CraneKey(ep, _crane_part(up), _crane_part(rev))


_PARSERS = {"plain": _parse_plain, "wren": _parse_wren, "heron": _parse_heron, "crane": _parse_crane}


@lru_cache(maxsize=100000)
def _vk(eco, text):
    return _PARSERS[eco](text)


def need_version(eco, text):
    """Validated order key for a version text of the ecosystem, else 422."""
    if not isinstance(text, str) or len(text) > 64:
        raise bad("bad version")
    k = _vk(eco, text)
    if k is None:
        raise bad("bad version")
    return k


def vk(eco, text):
    return _vk(eco, text)


# ---------------------------------------------------------------- helpers
def is_int(x):
    return type(x) is int


def is_str(x):
    return isinstance(x, str)


def is_id(v):
    return is_str(v) and ID_RE.fullmatch(v) is not None


def is_name(v):
    return is_str(v) and NAME_RE.fullmatch(v) is not None


def pk(eco, name):
    return eco + " " + name


def unpk(p):
    e, n = p.split(" ", 1)
    return e, n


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


def check_eco(o):
    e = o.get("ecosystem", "plain")
    if not is_str(e) or e not in ECOS:
        raise bad("bad ecosystem")
    return e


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


def in_ranges(eco, v, ranges):
    t = vk(eco, v)
    for r in ranges:
        lo, hi = r["introduced"], r["fixed"]
        if (lo is None or t >= vk(eco, lo)) and (hi is None or t < vk(eco, hi)):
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


def find_release(p, eco, text):
    k = vk(eco, text)
    for r in S["releases"].get(p, ()):
        if vk(eco, r["version"]) == k:
            return r
    return None


def new_state():
    return {"tokens": {}, "used": {}, "teams": {}, "deployments": {}, "releases": {},
            "advisories": {}, "adv_by_pkg": {}, "exposures": {}, "plans": {},
            "freezes": {}, "max_day": 0, "idem": {}, "exp_hist": {}, "scan_hist": {},
            "chg_hist": {}, "floor": 0, "accept": {}, "log": [], "live_from": {}, "dep_ver": {},
            "scan_floor": 0, "known_floor": 0}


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
        crit = check_criticality(d["criticality"])
        win = check_windows(d["windows"])
        st["deployments"][d["deployment_id"]] = {
            "deployment_id": d["deployment_id"], "team_id": d["team_id"],
            "criticality": crit, "windows": win, "packages": {}, "last_scan_day": None}
        st["chg_hist"][d["deployment_id"]] = [[-1, crit, list(win), 0]]
        st["scan_hist"][d["deployment_id"]] = []
    return st


def checksum(state):
    return hashlib.sha256(json.dumps(state, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def export_doc():
    state = json.loads(json.dumps(S))
    return {"format": "exposure-state", "version": 4, "state": state, "checksum": checksum(state)}


S1_KEYS = {"tokens", "used", "teams", "deployments", "releases", "advisories", "adv_by_pkg",
           "exposures", "plans", "max_day", "idem"}
S2_KEYS = S1_KEYS | {"freezes"}


def convert_stage1(st):
    """Turn a stage-1 state (all packages plain) into a stage-2 state."""
    out = json.loads(json.dumps(st))
    out["freezes"] = {}
    out["releases"] = {pk("plain", p): [{"version": v, "day": 0, "yanked": None} for v in vs]
                       for p, vs in st["releases"].items()}
    out["adv_by_pkg"] = {pk("plain", p): ids for p, ids in st["adv_by_pkg"].items()}
    for a in out["advisories"].values():
        a["ecosystem"] = "plain"
    for d in out["deployments"].values():
        d["packages"] = {pk("plain", p): v for p, v in d["packages"].items()}
    for plan in out["plans"].values():
        plan["upgrades"] = [{"deployment_id": u["deployment_id"], "ecosystem": "plain",
                             "package": u["package"], "version": u["version"]} for u in plan["upgrades"]]
    return out


def convert_stage2(st):
    """Turn a stage-2 state into a stage-3 state: no requirements, history starts here."""
    out = json.loads(json.dumps(st))
    for lst in out["releases"].values():
        for r in lst:
            r["requires"] = []
    out["exp_hist"] = []
    out["floor"] = out["max_day"]
    out["chg_hist"] = {i: [[-1, d["criticality"], list(d["windows"])]] for i, d in out["deployments"].items()}
    out["scan_hist"] = {i: ([[d["last_scan_day"], d["packages"]]] if d["last_scan_day"] is not None else [])
                        for i, d in out["deployments"].items()}
    return out


S3_KEYS = S2_KEYS | {"exp_hist", "scan_hist", "chg_hist", "floor"}


def convert_stage3(st):
    """Turn a stage-3 state into a stage-4 state: nothing amended, withdrawn or accepted."""
    out = json.loads(json.dumps(st))
    for a in out["advisories"].values():
        a["versions"] = [[a["published_day"], 0, a["ranges"], a["severity"]]]
        a["amended_day"] = None
        a["withdrawn_day"] = None
        a["withdrawn_seq"] = None
        a["exploited_seq"] = 0 if a["exploited_day"] is not None else None
    for exps in out["exposures"].values():
        for e in exps.values():
            e.pop("fix_by", None)
            e["seq"] = 0
    hist = {}
    for dep, aid, opened, _fb, closed in out["exp_hist"]:
        hist.setdefault(dep, []).append([aid, opened, closed, 0, 0])
    out["exp_hist"] = hist
    out["scan_hist"] = {i: [[d, 0, p] for d, p in lst] for i, lst in out["scan_hist"].items()}
    out["chg_hist"] = {i: [x + [0] for x in lst] for i, lst in out["chg_hist"].items()}
    out["accept"] = {}
    out["log"] = []
    out["scan_floor"] = out["max_day"]
    out["known_floor"] = out["max_day"]
    out["live_from"] = {}
    out["dep_ver"] = {}
    return out


def build_import(doc):
    try:
        check_keys(doc, ["format", "version", "state", "checksum"])
        if doc["format"] != "exposure-state" or doc["version"] not in (1, 2, 3, 4):
            raise bad()
        st = doc["state"]
        if not isinstance(st, dict) or checksum(st) != doc["checksum"]:
            raise bad("checksum mismatch")
        if doc["version"] == 1:
            if set(st) != S1_KEYS:
                raise bad("bad state")
            return convert_stage3(convert_stage2(convert_stage1(st)))
        if doc["version"] == 2:
            if set(st) != S2_KEYS:
                raise bad("bad state")
            return convert_stage3(convert_stage2(st))
        if doc["version"] == 3:
            if set(st) != S3_KEYS:
                raise bad("bad state")
            return convert_stage3(st)
        if set(st) != set(new_state()):
            raise bad("bad state")
        return json.loads(json.dumps(st))
    except ApiError:
        raise
    except Exception:
        raise bad("invalid document")


# ---------------------------------------------------------------- views
def pkg_list(packages):
    out = []
    for p in sorted(packages, key=lambda p: unpk(p)):
        e, n = unpk(p)
        out.append({"ecosystem": e, "package": n, "version": packages[p]})
    return out


def dep_view(dep):
    return {"deployment_id": dep["deployment_id"], "team_id": dep["team_id"],
            "criticality": dep["criticality"], "windows": dep["windows"],
            "packages": pkg_list(dep["packages"]), "last_scan_day": dep["last_scan_day"]}


def dep_state_at(dep_id, as_of):
    """(criticality, windows, packages, last_scan_day) at the end of day as_of (None: now)."""
    dep = S["deployments"][dep_id]
    if as_of is None:
        return dep["criticality"], dep["windows"], dep["packages"], dep["last_scan_day"]
    k = READK
    crit, win = dep["criticality"], dep["windows"]
    for d, cr, w, sq in reversed(S["chg_hist"][dep_id]):
        if d <= as_of and (k is None or sq <= k):
            crit, win = cr, w
            break
    pkgs, last = {}, None
    for d, sq, pk_ in reversed(S["scan_hist"][dep_id]):
        if d <= as_of and (k is None or sq <= k):
            pkgs, last = pk_, d
            break
    return crit, win, pkgs, last


def dep_view_at(dep_id, as_of):
    dep = S["deployments"][dep_id]
    crit, win, pkgs, last = dep_state_at(dep_id, as_of)
    return {"deployment_id": dep_id, "team_id": dep["team_id"], "criticality": crit,
            "windows": win, "packages": pkg_list(pkgs), "last_scan_day": last}


def adv_view(a):
    return {"advisory_id": a["advisory_id"], "ecosystem": a["ecosystem"], "package": a["package"],
            "ranges": [dict(r) for r in a["ranges"]], "severity": a["severity"],
            "likelihood": a["likelihood"], "published_day": a["published_day"],
            "amended_day": a["amended_day"], "withdrawn_day": a["withdrawn_day"],
            "exploited_day": a["exploited_day"]}


def apkey(a):
    return pk(a["ecosystem"], a["package"])


def build_graph(packages):
    """Requirement edges between the packages a deployment runs: (reverse adjacency, in-degree)."""
    rev = {}
    indeg = {p: 0 for p in packages}
    for x, txt in packages.items():
        eco = x.split(" ", 1)[0]
        r = find_release(x, eco, txt)
        for req in (r["requires"] if r else ()):
            y = pk(eco, req["package"])
            if y in packages:
                rev.setdefault(y, []).append(x)
                indeg[y] += 1
    return rev, indeg


def via_of(graph, target):
    rev, indeg = graph
    seen = {target}
    stack = [target]
    names = set()
    while stack:
        n = stack.pop()
        if indeg.get(n, 0) == 0:
            names.add(unpk(n)[1])
        for x in rev.get(n, ()):
            if x not in seen:
                seen.add(x)
                stack.append(x)
    return sorted(names)


def nseq():
    """The acceptance number the request being handled gets if it is accepted."""
    return len(S["log"]) + 1


def version_at(dep_id, k):
    """The exposure bookkeeping of a deployment as it stood after k accepted requests."""
    if S["live_from"].get(dep_id, 0) <= k:
        return S["exposures"].get(dep_id, {}), S["exp_hist"].get(dep_id, [])
    best = ({}, [])
    for frm, exps, hist in S["dep_ver"].get(dep_id, ()):
        if frm <= k:
            best = (exps, hist)
    return best


def exposure_records(as_of):
    """(dep_id, advisory_id, record) of the exposures open at the end of day as_of (None: now)."""
    k = READK
    out = []
    if k is None:
        for dep_id, exps in S["exposures"].items():
            for aid, e in exps.items():
                if as_of is None or e["opened_day"] <= as_of:
                    out.append((dep_id, aid, e))
        if as_of is not None:
            for dep_id, hist in S["exp_hist"].items():
                for aid, opened, closed, _os, _cs in hist:
                    if opened <= as_of < closed:
                        out.append((dep_id, aid, {"opened_day": opened}))
        return out
    for dep_id in S["deployments"]:
        exps, hist = version_at(dep_id, k)
        for aid, e in exps.items():
            if e["seq"] <= k and e["opened_day"] <= as_of:
                out.append((dep_id, aid, e))
        for aid, opened, closed, osq, csq in hist:
            if osq <= k and opened <= as_of and (csq > k or as_of < closed):
                out.append((dep_id, aid, {"opened_day": opened}))
    return out


def sev_at(a, day):
    """The advisory's severity at the end of day (None: the latest)."""
    if day is None:
        return a["severity"]
    k = READK
    sev = a["versions"][0][3]
    for v in a["versions"]:
        if v[0] <= day and (k is None or v[1] <= k):
            sev = v[3]
    return sev


def accepted_until(dep_id, aid, day):
    k = READK
    best = None
    for f, u, sq in S["accept"].get(dep_id, {}).get(aid, ()):
        if f <= day <= u and (k is None or sq <= k) and (best is None or u > best):
            best = u
    return best


def exp_calc(dep_id, aid, opened, as_of, today, crit):
    """(fix_by, accepted_until, exploited, overdue, weight) of an exposure on day `today`."""
    a = S["advisories"][aid]
    sev = sev_at(a, as_of)
    fix_by = opened + fix_offset(sev)
    au = accepted_until(dep_id, aid, today)
    exploited = (a["exploited_day"] is not None and a["exploited_day"] <= today
                 and (READK is None or a["exploited_seq"] <= READK))
    if au is not None:
        return fix_by, au, exploited, False, 0
    late = today > fix_by
    w = crit * sev * (10 if exploited else 1) * (5 if late else 1)
    return fix_by, None, exploited, late, w


def exp_view(dep_id, aid, e, packages, today, graph, as_of):
    a = S["advisories"][aid]
    p = apkey(a)
    fix_by, au, exploited, overdue, _w = exp_calc(dep_id, aid, e["opened_day"], as_of, today, 0)
    return {"deployment_id": dep_id, "advisory_id": aid, "ecosystem": a["ecosystem"],
            "package": a["package"], "version": packages[p], "via": via_of(graph, p),
            "opened_day": e["opened_day"], "fix_by": fix_by, "exploited": exploited,
            "overdue": overdue, "accepted_until": au}


def close_exposure(dep_id, aid, day):
    exps = S["exposures"].get(dep_id)
    e = exps.pop(aid)
    if not exps:
        S["exposures"].pop(dep_id)
    S["exp_hist"].setdefault(dep_id, []).append([aid, e["opened_day"], day, e["seq"], nseq()])


def recompute(dep_id, day):
    """A scan at the end of the timeline: open and close exposures at `day`."""
    dep = S["deployments"][dep_id]
    old = S["exposures"].get(dep_id, {})
    new = {}
    for p, ver in dep["packages"].items():
        eco = p.split(" ", 1)[0]
        for aid in S["adv_by_pkg"].get(p, []):
            a = S["advisories"][aid]
            if a["withdrawn_day"] is None and in_ranges(eco, ver, a["ranges"]):
                new[aid] = old.get(aid) or {"opened_day": day, "seq": nseq()}
    for aid, e in old.items():
        if aid not in new:
            S["exp_hist"].setdefault(dep_id, []).append([aid, e["opened_day"], day, e["seq"], nseq()])
    if new:
        S["exposures"][dep_id] = new
    else:
        S["exposures"].pop(dep_id, None)


def rebuild_dep(dep_id):
    """Work out every exposure of a deployment again from its scans and the advisories' timelines.
    The bookkeeping it replaces is kept, so a `known` read can still see it."""
    S["dep_ver"].setdefault(dep_id, []).append([S["live_from"].get(dep_id, 0),
                                                S["exposures"].get(dep_id, {}),
                                                S["exp_hist"].get(dep_id, [])])
    S["live_from"][dep_id] = nseq()
    scans = S["scan_hist"][dep_id]
    pkeys = set()
    for _d, _sq, pkgs in scans:
        pkeys.update(pkgs)
    aids = set()
    for p in pkeys:
        aids.update(S["adv_by_pkg"].get(p, ()))
    hist, opened = [], {}
    for aid in sorted(aids):
        a = S["advisories"][aid]
        p = apkey(a)
        eco = a["ecosystem"]
        evs = [(d, sq, 0, pkgs) for d, sq, pkgs in scans]
        evs += [(v[0], v[1], 1, v[2]) for v in a["versions"]]
        if a["withdrawn_day"] is not None:
            evs.append((a["withdrawn_day"], a["withdrawn_seq"], 2, None))
        evs.sort(key=lambda e: (e[0], e[1]))
        pkgs = None
        ranges = None
        withdrawn = False
        since = None
        since_sq = None
        for d, sq, kind, val in evs:
            if kind == 0:
                pkgs = val
            elif kind == 1:
                ranges = val
            else:
                withdrawn = True
            holds = (not withdrawn and ranges is not None and pkgs is not None and p in pkgs
                     and in_ranges(eco, pkgs[p], ranges))
            if holds and since is None:
                since, since_sq = d, sq
            elif not holds and since is not None:
                hist.append([aid, since, d, since_sq, sq])
                since = None
        if since is not None:
            opened.setdefault(aid, {"opened_day": since, "seq": since_sq})
    if hist:
        S["exp_hist"][dep_id] = hist
    else:
        S["exp_hist"].pop(dep_id, None)
    if opened:
        S["exposures"][dep_id] = opened
    else:
        S["exposures"].pop(dep_id, None)


# ---------------------------------------------------------------- context
class Ctx:
    def __init__(self, caller, method, path, key, raw):
        self.caller, self.method, self.path, self.key, self.raw = caller, method, path, key, raw
        self.gated = False
        self.day = None
        self.body = None
        self.query = {}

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

    def gate(self, day, late=0):
        sig = [self.method + " " + self.path, json.dumps(self.body, sort_keys=True, separators=(",", ":"))]
        ent = S["idem"].get(self.caller, {}).get(self.key)
        if ent is not None:
            if ent["sig"] == sig:
                raise Replay(ent["status"], ent["resp"])
            raise ApiError(409, "idempotency_key_reuse", "key used with a different request")
        self.sig = sig
        self.gated = True
        self.day = day
        limit = S["max_day"]
        if late:
            limit = max(limit - late, S["scan_floor"])
        if day < limit:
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
    check_keys(b, ["package", "version", "day"], ["ecosystem", "requires"])
    eco = check_eco(b)
    if not is_name(b["package"]):
        raise bad("bad package")
    need_version(eco, b["version"])
    day = check_day(b["day"])
    reqs = []
    if "requires" in b:
        rl = b["requires"]
        if not isinstance(rl, list) or len(rl) > 10:
            raise bad("requires must be a list of up to 10")
        seen = set()
        for q in rl:
            check_keys(q, ["package", "range"])
            if not is_name(q["package"]) or q["package"] == b["package"] or q["package"] in seen:
                raise bad("bad or repeated required package")
            seen.add(q["package"])
            rg = q["range"]
            check_keys(rg, ["introduced", "fixed"])
            ks = {}
            for k in ("introduced", "fixed"):
                if rg[k] is not None:
                    ks[k] = need_version(eco, rg[k])
            if "introduced" in ks and "fixed" in ks and not ks["introduced"] < ks["fixed"]:
                raise bad("introduced must be older than fixed")
            reqs.append({"package": q["package"],
                         "range": {"introduced": rg["introduced"], "fixed": rg["fixed"]}})
    c.gate(day)
    p = pk(eco, b["package"])
    if find_release(p, eco, b["version"]) is not None:
        raise ApiError(409, "already_released", "already released")
    lst = S["releases"].setdefault(p, [])
    lst.append({"version": b["version"], "day": day, "yanked": None, "requires": reqs})
    lst.sort(key=lambda r: vk(eco, r["version"]))
    return 201, {"release": {"ecosystem": eco, "package": b["package"], "version": b["version"],
                             "day": day, "requires": reqs}}


def h_yank(c):
    c.need_key()
    b = c.parse()
    check_keys(b, ["package", "version", "day"], ["ecosystem"])
    eco = check_eco(b)
    if not is_name(b["package"]):
        raise bad("bad package")
    need_version(eco, b["version"])
    day = check_day(b["day"])
    c.gate(day)
    r = find_release(pk(eco, b["package"]), eco, b["version"])
    if r is None:
        raise ApiError(409, "unknown_release", "release not found")
    if r["yanked"] is not None:
        raise ApiError(409, "already_yanked", "already yanked")
    r["yanked"] = day
    return 200, {"yank": {"ecosystem": eco, "package": b["package"], "version": r["version"], "day": day}}


def h_freeze(c):
    c.need_key()
    b = c.parse()
    check_keys(b, ["deployment_id", "from", "until", "day"])
    if not is_id(b["deployment_id"]):
        raise bad("bad deployment_id")
    day = check_day(b["day"])
    if not is_int(b["from"]) or b["from"] < day:
        raise bad("from must be an integer >= day")
    if not is_int(b["until"]) or b["until"] < b["from"]:
        raise bad("until must be an integer >= from")
    c.gate(day)
    dep = S["deployments"].get(b["deployment_id"])
    if dep is None or (c.caller.startswith("team:") and dep["team_id"] != c.caller[5:]):
        raise notfound("unknown deployment")
    S["freezes"].setdefault(dep["deployment_id"], []).append([b["from"], b["until"]])
    return 201, {"freeze": {"deployment_id": dep["deployment_id"], "from": b["from"],
                            "until": b["until"], "day": day}}


def parse_ranges(eco, rs):
    if not isinstance(rs, list) or not 1 <= len(rs) <= 10:
        raise bad("ranges must hold 1..10 entries")
    ranges = []
    for r in rs:
        check_keys(r, ["introduced", "fixed"])
        keys = {}
        for k in ("introduced", "fixed"):
            if r[k] is not None:
                keys[k] = need_version(eco, r[k])
        if "introduced" in keys and "fixed" in keys and not keys["introduced"] < keys["fixed"]:
            raise bad("introduced must be older than fixed")
        ranges.append({"introduced": r["introduced"], "fixed": r["fixed"]})
    return ranges


def check_severity(v):
    if not is_int(v) or not 0 <= v <= 100:
        raise bad("bad severity")
    return v


def h_adv_create(c):
    c.need_key()
    b = c.parse()
    check_keys(b, ["advisory_id", "package", "ranges", "severity", "likelihood", "day"], ["ecosystem"])
    eco = check_eco(b)
    if not is_id(b["advisory_id"]) or not is_name(b["package"]):
        raise bad("bad id or package")
    ranges = parse_ranges(eco, b["ranges"])
    check_severity(b["severity"])
    if not is_int(b["likelihood"]) or not 0 <= b["likelihood"] <= 1000:
        raise bad("bad likelihood")
    day = check_day(b["day"])
    c.gate(day)
    aid = b["advisory_id"]
    if aid in S["advisories"]:
        raise ApiError(409, "already_exists", "advisory exists")
    a = {"advisory_id": aid, "ecosystem": eco, "package": b["package"], "ranges": ranges,
         "severity": b["severity"], "likelihood": b["likelihood"], "published_day": day,
         "exploited_day": None, "exploited_seq": None, "versions": [[day, len(S["log"]) + 1, ranges, b["severity"]]],
         "amended_day": None, "withdrawn_day": None, "withdrawn_seq": None}
    S["advisories"][aid] = a
    p = apkey(a)
    S["adv_by_pkg"].setdefault(p, []).append(aid)
    for dep_id, dep in S["deployments"].items():
        v = dep["packages"].get(p)
        if v is not None and in_ranges(eco, v, ranges):
            S["exposures"].setdefault(dep_id, {})[aid] = {"opened_day": day, "seq": nseq()}
    return 201, {"advisory": adv_view(a)}


def h_adv_exploited(c, aid):
    if aid not in S["advisories"]:
        raise notfound("unknown advisory")
    c.need_key()
    b = c.parse()
    check_keys(b, ["day"], ["since"])
    day = check_day(b["day"])
    since = None
    if "since" in b:
        since = b["since"]
        if not is_int(since) or not 0 <= since <= day:
            raise bad("since must be a day from 0 to day")
    c.gate(day)
    a = S["advisories"][aid]
    if a["withdrawn_day"] is not None:
        raise ApiError(409, "withdrawn", "advisory is withdrawn")
    if a["exploited_day"] is not None:
        raise ApiError(409, "already_exploited", "already exploited")
    if since is not None and since < a["published_day"]:
        raise ApiError(409, "before_publication", "since is before publication")
    a["exploited_day"] = day if since is None else since
    a["exploited_seq"] = nseq()
    return 200, {"advisory": adv_view(a)}


def reevaluate(aid, day):
    """The advisory's ranges changed at `day`: open and close its exposures."""
    a = S["advisories"][aid]
    p, eco = apkey(a), a["ecosystem"]
    for dep_id, dep in S["deployments"].items():
        v = dep["packages"].get(p)
        holds = v is not None and in_ranges(eco, v, a["ranges"])
        is_open = aid in S["exposures"].get(dep_id, {})
        if holds and not is_open:
            S["exposures"].setdefault(dep_id, {})[aid] = {"opened_day": day, "seq": nseq()}
        elif is_open and not holds:
            close_exposure(dep_id, aid, day)


def h_amend(c, aid):
    if aid not in S["advisories"]:
        raise notfound("unknown advisory")
    c.need_key()
    b = c.parse()
    check_keys(b, ["day"], ["ranges", "severity"])
    day = check_day(b["day"])
    if "ranges" not in b and "severity" not in b:
        raise bad("nothing to amend")
    eco = S["advisories"][aid]["ecosystem"]
    ranges = parse_ranges(eco, b["ranges"]) if "ranges" in b else None
    sev = check_severity(b["severity"]) if "severity" in b else None
    c.gate(day)
    a = S["advisories"][aid]
    if a["withdrawn_day"] is not None:
        raise ApiError(409, "withdrawn", "advisory is withdrawn")
    if ranges is not None:
        a["ranges"] = ranges
    if sev is not None:
        a["severity"] = sev
    a["versions"].append([day, len(S["log"]) + 1, a["ranges"], a["severity"]])
    a["amended_day"] = day
    if ranges is not None:
        reevaluate(aid, day)
    return 200, {"advisory": adv_view(a)}


def h_withdraw(c, aid):
    if aid not in S["advisories"]:
        raise notfound("unknown advisory")
    c.need_key()
    b = c.parse()
    check_keys(b, ["day"])
    day = check_day(b["day"])
    c.gate(day)
    a = S["advisories"][aid]
    if a["withdrawn_day"] is not None:
        raise ApiError(409, "withdrawn", "advisory is withdrawn")
    a["withdrawn_day"] = day
    a["withdrawn_seq"] = len(S["log"]) + 1
    for dep_id in [d for d, exps in S["exposures"].items() if aid in exps]:
        close_exposure(dep_id, aid, day)
    return 200, {"advisory": adv_view(a)}


def h_accept(c):
    c.need_key()
    b = c.parse()
    check_keys(b, ["deployment_id", "advisory_id", "until", "day"])
    if not is_id(b["deployment_id"]) or not is_id(b["advisory_id"]):
        raise bad("bad id")
    day = check_day(b["day"])
    if not is_int(b["until"]) or b["until"] < day:
        raise bad("until must be a day >= day")
    c.gate(day)
    dep = S["deployments"].get(b["deployment_id"])
    if dep is None or (c.caller.startswith("team:") and dep["team_id"] != c.caller[5:]):
        raise notfound("unknown deployment")
    if b["advisory_id"] not in S["exposures"].get(dep["deployment_id"], {}):
        raise ApiError(409, "not_exposed", "no open exposure")
    S["accept"].setdefault(dep["deployment_id"], {}).setdefault(b["advisory_id"], []).append([day, b["until"], nseq()])
    return 201, {"acceptance": {"deployment_id": dep["deployment_id"], "advisory_id": b["advisory_id"],
                                "from": day, "until": b["until"]}}


def h_scan(c, dep_id):
    if dep_id not in S["deployments"]:
        raise notfound("unknown deployment")
    c.need_key()
    b = c.parse()
    check_keys(b, ["day", "packages"])
    day = check_day(b["day"])
    if not isinstance(b["packages"], list):
        raise bad("packages must be a list")
    pkgs = {}
    for e in b["packages"]:
        check_keys(e, ["package", "version"], ["ecosystem"])
        eco = check_eco(e)
        if not is_name(e["package"]):
            raise bad("bad package")
        need_version(eco, e["version"])
        p = pk(eco, e["package"])
        if p in pkgs:
            raise bad("package listed twice")
        pkgs[p] = e["version"]
    c.gate(day, 14)
    for p, v in pkgs.items():
        if find_release(p, p.split(" ", 1)[0], v) is None:
            raise ApiError(409, "unknown_release", "unknown release %s %s" % (p, v))
    dep = S["deployments"][dep_id]
    hist = S["scan_hist"][dep_id]
    pos = len(hist)
    while pos > 0 and hist[pos - 1][0] > day:
        pos -= 1
    hist.insert(pos, [day, len(S["log"]) + 1, pkgs])
    is_last = pos == len(hist) - 1
    fast = is_last and day >= S["max_day"]
    if is_last:
        dep["packages"] = pkgs
        dep["last_scan_day"] = day
    if fast:
        recompute(dep_id, day)
    else:
        rebuild_dep(dep_id)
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
    S["chg_hist"][dep_id].append([day, dep["criticality"], list(dep["windows"]), nseq()])
    return 200, {"deployment": dep_view(dep)}


def frozen(dep_id, day):
    for f, u in S["freezes"].get(dep_id, ()):
        if f <= day <= u:
            return True
    return False


class Stop(Exception):
    pass


class Planner:
    LMAX = 6
    BUDGET = 4000

    def __init__(self, day, slots):
        self.day, self.slots = day, slots
        self.assign = {}          # dep_id -> {pkey: release text}
        self.plain_n = 0
        self.shared = set()       # (pkey, release text) of non-plain upgrades: one slot each
        self.ups = []
        self.relc, self.candc = {}, {}
        self.deadline = time.monotonic() + 0.5
        self.dver, self.dead = {}, {}
        self.nodes = 0
        self.trunc = False
        self.closec = {}

    def rel(self, p, txt):
        k = (p, txt)
        r = self.relc.get(k)
        if r is None:
            r = self.relc[k] = find_release(p, p.split(" ", 1)[0], txt)
        return r

    def newer(self, p, cur):
        k = (p, cur)
        out = self.candc.get(k)
        if out is None:
            eco = p.split(" ", 1)[0]
            ck = vk(eco, cur)
            out = self.candc[k] = [r for r in S["releases"].get(p, ())
                                   if r["yanked"] is None and vk(eco, r["version"]) > ck]
        return out

    def extra(self, items):
        n = 0
        seen = set()
        for p, t in items:
            if p.startswith("plain "):
                n += 1
            elif (p, t) not in self.shared and (p, t) not in seen:
                seen.add((p, t))
                n += 1
        return n

    def violations(self, packages, assign):
        final = {p: assign.get(p, v) for p, v in packages.items()}
        out = []
        for p, txt in final.items():
            eco = p.split(" ", 1)[0]
            for req in self.rel(p, txt)["requires"]:
                y = pk(eco, req["package"])
                if p in assign:
                    if y not in final or not in_ranges(eco, final[y], [req["range"]]):
                        out.append(("a", p, y, req["range"]))
                elif y in assign and not in_ranges(eco, final[y], [req["range"]]):
                    out.append(("b", p, y, req["range"]))
        return out

    def dfs(self, packages, assign, new, limit, room):
        self.nodes += 1
        if self.nodes > self.BUDGET or time.monotonic() > self.deadline:
            raise Stop()
        v = self.violations(packages, assign)
        if not v:
            return new
        if len(new) >= limit:
            self.trunc = True
            return None
        kind, x, y, rng = v[0]
        if kind == "a":
            if y not in packages or y in assign:
                return None
            target, eco = y, y.split(" ", 1)[0]
            cands = [r for r in self.newer(y, packages[y]) if in_ranges(eco, r["version"], [rng])]
        else:
            if x in assign:
                return None
            target = x
            cands = self.newer(x, packages[x])
        for r in cands:
            nnew = {**new, target: r["version"]}
            if self.extra(list(nnew.items())) > room:
                continue
            res = self.dfs(packages, {**assign, target: r["version"]}, nnew, limit, room)
            if res is not None:
                return res
        return None

    def find(self, dep_id, a, lmax):
        """The smallest set of upgrades of dep_id that closes exposure to a and that rule 3 lets
        the plan take; the closing version is the oldest that works. None when there is none."""
        p, eco = apkey(a), a["ecosystem"]
        packages = S["deployments"][dep_id]["packages"]
        base = self.assign.get(dep_id, {})
        if p in base:
            return None
        room = self.slots - (self.plain_n + len(self.shared))
        ck = (a["advisory_id"], packages[p])
        closing = self.closec.get(ck)
        if closing is None:
            closing = self.closec[ck] = [r for r in self.newer(p, packages[p])
                                         if not in_ranges(eco, r["version"], a["ranges"])]
        if room <= 0:
            if eco == "plain":
                return None
            closing = [r for r in closing if (p, r["version"]) in self.shared]
        if not closing:
            return None
        self.nodes = 0
        try:
            for limit in range(1, lmax + 1):
                self.trunc = False
                for r in closing:
                    new = {p: r["version"]}
                    if self.extra(list(new.items())) > room:
                        continue
                    res = self.dfs(packages, {**base, p: r["version"]}, new, limit, room)
                    if res is not None:
                        return res
                if not self.trunc:
                    break
        except Stop:
            if time.monotonic() > self.deadline:
                raise
        return None

    def apply(self, dep_id, new):
        self.assign.setdefault(dep_id, {}).update(new)
        for p, t in new.items():
            eco, name = unpk(p)
            if eco == "plain":
                self.plain_n += 1
            else:
                self.shared.add((p, t))
            self.ups.append({"deployment_id": dep_id, "ecosystem": eco, "package": name, "version": t})
        self.dver[dep_id] = self.dver.get(dep_id, 0) + 1

    def run(self, cands):
        try:
            while True:
                added = False
                for dep_id, aid in cands:
                    res = self.find(dep_id, S["advisories"][aid], 1)
                    if res:
                        self.apply(dep_id, res)
                        added = True
                if added:
                    continue
                found = False
                for dep_id, aid in cands:
                    stamp = (self.dver.get(dep_id, 0), len(self.shared))
                    if self.dead.get((dep_id, aid)) == stamp:
                        continue
                    res = self.find(dep_id, S["advisories"][aid], self.LMAX)
                    if res:
                        self.apply(dep_id, res)
                        found = True
                        break
                    self.dead[(dep_id, aid)] = stamp
                if not found:
                    break
        except Stop:
            pass
        return self.ups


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
        if day % 7 not in dep["windows"] or frozen(dep_id, day):
            continue
        for aid, e in exps.items():
            if accepted_until(dep_id, aid, day) is not None:
                continue
            w = exp_calc(dep_id, aid, e["opened_day"], None, day, dep["criticality"])[4]
            cands.append((-w, dep_id, aid))
    cands.sort()
    ups = Planner(day, slots).run([(d, a) for _, d, a in cands])
    plan = {"day": day, "slots": slots, "upgrades": ups}
    S["plans"][str(day)] = plan
    return 201, {"plan": plan}


def qdict(query):
    q = {}
    for k, v in query.items():
        if len(v) != 1:
            raise bad("repeated parameter")
        q[k] = v[0]
    return q


def parse_as_of(q):
    if "as_of" not in q:
        return None
    s = q["as_of"]
    if not re.fullmatch(r"0|[1-9][0-9]{0,17}", s):
        raise bad("as_of must be a day")
    v = int(s)
    if v > S["max_day"] or v < S["floor"]:
        raise bad("as_of out of range")
    return v


def g_adv(c, aid):
    a = S["advisories"].get(aid)
    if a is None:
        raise notfound("unknown advisory")
    return 200, {"advisory": adv_view(a)}


def g_dep(c, dep_id):
    dep = S["deployments"].get(dep_id)
    if dep is None or (c.caller.startswith("team:") and dep["team_id"] != c.caller[5:]):
        raise notfound("unknown deployment")
    as_of = parse_as_of(qdict(c.query))
    if as_of is None:
        return 200, {"deployment": dep_view(dep)}
    return 200, {"deployment": dep_view_at(dep_id, as_of)}


def parse_known(q, as_of):
    if "known" not in q:
        return None
    if as_of is None:
        raise bad("known needs as_of")
    s = q["known"]
    if not re.fullmatch(r"0|[1-9][0-9]{0,17}", s):
        raise bad("known must be a day")
    v = int(s)
    if v < as_of or v > S["max_day"] or v < S["known_floor"]:
        raise bad("known out of range")
    return v


def known_cut(known):
    """How many accepted requests came before the first one dated after `known` (None: all of them)."""
    for i, d in enumerate(S["log"]):
        if d > known:
            return i
    return None


def with_known(known, fn):
    global READK
    old = READK
    READK = None if known is None else known_cut(known)
    try:
        return fn()
    finally:
        READK = old


def g_exposures(c, query):
    team = c.caller[5:] if c.caller.startswith("team:") else None
    q = qdict(query)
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
    as_of = parse_as_of(q)
    known = parse_known(q, as_of)
    eco_f = q.get("ecosystem")
    if eco_f is not None and eco_f not in ECOS:
        raise bad("bad ecosystem")
    return 200, with_known(known, lambda: list_exposures(team, dep_f, limit, after, as_of, eco_f))


def list_exposures(team, dep_f, limit, after, as_of, eco_f):
    today = S["max_day"] if as_of is None else as_of
    rows = []
    for dep_id, aid, e in exposure_records(as_of):
        if dep_f is not None and dep_id != dep_f:
            continue
        if team is not None and S["deployments"][dep_id]["team_id"] != team:
            continue
        if eco_f is not None and S["advisories"][aid]["ecosystem"] != eco_f:
            continue
        if after is not None and not (dep_id, aid) > after:
            continue
        rows.append((dep_id, aid, e))
    rows.sort(key=lambda r: (r[0], r[1]))
    page = rows[:limit]
    states = {}
    out = []
    for dep_id, aid, e in page:
        if dep_id not in states:
            pkgs = dep_state_at(dep_id, as_of)[2]
            states[dep_id] = (pkgs, build_graph(pkgs))
        pkgs, graph = states[dep_id]
        out.append(exp_view(dep_id, aid, e, pkgs, today, graph, as_of))
    return {"exposures": out, "has_more": len(rows) > limit}


def g_summary(c):
    q = qdict(c.query)
    as_of = parse_as_of(q)
    known = parse_known(q, as_of)
    return 200, with_known(known, lambda: summarize(as_of))


def summarize(as_of):
    d = S["max_day"] if as_of is None else as_of
    n = od = ex = risk = 0
    for dep_id, aid, e in exposure_records(as_of):
        crit = dep_state_at(dep_id, as_of)[0]
        _fb, _au, exploited, overdue, w = exp_calc(dep_id, aid, e["opened_day"], as_of, d, crit)
        n += 1
        od += overdue
        ex += exploited
        risk += w
    return {"day": d, "open_exposures": n, "overdue": od, "exploited_open": ex, "risk": risk}


ADV_PATH = re.compile(r"/advisories/([^/]*)")
ADV_SUB_PATH = re.compile(r"/advisories/([^/]*)/(exploited|amendments|withdrawal)")
ADV_SUB = {"exploited": h_adv_exploited, "amendments": h_amend, "withdrawal": h_withdraw}
DEP_PATH = re.compile(r"/deployments/([^/]*)")
DEP_SUB_PATH = re.compile(r"/deployments/([^/]*)/(scans|changes)")

STATIC = {
    ("POST", "/tokens"): (("ops",), h_token),
    ("POST", "/releases"): (("feed",), h_release),
    ("POST", "/yanks"): (("feed",), h_yank),
    ("POST", "/freezes"): (("team", "ops"), h_freeze),
    ("POST", "/acceptances"): (("team", "ops"), h_accept),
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
    m = ADV_SUB_PATH.fullmatch(path)
    if m and method == "POST":
        return ("feed",), ADV_SUB[m.group(2)], (m.group(1),)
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
    c.query = query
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
        S["log"].append(c.day)
    S["idem"].setdefault(caller, {})[c.key] = {"sig": c.sig, "status": status, "resp": body}
    return status, body, True


def route_exists(method, path):
    return route(method, path) is not None


# ---------------------------------------------------------------- dashboard
DASHBOARD = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Exposure dashboard</title>
<style>
body{font-family:system-ui,sans-serif;margin:1.5rem;color:#1b1f24}
fieldset{border:1px solid #c8ccd0;margin:0 0 1rem}
.err{color:#9c1c1c;font-weight:600;margin:.5rem 0}
.sum span{display:inline-block;margin-right:1.5rem}
table{border-collapse:collapse}td,th{border:1px solid #d5d8dc;padding:.2rem .6rem;text-align:left}
</style></head><body>
<h1>Exposure</h1>
<fieldset><legend>Operations token</legend>
<input type="password" autocomplete="off" data-testid="dashboard-token" aria-label="ops token">
<button type="button" data-testid="dashboard-open">Open</button>
<button type="button" data-testid="dashboard-refresh">Refresh</button>
</fieldset>
<div id="err" class="err" data-testid="dashboard-error" role="alert" hidden></div>
<div id="fleet" hidden>
<div class="sum">
<span>Day <b data-testid="summary-day"></b></span>
<span>Open <b data-testid="summary-open-exposures"></b></span>
<span>Overdue <b data-testid="summary-overdue"></b></span>
<span>Exploited open <b data-testid="summary-exploited-open"></b></span>
<span>Risk <b data-testid="summary-risk"></b></span>
</div>
<p><label>Ecosystem
<select data-testid="exposures-ecosystem">
<option value="">All ecosystems</option><option value="plain">plain</option>
<option value="wren">wren</option><option value="heron">heron</option><option value="crane">crane</option>
</select></label></p>
<div data-testid="exposures" id="rows"></div>
</div>
<script>
(function () {
  var $ = function (t) { return document.querySelector('[data-testid="' + t + '"]'); };
  var token = null;
  var fleet = document.getElementById('fleet'), err = document.getElementById('err');
  var seq = 0;
  function fail(msg) {
    fleet.hidden = true;
    document.getElementById('rows').textContent = '';
    err.textContent = msg; err.hidden = false;
  }
  function get(path) {
    return fetch(path, {headers: {'Authorization': 'Bearer ' + token}, cache: 'no-store'})
      .then(function (r) { return r.json().then(function (j) { return {ok: r.ok, body: j}; }); });
  }
  function cell(tr, id, text) {
    var td = document.createElement('td');
    td.setAttribute('data-testid', id); td.textContent = text; tr.appendChild(td);
  }
  function load() {
    var mine = ++seq;
    var eco = $('exposures-ecosystem').value;
    var q = '/exposures?limit=50' + (eco ? '&ecosystem=' + encodeURIComponent(eco) : '');
    return Promise.all([get('/summary'), get(q)]).then(function (res) {
      if (mine !== seq) return;
      if (!res[0].ok || !res[1].ok) { return fail('The token was not accepted.'); }
      var s = res[0].body;
      ['day', 'open_exposures', 'overdue', 'exploited_open', 'risk'].forEach(function (k) {
        $('summary-' + k.replace(/_/g, '-')).textContent = String(s[k]);
      });
      var rows = document.getElementById('rows'); rows.textContent = '';
      res[1].body.exposures.forEach(function (e) {
        var id = 'exposure-' + e.deployment_id + '/' + e.advisory_id;
        var tr = document.createElement('div');
        tr.setAttribute('data-testid', id);
        var sp = function (suffix, text) {
          var x = document.createElement('span'); x.setAttribute('data-testid', id + '-' + suffix);
          x.textContent = text; x.style.marginRight = '1rem'; tr.appendChild(x);
        };
        sp('package', e.ecosystem + ' ' + e.package);
        sp('version', e.version);
        sp('due', String(e.fix_by));
        sp('state', e.exploited ? 'exploited' : (e.overdue ? 'overdue' : 'open'));
        rows.appendChild(tr);
      });
      err.hidden = true; err.textContent = ''; fleet.hidden = false;
    }, function () { if (mine === seq) fail('The fleet could not be read.'); });
  }
  $('dashboard-open').addEventListener('click', function () {
    token = $('dashboard-token').value; load();
  });
  $('dashboard-refresh').addEventListener('click', function () {
    if (token === null) token = $('dashboard-token').value;
    load();
  });
  $('exposures-ecosystem').addEventListener('change', function () {
    if (token !== null && !fleet.hidden) load();
  });
})();
</script></body></html>
"""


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
    KCACHE.clear()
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
            if method == "GET" and path == "/dashboard":
                data = DASHBOARD.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy",
                                 "default-src 'none'; connect-src 'self'; script-src 'unsafe-inline'; "
                                 "style-src 'unsafe-inline'")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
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
                KCACHE.clear()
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
