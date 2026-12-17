"""Exposure service, stage 3. Python 3.12 standard library only.

State lives in memory. Every request that changes state or whose response is kept for
retries is appended to a journal (flush + fsync) before the response is sent, and the
journal is replayed on start, so every response sent stays true after a hard kill.
"""
import bisect
import hashlib
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

PKG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
EXPORT_FORMAT_1 = "exposure-export-1"
EXPORT_FORMAT_2 = "exposure-export-2"
EXPORT_FORMAT = "exposure-export-3"
PLAN_BUDGET_S = 0.5
ECOSYSTEMS = ("plain", "wren", "heron", "crane")


class ApiError(Exception):
    def __init__(self, status, code, message=""):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message or code


def bad(message="invalid request"):
    return ApiError(422, "validation_failed", message)


def not_found(message="not found"):
    return ApiError(404, "not_found", message)


# ---------------------------------------------------------------- versions

N = r"(?:0|[1-9][0-9]{0,8})"
PLAIN_RE = re.compile(rf"({N})\.({N})\.({N})")
WREN_ID = r"[0-9A-Za-z-]+"
WREN_RE = re.compile(rf"({N})\.({N})\.({N})(?:-({WREN_ID}(?:\.{WREN_ID})*))?"
                     rf"(?:\+({WREN_ID}(?:\.{WREN_ID})*))?")
HERON_RE = re.compile(rf"(?:({N})!)?({N}(?:\.{N}){{0,4}})(?:(a|b|rc)({N})|\.(post|dev)({N}))?")
CRANE_RE = re.compile(rf"(?:({N}):)?([0-9][0-9A-Za-z.+~]*)(?:-([0-9A-Za-z.+~]+))?")
HERON_RANK = {"dev": 0, "a": 1, "b": 2, "rc": 3, None: 4, "post": 5}
RUN_RE = re.compile(r"([^0-9]*)([0-9]*)")


def _crane_char(c):
    if c == "~":
        return 0
    if c == ".":
        return 300
    if c == "+":
        return 301
    return 2 + ord(c)  # letters, ordered as strings


def _crane_part(text):
    """Flat key: per run pair, the non-digit chars, a 1 for the end of the run, the number;
    the part ends with a 1, which sorts after '~' and before any other character."""
    out = []
    pos = 0
    while pos < len(text):
        m = RUN_RE.match(text, pos)
        nd, dg = m.group(1), m.group(2)
        out.extend(_crane_char(c) for c in nd)
        out.append(1)
        out.append(int(dg) if dg else 0)
        pos = m.end()
    out.append(1)
    return tuple(out)


def parse_version(eco, v):
    """Returns the comparison key of version text v in ecosystem eco, or raises 422."""
    if type(v) is not str or len(v) > 64:
        raise bad("invalid version")
    if eco == "plain":
        m = PLAIN_RE.fullmatch(v)
        if not m:
            raise bad("invalid version")
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    if eco == "wren":
        m = WREN_RE.fullmatch(v)
        if not m:
            raise bad("invalid version")
        core = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if m.group(4) is None:
            return core + ((1,),)
        ids = []
        for ident in m.group(4).split("."):
            if ident.isdigit():
                if not re.fullmatch(N, ident):
                    raise bad("invalid version")
                ids.append((1, int(ident)))
            else:
                ids.append((0, ident))
        return core + ((0, tuple(ids)),)
    if eco == "heron":
        m = HERON_RE.fullmatch(v)
        if not m:
            raise bad("invalid version")
        epoch = int(m.group(1)) if m.group(1) else 0
        rel = [int(x) for x in m.group(2).split(".")]
        while rel and rel[-1] == 0:
            rel.pop()
        kind = m.group(3) or m.group(5)
        num = m.group(4) or m.group(6)
        return (epoch, tuple(rel), HERON_RANK[kind], int(num) if num else 0)
    if eco == "crane":
        m = CRANE_RE.fullmatch(v)
        if not m or re.search(r"[0-9]{10}", v):
            raise bad("invalid version")
        epoch = int(m.group(1)) if m.group(1) else 0
        return (epoch, _crane_part(m.group(2)), _crane_part(m.group(3) or "0"))
    raise bad("invalid ecosystem")


# ---------------------------------------------------------------- validation helpers

def need_obj(obj, required, optional=()):
    if type(obj) is not dict:
        raise bad("expected an object")
    allowed = set(required) | set(optional)
    for k in obj:
        if k not in allowed:
            raise bad(f"unknown field {k}")
    for k in required:
        if k not in obj:
            raise bad(f"missing field {k}")
    return obj


def need_int(v, lo=None, hi=None, name="value"):
    if type(v) is not int:
        raise bad(f"{name} must be an integer")
    if lo is not None and v < lo:
        raise bad(f"{name} out of range")
    if hi is not None and v > hi:
        raise bad(f"{name} out of range")
    return v


def need_str(v, name="value"):
    if type(v) is not str or v == "":
        raise bad(f"{name} must be a non-empty string")
    return v


def need_id(v, name="id"):
    if type(v) is not str or not ID_RE.fullmatch(v):
        raise bad(f"invalid {name}")
    return v


def need_pkg(v):
    if type(v) is not str or not PKG_RE.fullmatch(v):
        raise bad("invalid package")
    return v


def need_eco(obj):
    eco = obj.get("ecosystem", "plain")
    if type(eco) is not str or eco not in ECOSYSTEMS:
        raise bad("invalid ecosystem")
    return eco


def need_windows(v):
    if type(v) is not list or not v:
        raise bad("windows must be a non-empty list")
    seen = set()
    for w in v:
        need_int(w, 0, 6, "window")
        if w in seen:
            raise bad("windows must be distinct")
        seen.add(w)
    return list(v)


def in_ranges(vk, ranges):
    for intro, fixed in ranges:
        if (intro is None or vk >= intro) and (fixed is None or vk < fixed):
            return True
    return False


def fix_by_for(opened, severity):
    if severity >= 90:
        return opened + 7
    if severity >= 70:
        return opened + 30
    if severity >= 40:
        return opened + 90
    return opened + 180


def canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def strip_fields(obj, names):
    """A response as an earlier stage wrote it: without the fields it did not have."""
    if isinstance(obj, dict):
        return {k: strip_fields(v, names) for k, v in obj.items() if k not in names}
    if isinstance(obj, list):
        return [strip_fields(v, names) for v in obj]
    return obj


LEGACY_STRIP = {1: ("ecosystem", "requires"), 2: ("requires",)}


# ---------------------------------------------------------------- the service state

class Service:
    def __init__(self):
        self.reset_body = None
        self.log = []          # journalled request entries since the last reset
        self._clear()

    def _clear(self):
        self.teams = {}            # team_id -> True
        self.tokens = {}           # token -> caller ("feed", "scanner", "ops", "team:<id>")
        self.holder = {}           # caller -> token
        self.used_tokens = set()
        self.deps = {}             # deployment_id -> dict
        self.rel_keys = {}         # (eco, pkg) -> sorted list of version keys
        self.rel_text = {}         # (eco, pkg) -> {version key: text as released}
        self.rel_req = {}          # (eco, pkg) -> {version key: [(name, (intro, fixed))]}
        self.yanked = set()        # ((eco, pkg), version key)
        self.advs = {}             # advisory_id -> dict
        self.adv_by_pkg = {}       # (eco, pkg) -> list of advisory ids
        self.open = {}             # (dep, adv) -> exposure record (also in self.records)
        self.records = []          # every exposure ever opened, for as_of
        self.dep_open = {}         # dep -> set(adv)
        self.plans = {}            # day -> plan dict
        self.max_day = 0
        self.floor = 0             # lowest as_of after an import of an earlier stage's export
        self.idem = {}             # (caller, key) -> (path, body canon, status, body text)

    # ------------------------------------------------------------ reset / import

    def apply_reset(self, body):
        need_obj(body, ["teams", "deployments", "feed_token", "scanner_token", "ops_token"])
        teams = body["teams"]
        deps = body["deployments"]
        if type(teams) is not list or type(deps) is not list:
            raise bad("teams and deployments must be lists")
        tokens = {}
        team_ids = set()
        for t in teams:
            need_obj(t, ["team_id", "token"])
            tid = need_id(t["team_id"], "team_id")
            tok = need_str(t["token"], "token")
            if tid in team_ids or tok in tokens:
                raise bad("duplicate team or token")
            team_ids.add(tid)
            tokens[tok] = "team:" + tid
        for role in ("feed", "scanner", "ops"):
            tok = need_str(body[role + "_token"], role + "_token")
            if tok in tokens:
                raise bad("duplicate token")
            tokens[tok] = role
        dep_recs = {}
        for d in deps:
            need_obj(d, ["deployment_id", "team_id", "criticality", "windows"])
            did = need_id(d["deployment_id"], "deployment_id")
            if did in dep_recs:
                raise bad("duplicate deployment")
            if type(d["team_id"]) is not str or d["team_id"] not in team_ids:
                raise bad("unknown team")
            crit = need_int(d["criticality"], 1, 5, "criticality")
            windows = need_windows(d["windows"])
            dep_recs[did] = {
                "team_id": d["team_id"],
                "criticality": crit,
                "windows": windows,
                "packages": {},     # (eco, pkg) -> (text as scanned, key)
                "last_scan_day": None,
                "freezes": [],
                "scans": [],        # [(day, packages)] in request order
                "hist": [(-1, crit, list(windows))],  # [(day, criticality, windows)]
            }
        self._clear()
        self.teams = {t: True for t in team_ids}
        self.tokens = tokens
        self.holder = {c: tok for tok, c in tokens.items()}
        self.used_tokens = set(tokens)
        self.deps = dep_recs
        self.reset_body = body
        self.log = []

    def export_doc(self):
        payload = {"reset": self.reset_body, "log": self.log}
        return {"format": EXPORT_FORMAT, "reset": self.reset_body, "log": self.log,
                "sha256": hashlib.sha256(canon(payload).encode()).hexdigest()}

    @staticmethod
    def from_doc(doc):
        """Builds a fresh service from an export document (stage 1 or 2), or raises 422."""
        if type(doc) is not dict or set(doc) != {"format", "reset", "log", "sha256"}:
            raise bad("not an export document")
        if (doc["format"] not in (EXPORT_FORMAT, EXPORT_FORMAT_2, EXPORT_FORMAT_1)
                or type(doc["log"]) is not list):
            raise bad("not an export document")
        payload = {"reset": doc["reset"], "log": doc["log"]}
        if hashlib.sha256(canon(payload).encode()).hexdigest() != doc["sha256"]:
            raise bad("export document does not match its checksum")
        stage1 = doc["format"] == EXPORT_FORMAT_1
        svc = Service()
        try:
            if doc["reset"] is not None:
                svc.apply_reset(doc["reset"])
            for entry in doc["log"]:
                if stage1:
                    if type(entry) is not dict or set(entry) != {"m", "p", "a", "i", "b"}:
                        raise bad("invalid log entry")
                    entry = dict(entry, v=1)
                svc.replay(entry)
        except ApiError:
            raise
        except Exception:
            raise bad("invalid export document")
        return svc

    def replay(self, entry):
        """Replays one logged request. Entries of earlier stages are recomputed; a stage-3
        entry carries its response, which a plan (bounded by wall-clock time) reuses."""
        if type(entry) is not dict:
            raise bad("invalid log entry")
        keys = set(entry)
        if keys == {"m", "p", "a", "i", "b", "v"} and entry["v"] in (1, 2):
            forced = None
        elif keys == {"m", "p", "a", "i", "b", "v", "r"} and entry["v"] == 3:
            r = entry["r"]
            if (type(r) is not list or len(r) != 2 or type(r[0]) is not int
                    or type(r[1]) is not str):
                raise bad("invalid log entry")
            forced = (r[0], r[1])
        else:
            raise bad("invalid log entry")
        if type(entry["b"]) is not str:
            raise bad("invalid log entry")
        raw = entry["b"].encode("latin-1")
        _s, _t, journal = self.handle(entry["m"], entry["p"], entry["a"], entry["i"], raw,
                                      origin=entry["v"], forced=forced)
        if journal is None:
            raise bad("log entry did not replay")
        if entry["v"] < 3:
            self.floor = max(self.floor, self.max_day)

    # ------------------------------------------------------------ request dispatch

    def handle(self, method, target, auth, idem_key, raw, origin=3, forced=None):
        """Returns (status, body text or None, journal entry or None)."""
        try:
            parts = urlsplit(target)
            path = parts.path
            segs = [unquote(s) for s in path.split("/")[1:]]
            if method == "GET" and segs == ["health"]:
                return 200, canon({"status": "ok"}), None
            if segs and segs[0] == "_test":
                return self._test_endpoint(method, segs, raw)
            route = self._route(method, segs)
            if route is None:
                raise not_found("no such endpoint")
            name, roles, ids = route
            caller = self._auth(auth)
            kind = caller.split(":", 1)[0]
            if kind not in roles:
                raise ApiError(403, "forbidden", "caller may not make this call")
            if method == "GET":
                result = getattr(self, "get_" + name)(caller, ids, parts.query)
                return 200, canon(result), None
            # Idempotent POST
            self._check_path_ids(name, ids)
            body = self._parse_body(raw)
            validated = getattr(self, "validate_" + name)(body)
            if type(idem_key) is not str or not (1 <= len(idem_key) <= 200):
                raise bad("missing or invalid Idempotency-Key")
            scope = (caller, idem_key)
            body_c = canon(body)
            prev = self.idem.get(scope)
            if prev is not None:
                if prev[0] == path and prev[1] == body_c:
                    return prev[2], prev[3], None
                raise ApiError(409, "idempotency_key_reuse", "key used for another request")
            journal = {"m": method, "p": target, "a": auth, "i": idem_key,
                       "b": raw.decode("latin-1"), "v": origin}
            day = validated["day"]
            if name == "plans" and forced is not None:
                # A logged stage-3 plan: its search was bounded by wall-clock time, so the
                # logged answer is the plan, not a recomputation.
                status, text = forced
                if status == 201:
                    self.plans[day] = json.loads(text)["plan"]
                    self.max_day = max(self.max_day, day)
            else:
                try:
                    if day < self.max_day:
                        raise ApiError(409, "stale_time", "day is older than the latest day")
                    validated["_budget"] = origin == 3
                    status, result = getattr(self, "post_" + name)(caller, ids, validated)
                    self.max_day = max(self.max_day, day)
                except ApiError as e:
                    status, result = e.status, {"error": {"code": e.code,
                                                          "message": e.message}}
                if origin in LEGACY_STRIP:
                    result = strip_fields(result, LEGACY_STRIP[origin])
                text = canon(result)
            journal["r"] = [status, text]
            if origin < 3:
                del journal["r"]
            self.idem[scope] = (path, body_c, status, text)
            self.log.append(journal)
            return status, text, journal
        except ApiError as e:
            return e.status, canon({"error": {"code": e.code, "message": e.message}}), None

    def _test_endpoint(self, method, segs, raw):
        if method == "POST" and segs == ["_test", "reset"]:
            body = self._parse_body(raw)
            self.apply_reset(body)
            return 204, None, {"reset": True}
        if method == "GET" and segs == ["_test", "export"]:
            return 200, canon(self.export_doc()), None
        if method == "POST" and segs == ["_test", "import"]:
            doc = self._parse_body(raw)
            svc = Service.from_doc(doc)
            self.__dict__.update(svc.__dict__)
            return 204, None, {"import": True}
        raise not_found("no such endpoint")

    @staticmethod
    def _parse_body(raw):
        try:
            return json.loads(raw.decode("utf-8") if raw else "")
        except Exception:
            raise bad("malformed JSON body")

    def _auth(self, auth):
        if type(auth) is not str:
            raise ApiError(401, "unauthenticated", "missing token")
        scheme, _, tok = auth.partition(" ")
        if scheme.lower() != "bearer" or not tok:
            raise ApiError(401, "unauthenticated", "missing token")
        caller = self.tokens.get(tok.strip())
        if caller is None:
            raise ApiError(401, "unauthenticated", "unknown token")
        return caller

    @staticmethod
    def _route(method, segs):
        n = len(segs)
        if method == "POST":
            if segs == ["tokens"]:
                return "tokens", ("ops",), ()
            if segs == ["releases"]:
                return "releases", ("feed",), ()
            if segs == ["yanks"]:
                return "yanks", ("feed",), ()
            if segs == ["advisories"]:
                return "advisories", ("feed",), ()
            if n == 3 and segs[0] == "advisories" and segs[2] == "exploited":
                return "exploited", ("feed",), (segs[1],)
            if n == 3 and segs[0] == "deployments" and segs[2] == "scans":
                return "scans", ("scanner",), (segs[1],)
            if n == 3 and segs[0] == "deployments" and segs[2] == "changes":
                return "changes", ("ops",), (segs[1],)
            if segs == ["freezes"]:
                return "freezes", ("team", "ops"), ()
            if segs == ["plans"]:
                return "plans", ("ops",), ()
        elif method == "GET":
            if n == 2 and segs[0] == "advisories":
                return "advisory", ("ops",), (segs[1],)
            if n == 2 and segs[0] == "deployments":
                return "deployment", ("team", "ops"), (segs[1],)
            if segs == ["exposures"]:
                return "exposures", ("team", "ops"), ()
            if segs == ["summary"]:
                return "summary", ("ops",), ()
        return None

    def _check_path_ids(self, name, ids):
        if name == "exploited":
            if ids[0] not in self.advs:
                raise not_found("unknown advisory")
        elif name in ("scans", "changes"):
            if ids[0] not in self.deps:
                raise not_found("unknown deployment")

    def _visible_dep(self, caller, did):
        d = self.deps.get(did)
        if d is None or (caller.startswith("team:") and d["team_id"] != caller[5:]):
            raise not_found("unknown deployment")
        return d

    # ------------------------------------------------------------ views

    def dep_at(self, did, day):
        """(criticality, windows, packages, last_scan_day) at the end of `day`."""
        d = self.deps[did]
        if day is None:
            return d["criticality"], d["windows"], d["packages"], d["last_scan_day"]
        crit, windows = d["hist"][0][1], d["hist"][0][2]
        for hday, c, w in d["hist"]:
            if hday > day:
                break
            crit, windows = c, w
        packages, last = {}, None
        for sday, pk in d["scans"]:
            if sday > day:
                break
            packages, last = pk, sday
        return crit, windows, packages, last

    def dep_view(self, did, day=None):
        d = self.deps[did]
        crit, windows, packages, last = self.dep_at(did, day)
        return {"deployment_id": did, "team_id": d["team_id"],
                "criticality": crit, "windows": list(windows),
                "packages": [{"ecosystem": e, "package": p, "version": packages[(e, p)][0]}
                             for e, p in sorted(packages)],
                "last_scan_day": last}

    def via_map(self, packages):
        """For each package run, the sorted names of the top-level packages reaching it."""
        edges = {}
        indeg = {pk: 0 for pk in packages}
        for pk, (_text, key) in packages.items():
            outs = []
            for qname, _rng in self.rel_req.get(pk, {}).get(key, ()):
                q = (pk[0], qname)
                if q in packages and q != pk:
                    outs.append(q)
                    indeg[q] += 1
            edges[pk] = outs
        via = {pk: set() for pk in packages}
        for top in packages:
            if indeg[top]:
                continue
            seen = {top}
            stack = [top]
            while stack:
                cur = stack.pop()
                via[cur].add(top[1])
                for q in edges[cur]:
                    if q not in seen:
                        seen.add(q)
                        stack.append(q)
        return {pk: sorted(v) for pk, v in via.items()}

    def adv_view(self, aid):
        a = self.advs[aid]
        return {"advisory_id": aid, "ecosystem": a["ecosystem"], "package": a["package"],
                "ranges": a["ranges_json"],
                "severity": a["severity"], "likelihood": a["likelihood"],
                "published_day": a["published_day"], "exploited_day": a["exploited_day"]}

    @staticmethod
    def version_at(rec, day):
        if day is None:
            return rec["versions"][-1][1]
        text = rec["versions"][0][1]
        for vday, vtext in rec["versions"]:
            if vday > day:
                break
            text = vtext
        return text

    def open_at(self, day):
        """{(dep, adv): record} open at the end of `day` (None: now)."""
        if day is None:
            return self.open
        out = {}
        for rec in self.records:
            if rec["opened_day"] <= day and (rec["closed_day"] is None
                                             or rec["closed_day"] > day):
                out[(rec["dep"], rec["adv"])] = rec
        return out

    def exp_view(self, rec, day, via):
        a = self.advs[rec["adv"]]
        d = self.max_day if day is None else day
        exploited = a["exploited_day"] is not None and (day is None or a["exploited_day"] <= day)
        return {"deployment_id": rec["dep"], "advisory_id": rec["adv"],
                "ecosystem": a["ecosystem"], "package": a["package"],
                "version": self.version_at(rec, day), "via": via,
                "opened_day": rec["opened_day"], "fix_by": rec["fix_by"],
                "exploited": exploited, "overdue": d > rec["fix_by"]}

    def weight_rec(self, rec, day, crit):
        a = self.advs[rec["adv"]]
        w = crit * a["severity"]
        if a["exploited_day"] is not None and a["exploited_day"] <= day:
            w *= 10
        if day > rec["fix_by"]:
            w *= 5
        return w

    def weight(self, key, day):
        return self.weight_rec(self.open[key], day, self.deps[key[0]]["criticality"])

    def parse_as_of(self, q):
        if "as_of" not in q:
            return None
        v = q["as_of"]
        if not re.fullmatch(r"[0-9]{1,12}", v):
            raise bad("invalid as_of")
        day = int(v)
        if day > self.max_day or day < self.floor:
            raise bad("as_of out of range")
        return day

    # ------------------------------------------------------------ GET handlers

    def get_advisory(self, caller, ids, query):
        if ids[0] not in self.advs:
            raise not_found("unknown advisory")
        return {"advisory": self.adv_view(ids[0])}

    def get_deployment(self, caller, ids, query):
        self._visible_dep(caller, ids[0])
        q = {k: v[0] for k, v in parse_qs(query, keep_blank_values=True).items()}
        day = self.parse_as_of(q)
        return {"deployment": self.dep_view(ids[0], day)}

    def get_exposures(self, caller, ids, query):
        q = {k: v[0] for k, v in parse_qs(query, keep_blank_values=True).items()}
        only = q.get("deployment_id")
        if only is not None:
            self._visible_dep(caller, only)
        limit = 100
        if "limit" in q:
            if not re.fullmatch(r"[0-9]{1,6}", q["limit"]):
                raise bad("invalid limit")
            limit = int(q["limit"])
            if not 1 <= limit <= 500:
                raise bad("invalid limit")
        after = None
        if "after" in q:
            a_dep, sep, a_adv = q["after"].partition("/")
            if not sep or not ID_RE.fullmatch(a_dep) or not ID_RE.fullmatch(a_adv):
                raise bad("invalid after")
            after = (a_dep, a_adv)
        eco = q.get("ecosystem")
        if eco is not None and eco not in ECOSYSTEMS:
            raise bad("invalid ecosystem")
        day = self.parse_as_of(q)
        opened = self.open_at(day)
        if only is not None:
            keys = [k for k in opened if k[0] == only]
        elif caller.startswith("team:"):
            tid = caller[5:]
            keys = [k for k in opened if self.deps[k[0]]["team_id"] == tid]
        else:
            keys = list(opened)
        if eco is not None:
            keys = [k for k in keys if self.advs[k[1]]["ecosystem"] == eco]
        keys.sort()
        start = bisect.bisect_right(keys, after) if after is not None else 0
        page = keys[start:start + limit]
        vias = {}
        out = []
        for k in page:
            if k[0] not in vias:
                vias[k[0]] = self.via_map(self.dep_at(k[0], day)[2])
            a = self.advs[k[1]]
            via = vias[k[0]].get((a["ecosystem"], a["package"]), [])
            out.append(self.exp_view(opened[k], day, via))
        return {"exposures": out, "has_more": start + limit < len(keys)}

    def get_summary(self, caller, ids, query):
        q = {k: v[0] for k, v in parse_qs(query, keep_blank_values=True).items()}
        day = self.parse_as_of(q)
        d = self.max_day if day is None else day
        opened = self.open_at(day)
        overdue = exploited = risk = 0
        crits = {}
        for key, rec in opened.items():
            if d > rec["fix_by"]:
                overdue += 1
            ex = self.advs[key[1]]["exploited_day"]
            if ex is not None and ex <= d:
                exploited += 1
            if key[0] not in crits:
                crits[key[0]] = self.dep_at(key[0], day)[0]
            risk += self.weight_rec(rec, d, crits[key[0]])
        return {"day": d, "open_exposures": len(opened), "overdue": overdue,
                "exploited_open": exploited, "risk": risk}

    # ------------------------------------------------------------ POST validation

    def validate_tokens(self, b):
        need_obj(b, ["token", "day"], ["role", "team_id"])
        if ("role" in b) == ("team_id" in b):
            raise bad("name exactly one of role and team_id")
        if "role" in b and b["role"] not in ("feed", "scanner"):
            raise bad("role must be feed or scanner")
        if "team_id" in b:
            need_id(b["team_id"], "team_id")
        need_str(b["token"], "token")
        need_int(b["day"], 0, name="day")
        return b

    def validate_yanks(self, b):
        need_obj(b, ["package", "version", "day"], ["ecosystem"])
        eco = need_eco(b)
        need_pkg(b["package"])
        key = parse_version(eco, b["version"])
        need_int(b["day"], 0, name="day")
        return dict(b, _pk=(eco, b["package"]), _key=key)

    def validate_releases(self, b):
        need_obj(b, ["package", "version", "day"], ["ecosystem", "requires"])
        eco = need_eco(b)
        need_pkg(b["package"])
        key = parse_version(eco, b["version"])
        need_int(b["day"], 0, name="day")
        reqs = b.get("requires", [])
        if type(reqs) is not list or len(reqs) > 10:
            raise bad("requires must be a list of up to 10 requirements")
        parsed, names = [], set()
        for r in reqs:
            need_obj(r, ["package", "range"])
            name = need_pkg(r["package"])
            if name == b["package"] or name in names:
                raise bad("a requirement names its own package or repeats one")
            names.add(name)
            rng = need_obj(r["range"], ["introduced", "fixed"])
            intro = None if rng["introduced"] is None else parse_version(eco, rng["introduced"])
            fixed = None if rng["fixed"] is None else parse_version(eco, rng["fixed"])
            if intro is not None and fixed is not None and not intro < fixed:
                raise bad("introduced must be older than fixed")
            parsed.append((name, (intro, fixed)))
        return dict(b, _pk=(eco, b["package"]), _key=key, _reqs=parsed,
                    _reqs_json=[{"package": r["package"],
                                 "range": {"introduced": r["range"]["introduced"],
                                           "fixed": r["range"]["fixed"]}} for r in reqs])

    def validate_advisories(self, b):
        need_obj(b, ["advisory_id", "package", "ranges", "severity", "likelihood", "day"],
                 ["ecosystem"])
        eco = need_eco(b)
        need_id(b["advisory_id"], "advisory_id")
        need_pkg(b["package"])
        rs = b["ranges"]
        if type(rs) is not list or not 1 <= len(rs) <= 10:
            raise bad("ranges must hold 1 to 10 ranges")
        parsed = []
        for r in rs:
            need_obj(r, ["introduced", "fixed"])
            intro = None if r["introduced"] is None else parse_version(eco, r["introduced"])
            fixed = None if r["fixed"] is None else parse_version(eco, r["fixed"])
            if intro is not None and fixed is not None and not intro < fixed:
                raise bad("introduced must be older than fixed")
            parsed.append((intro, fixed))
        need_int(b["severity"], 0, 100, "severity")
        need_int(b["likelihood"], 0, 1000, "likelihood")
        need_int(b["day"], 0, name="day")
        return dict(b, _eco=eco, _ranges=parsed)

    def validate_exploited(self, b):
        need_obj(b, ["day"])
        need_int(b["day"], 0, name="day")
        return b

    def validate_scans(self, b):
        need_obj(b, ["day", "packages"])
        need_int(b["day"], 0, name="day")
        if type(b["packages"]) is not list:
            raise bad("packages must be a list")
        seen = {}
        for p in b["packages"]:
            need_obj(p, ["package", "version"], ["ecosystem"])
            eco = need_eco(p)
            need_pkg(p["package"])
            key = parse_version(eco, p["version"])
            pk = (eco, p["package"])
            if pk in seen:
                raise bad("package listed twice")
            seen[pk] = (p["version"], key)
        return dict(b, _packages=seen)

    def validate_changes(self, b):
        need_obj(b, ["day"], ["criticality", "windows"])
        need_int(b["day"], 0, name="day")
        if "criticality" not in b and "windows" not in b:
            raise bad("a change needs criticality or windows")
        if "criticality" in b:
            need_int(b["criticality"], 1, 5, "criticality")
        if "windows" in b:
            need_windows(b["windows"])
        return b

    def validate_freezes(self, b):
        need_obj(b, ["deployment_id", "from", "until", "day"])
        need_id(b["deployment_id"], "deployment_id")
        need_int(b["day"], 0, name="day")
        need_int(b["from"], b["day"], name="from")
        need_int(b["until"], b["from"], name="until")
        return b

    def validate_plans(self, b):
        need_obj(b, ["day", "slots"])
        need_int(b["day"], 0, name="day")
        need_int(b["slots"], 0, 1000, "slots")
        return b

    # ------------------------------------------------------------ POST state changes

    def post_tokens(self, caller, ids, b):
        if "team_id" in b:
            if b["team_id"] not in self.teams:
                raise not_found("unknown team")
            target = "team:" + b["team_id"]
            out = {"team_id": b["team_id"], "day": b["day"]}
        else:
            target = b["role"]
            out = {"role": b["role"], "day": b["day"]}
        tok = b["token"]
        if tok in self.used_tokens:
            raise ApiError(409, "token_taken", "token already held")
        old = self.holder.get(target)
        if old is not None:
            self.tokens.pop(old, None)
        self.tokens[tok] = target
        self.holder[target] = tok
        self.used_tokens.add(tok)
        return 200, {"token": out}

    def post_releases(self, caller, ids, b):
        pk, key = b["_pk"], b["_key"]
        texts = self.rel_text.setdefault(pk, {})
        if key in texts:
            raise ApiError(409, "already_released", "release exists")
        texts[key] = b["version"]
        self.rel_req.setdefault(pk, {})[key] = b["_reqs"]
        bisect.insort(self.rel_keys.setdefault(pk, []), key)
        return 201, {"release": {"ecosystem": pk[0], "package": pk[1],
                                 "version": b["version"], "day": b["day"],
                                 "requires": b["_reqs_json"]}}

    def _open_exposure(self, did, aid, text, day):
        rec = {"dep": did, "adv": aid, "opened_day": day, "closed_day": None,
               "fix_by": fix_by_for(day, self.advs[aid]["severity"]),
               "versions": [(day, text)]}
        self.open[(did, aid)] = rec
        self.records.append(rec)
        self.dep_open.setdefault(did, set()).add(aid)

    def post_yanks(self, caller, ids, b):
        pk, key = b["_pk"], b["_key"]
        text = self.rel_text.get(pk, {}).get(key)
        if text is None:
            raise ApiError(409, "unknown_release", "release not published")
        if (pk, key) in self.yanked:
            raise ApiError(409, "already_yanked", "release already yanked")
        self.yanked.add((pk, key))
        return 200, {"yank": {"ecosystem": pk[0], "package": pk[1],
                              "version": text, "day": b["day"]}}

    def post_advisories(self, caller, ids, b):
        aid = b["advisory_id"]
        if aid in self.advs:
            raise ApiError(409, "already_exists", "advisory exists")
        pk = (b["_eco"], b["package"])
        a = {"ecosystem": pk[0], "package": pk[1], "ranges": b["_ranges"],
             "ranges_json": [{"introduced": r["introduced"], "fixed": r["fixed"]}
                             for r in b["ranges"]],
             "severity": b["severity"], "likelihood": b["likelihood"],
             "published_day": b["day"], "exploited_day": None}
        self.advs[aid] = a
        self.adv_by_pkg.setdefault(pk, []).append(aid)
        for did, d in self.deps.items():
            run = d["packages"].get(pk)
            if run is not None and in_ranges(run[1], a["ranges"]):
                self._open_exposure(did, aid, run[0], b["day"])
        return 201, {"advisory": self.adv_view(aid)}

    def post_exploited(self, caller, ids, b):
        a = self.advs[ids[0]]
        if a["exploited_day"] is not None:
            raise ApiError(409, "already_exploited", "advisory already flagged")
        a["exploited_day"] = b["day"]
        return 200, {"advisory": self.adv_view(ids[0])}

    def post_scans(self, caller, ids, b):
        did = ids[0]
        packages = b["_packages"]
        for pk, (_text, key) in packages.items():
            if key not in self.rel_text.get(pk, {}):
                raise ApiError(409, "unknown_release", "release not published")
        d = self.deps[did]
        day = b["day"]
        d["packages"] = dict(packages)
        d["last_scan_day"] = day
        d["scans"].append((day, d["packages"]))
        holds = {}
        for pk, (text, key) in packages.items():
            for aid in self.adv_by_pkg.get(pk, ()):
                if in_ranges(key, self.advs[aid]["ranges"]):
                    holds[aid] = text
        current = self.dep_open.setdefault(did, set())
        for aid in list(current):
            if aid not in holds:
                current.discard(aid)
                self.open.pop((did, aid))["closed_day"] = day
        for aid, text in holds.items():
            if aid in current:
                self.open[(did, aid)]["versions"].append((day, text))
            else:
                self._open_exposure(did, aid, text, day)
        return 200, {"deployment": self.dep_view(did)}

    def post_changes(self, caller, ids, b):
        d = self.deps[ids[0]]
        if "criticality" in b:
            d["criticality"] = b["criticality"]
        if "windows" in b:
            d["windows"] = list(b["windows"])
        d["hist"].append((b["day"], d["criticality"], list(d["windows"])))
        return 200, {"deployment": self.dep_view(ids[0])}

    def post_freezes(self, caller, ids, b):
        self._visible_dep(caller, b["deployment_id"])
        self.deps[b["deployment_id"]]["freezes"].append((b["from"], b["until"]))
        return 201, {"freeze": {"deployment_id": b["deployment_id"], "from": b["from"],
                                "until": b["until"], "day": b["day"]}}

    def post_plans(self, caller, ids, b):
        day, slots = b["day"], b["slots"]
        if day in self.plans:
            raise ApiError(409, "already_planned", "day already has a plan")
        planner = Planner(self, day, slots,
                          time.monotonic() + PLAN_BUDGET_S if b.get("_budget") else None)
        plan = {"day": day, "slots": slots, "upgrades": planner.run()}
        self.plans[day] = plan
        return 201, {"plan": plan}


class Planner:
    """The stage-3 starting policy: walk the ranked exposures adding single upgrades that
    rule 3 allows; when a walk adds nothing, add the smallest rule-3 set of one deployment's
    upgrades that closes the first exposure some set can close. The set search stops at the
    deadline (wall clock) and the plan so far is returned."""

    def __init__(self, svc, day, slots, deadline):
        self.svc = svc
        self.day = day
        self.slots = slots
        self.deadline = deadline
        self.planned = {}      # did -> {pk: version key}
        self.groups = set()    # (pk, version key) of non-plain upgrades in the plan
        self.used = 0
        self.upgrades = []
        self.cand_cache = {}   # (did, pk) -> candidate version keys

    def late(self):
        return self.deadline is not None and time.monotonic() > self.deadline

    def run(self):
        svc, day = self.svc, self.day
        cands = []
        for key in svc.open:
            did, aid = key
            d = svc.deps[did]
            if day % 7 not in d["windows"]:
                continue
            if any(f <= day <= u for f, u in d["freezes"]):
                continue
            a = svc.advs[aid]
            pk = (a["ecosystem"], a["package"])
            if pk not in d["packages"]:
                continue
            if not any(not in_ranges(v, a["ranges"]) for v in self.candidates(did, pk)):
                continue
            cands.append((-svc.weight(key, day), did, aid, pk))
        cands.sort()
        walk_fail = {}
        set_fail = {}
        while True:
            added = False
            for _w, did, aid, pk in cands:
                base = self.planned.get(did, {})
                if pk in base:
                    continue
                sig = (len(base), self.used, len(self.groups))
                if walk_fail.get((did, aid)) == sig:
                    continue
                ranges = svc.advs[aid]["ranges"]
                found = None
                for vk in self.candidates(did, pk):
                    if in_ranges(vk, ranges) or self.used + self.cost(pk, vk) > self.slots:
                        continue
                    if self.violation(did, base, {pk: vk}) is None:
                        found = vk
                        break
                if found is None:
                    walk_fail[(did, aid)] = sig
                else:
                    self.add(did, {pk: found})
                    added = True
            if added:
                continue
            if self.late():
                break
            for _w, did, aid, pk in cands:
                base = self.planned.get(did, {})
                if pk in base:
                    continue
                sig = (len(base), self.used, len(self.groups))
                if set_fail.get((did, aid)) == sig:
                    continue
                found = self.find_set(did, aid, pk)
                if found:
                    self.add(did, found)
                    added = True
                    break
                if self.late():
                    break
                set_fail[(did, aid)] = sig
            if not added:
                break
        return self.upgrades

    def candidates(self, did, pk):
        """Released, unyanked versions newer than the one run whose requirements all name
        packages the deployment runs, oldest first."""
        ck = (did, pk)
        got = self.cand_cache.get(ck)
        if got is None:
            svc = self.svc
            running = svc.deps[did]["packages"]
            cur = running[pk][1]
            keys = svc.rel_keys.get(pk, [])
            reqs = svc.rel_req.get(pk, {})
            got = []
            for vk in keys[bisect.bisect_right(keys, cur):]:
                if (pk, vk) in svc.yanked:
                    continue
                if any((pk[0], name) not in running for name, _r in reqs.get(vk, ())):
                    continue
                got.append(vk)
            self.cand_cache[ck] = got
        return got

    def cost(self, pk, vk):
        return 0 if (pk, vk) in self.groups else 1

    def add(self, did, assign):
        base = self.planned.setdefault(did, {})
        for pk, vk in assign.items():
            base[pk] = vk
            if (pk, vk) not in self.groups:
                self.used += 1
                if pk[0] != "plain":
                    self.groups.add((pk, vk))
            self.upgrades.append({"deployment_id": did, "ecosystem": pk[0], "package": pk[1],
                                  "version": self.svc.rel_text[pk][vk]})

    def violation(self, did, base, new):
        """None when rule 3 holds for the deployment's upgrades base + new carried out
        together; else (package that would have to change, test for its new version)."""
        svc = self.svc
        running = svc.deps[did]["packages"]

        def post(p):
            if p in new:
                return new[p]
            if p in base:
                return base[p]
            return running[p][1]

        for assign in (new, base):
            for p, vk in assign.items():
                for name, rng in svc.rel_req.get(p, {}).get(vk, ()):
                    q = (p[0], name)
                    if q not in running:
                        return (None, None)
                    if not in_ranges(post(q), (rng,)):
                        return (q, lambda v, rng=rng: in_ranges(v, (rng,)))
        for r in running:
            for name, rng in svc.rel_req.get(r, {}).get(post(r), ()):
                q = (r[0], name)
                if (q in new or q in base) and not in_ranges(post(q), (rng,)):
                    target = post(q)

                    def accepts(v, r=r, name=name, target=target):
                        return all(in_ranges(target, (rg,))
                                   for n2, rg in svc.rel_req.get(r, {}).get(v, ())
                                   if n2 == name)
                    return (r, accepts)
        return None

    def find_set(self, did, aid, pk):
        base = self.planned.get(did, {})
        ranges = self.svc.advs[aid]["ranges"]
        closing = [v for v in self.candidates(did, pk) if not in_ranges(v, ranges)]
        if not closing:
            return None
        limit = len(self.svc.deps[did]["packages"]) - len(base)
        for k in range(1, limit + 1):
            for vk in closing:
                c = self.cost(pk, vk)
                if self.used + c > self.slots:
                    continue
                got = self.search(did, base, {pk: vk}, c, k)
                if got:
                    return got
                if self.late():
                    return None
        return None

    def search(self, did, base, assign, cost, k):
        v = self.violation(did, base, assign)
        if v is None:
            return assign
        if len(assign) >= k or self.late():
            return None
        y, test = v
        if y is None or y in assign or y in base:
            return None
        for vy in self.candidates(did, y):
            if not test(vy):
                continue
            cy = self.cost(y, vy)
            if self.used + cost + cy > self.slots:
                continue
            nxt = dict(assign)
            nxt[y] = vy
            got = self.search(did, base, nxt, cost + cy, k)
            if got:
                return got
        return None


# ---------------------------------------------------------------- dashboard

DASHBOARD = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Exposure dashboard</title>
<style>
body{font-family:system-ui,sans-serif;margin:1.5rem;color:#222}
.hidden{display:none}
#err{color:#b00020;margin:.5rem 0}
table{border-collapse:collapse;margin-top:1rem}
td,th{border:1px solid #ccc;padding:.25rem .5rem;text-align:left}
.cards span{display:inline-block;margin-right:1.5rem}
</style></head><body>
<h1>Exposure dashboard</h1>
<div>
<label>Ops token <input data-testid="dashboard-token" id="tok" type="password"></label>
<button data-testid="dashboard-open" id="open">Open</button>
<button data-testid="dashboard-refresh" id="refresh">Refresh</button>
<label>Ecosystem <select data-testid="exposures-ecosystem" id="eco">
<option value="">every ecosystem</option><option value="plain">plain</option>
<option value="wren">wren</option><option value="heron">heron</option>
<option value="crane">crane</option></select></label>
</div>
<div data-testid="dashboard-error" id="err" class="hidden"></div>
<div id="fleet" class="hidden">
<div class="cards">
<span>Day <b data-testid="summary-day" id="s-day"></b></span>
<span>Open exposures <b data-testid="summary-open-exposures" id="s-open"></b></span>
<span>Overdue <b data-testid="summary-overdue" id="s-overdue"></b></span>
<span>Exploited open <b data-testid="summary-exploited-open" id="s-expl"></b></span>
<span>Risk <b data-testid="summary-risk" id="s-risk"></b></span>
</div>
<table><thead><tr><th>Deployment</th><th>Advisory</th><th>Package</th><th>Version</th>
<th>Fix by</th><th>State</th></tr></thead>
<tbody data-testid="exposures" id="rows"></tbody></table>
</div>
<script>
(function(){
var token = null;
function $(id){return document.getElementById(id);}
function showError(msg){
  $('fleet').classList.add('hidden');
  $('rows').textContent='';
  ['s-day','s-open','s-overdue','s-expl','s-risk'].forEach(function(i){$(i).textContent='';});
  var e=$('err'); e.textContent=msg; e.classList.remove('hidden');
}
function get(path){
  return fetch(path,{headers:{'Authorization':'Bearer '+token}}).then(function(r){
    if(!r.ok){var err=new Error('status '+r.status); err.status=r.status; throw err;}
    return r.json();
  });
}
function cell(tr,text,testid){
  var td=document.createElement('td'); td.textContent=text;
  if(testid){td.setAttribute('data-testid',testid);} tr.appendChild(td);
}
function load(){
  if(!token){showError('Enter the ops token.'); return Promise.resolve();}
  var eco=$('eco').value;
  var q='/exposures?limit=50'+(eco?'&ecosystem='+encodeURIComponent(eco):'');
  return Promise.all([get('/summary'),get(q)]).then(function(res){
    var s=res[0], list=res[1].exposures;
    $('s-day').textContent=String(s.day);
    $('s-open').textContent=String(s.open_exposures);
    $('s-overdue').textContent=String(s.overdue);
    $('s-expl').textContent=String(s.exploited_open);
    $('s-risk').textContent=String(s.risk);
    var body=$('rows'); body.textContent='';
    list.forEach(function(x){
      var id='exposure-'+x.deployment_id+'/'+x.advisory_id;
      var tr=document.createElement('tr'); tr.setAttribute('data-testid',id);
      cell(tr,x.deployment_id); cell(tr,x.advisory_id);
      cell(tr,x.ecosystem+' '+x.package,id+'-package');
      cell(tr,x.version,id+'-version');
      cell(tr,String(x.fix_by),id+'-due');
      cell(tr,x.exploited?'exploited':(x.overdue?'overdue':'open'),id+'-state');
      body.appendChild(tr);
    });
    $('err').classList.add('hidden'); $('err').textContent='';
    $('fleet').classList.remove('hidden');
  }).catch(function(e){
    if(e.status===401||e.status===403){showError('That token is not the ops token.');}
    else{showError('Could not read the fleet: '+e.message);}
  });
}
$('open').addEventListener('click',function(){token=$('tok').value; load();});
$('refresh').addEventListener('click',function(){if(token===null){token=$('tok').value;} load();});
$('eco').addEventListener('change',function(){if(token!==null){load();}});
})();
</script>
</body></html>
"""


# ---------------------------------------------------------------- journal

class Journal:
    def __init__(self, directory):
        os.makedirs(directory, exist_ok=True)
        self.path = os.path.join(directory, "journal.jsonl")
        self.dir = directory
        self.fh = None

    def load(self, svc):
        if os.path.exists(self.path):
            with open(self.path, "r", encoding="utf-8") as fh:
                lines = fh.read().split("\n")
            for line in lines:
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    break  # torn last write: its response was never sent
                if rec.get("k") == "base":
                    svc.__dict__.update(Service().__dict__)
                    if rec["reset"] is not None:
                        svc.apply_reset(rec["reset"])
                else:
                    svc.replay(rec["e"])
            self.rewrite(svc)
        self.fh = open(self.path, "a", encoding="utf-8")

    def rewrite(self, svc):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"k": "base", "reset": svc.reset_body}) + "\n")
            for e in svc.log:
                fh.write(json.dumps({"k": "req", "e": e}) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        if self.fh is not None:
            self.fh.close()
        os.replace(tmp, self.path)
        try:
            dfd = os.open(self.dir, os.O_RDONLY)
            os.fsync(dfd)
            os.close(dfd)
        except OSError:
            pass
        self.fh = open(self.path, "a", encoding="utf-8")

    def append(self, entry):
        self.fh.write(json.dumps({"k": "req", "e": entry}) + "\n")
        self.fh.flush()
        os.fsync(self.fh.fileno())


SERVICE = Service()
JOURNAL = Journal(os.environ.get("DATA_DIR", "/data"))
LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, status, data, ctype):
        self.send_response(status)
        if ctype:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _serve(self, method):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        if method == "GET" and urlsplit(self.path).path == "/dashboard":
            self._send(200, DASHBOARD.encode("utf-8"), "text/html; charset=utf-8")
            return
        try:
            with LOCK:
                status, text, journal = SERVICE.handle(
                    method, self.path, self.headers.get("Authorization"),
                    self.headers.get("Idempotency-Key"), raw)
                if journal is not None:
                    if "reset" in journal or "import" in journal:
                        JOURNAL.rewrite(SERVICE)
                    else:
                        JOURNAL.append(journal)
        except Exception as exc:  # never leave a request unanswered
            status = 500
            text = canon({"error": {"code": "internal", "message": str(exc)}})
        self._send(status, b"" if text is None else text.encode("utf-8"),
                   None if text is None else "application/json")

    def do_GET(self):
        self._serve("GET")

    def do_POST(self):
        self._serve("POST")

    def do_PUT(self):
        self._serve("PUT")

    def do_DELETE(self):
        self._serve("DELETE")

    def do_PATCH(self):
        self._serve("PATCH")


def main():
    JOURNAL.load(SERVICE)
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    server.request_queue_size = 128
    server.serve_forever()


if __name__ == "__main__":
    main()
