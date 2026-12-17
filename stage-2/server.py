"""Exposure service, stage 2. Python 3.12 standard library only.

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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

PKG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
EXPORT_FORMAT_1 = "exposure-export-1"
EXPORT_FORMAT = "exposure-export-2"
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


def strip_ecosystem(obj):
    """A stage-1 response as the stage-1 service wrote it: no `ecosystem` fields."""
    if isinstance(obj, dict):
        return {k: strip_ecosystem(v) for k, v in obj.items() if k != "ecosystem"}
    if isinstance(obj, list):
        return [strip_ecosystem(v) for v in obj]
    return obj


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
        self.yanked = set()        # ((eco, pkg), version key)
        self.advs = {}             # advisory_id -> dict
        self.adv_by_pkg = {}       # (eco, pkg) -> list of advisory ids
        self.open = {}             # (dep, adv) -> {"version", "opened_day", "fix_by"}
        self.dep_open = {}         # dep -> set(adv)
        self.plans = {}            # day -> plan dict
        self.max_day = 0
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
            dep_recs[did] = {
                "team_id": d["team_id"],
                "criticality": need_int(d["criticality"], 1, 5, "criticality"),
                "windows": need_windows(d["windows"]),
                "packages": {},     # (eco, pkg) -> (text as scanned, key)
                "last_scan_day": None,
                "freezes": [],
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
        if doc["format"] not in (EXPORT_FORMAT, EXPORT_FORMAT_1) or type(doc["log"]) is not list:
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
        if type(entry) is not dict or set(entry) != {"m", "p", "a", "i", "b", "v"}:
            raise bad("invalid log entry")
        if type(entry["b"]) is not str or entry["v"] not in (1, 2):
            raise bad("invalid log entry")
        raw = entry["b"].encode("latin-1")
        _s, _t, journal = self.handle(entry["m"], entry["p"], entry["a"], entry["i"], raw,
                                      origin=entry["v"])
        if journal is None:
            raise bad("log entry did not replay")

    # ------------------------------------------------------------ request dispatch

    def handle(self, method, target, auth, idem_key, raw, origin=2):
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
            try:
                day = validated["day"]
                if day < self.max_day:
                    raise ApiError(409, "stale_time", "day is older than the latest day")
                status, result = getattr(self, "post_" + name)(caller, ids, validated)
                self.max_day = max(self.max_day, day)
            except ApiError as e:
                status, result = e.status, {"error": {"code": e.code, "message": e.message}}
            if origin == 1:
                result = strip_ecosystem(result)
            text = canon(result)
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

    def dep_view(self, did):
        d = self.deps[did]
        return {"deployment_id": did, "team_id": d["team_id"],
                "criticality": d["criticality"], "windows": list(d["windows"]),
                "packages": [{"ecosystem": e, "package": p, "version": d["packages"][(e, p)][0]}
                             for e, p in sorted(d["packages"])],
                "last_scan_day": d["last_scan_day"]}

    def adv_view(self, aid):
        a = self.advs[aid]
        return {"advisory_id": aid, "ecosystem": a["ecosystem"], "package": a["package"],
                "ranges": a["ranges_json"],
                "severity": a["severity"], "likelihood": a["likelihood"],
                "published_day": a["published_day"], "exploited_day": a["exploited_day"]}

    def exp_view(self, key):
        did, aid = key
        e = self.open[key]
        a = self.advs[aid]
        return {"deployment_id": did, "advisory_id": aid, "ecosystem": a["ecosystem"],
                "package": a["package"],
                "version": e["version"], "opened_day": e["opened_day"], "fix_by": e["fix_by"],
                "exploited": a["exploited_day"] is not None,
                "overdue": self.max_day > e["fix_by"]}

    def weight(self, key, day):
        did, aid = key
        e = self.open[key]
        a = self.advs[aid]
        w = self.deps[did]["criticality"] * a["severity"]
        if a["exploited_day"] is not None and a["exploited_day"] <= day:
            w *= 10
        if day > e["fix_by"]:
            w *= 5
        return w

    # ------------------------------------------------------------ GET handlers

    def get_advisory(self, caller, ids, query):
        if ids[0] not in self.advs:
            raise not_found("unknown advisory")
        return {"advisory": self.adv_view(ids[0])}

    def get_deployment(self, caller, ids, query):
        self._visible_dep(caller, ids[0])
        return {"deployment": self.dep_view(ids[0])}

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
        if only is not None:
            keys = [(only, a) for a in self.dep_open.get(only, ())]
        elif caller.startswith("team:"):
            tid = caller[5:]
            keys = [k for k in self.open if self.deps[k[0]]["team_id"] == tid]
        else:
            keys = list(self.open)
        if eco is not None:
            keys = [k for k in keys if self.advs[k[1]]["ecosystem"] == eco]
        keys.sort()
        start = bisect.bisect_right(keys, after) if after is not None else 0
        page = keys[start:start + limit]
        return {"exposures": [self.exp_view(k) for k in page],
                "has_more": start + limit < len(keys)}

    def get_summary(self, caller, ids, query):
        d = self.max_day
        overdue = exploited = risk = 0
        for key, e in self.open.items():
            if d > e["fix_by"]:
                overdue += 1
            if self.advs[key[1]]["exploited_day"] is not None:
                exploited += 1
            risk += self.weight(key, d)
        return {"day": d, "open_exposures": len(self.open), "overdue": overdue,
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

    def validate_releases(self, b):
        need_obj(b, ["package", "version", "day"], ["ecosystem"])
        eco = need_eco(b)
        need_pkg(b["package"])
        key = parse_version(eco, b["version"])
        need_int(b["day"], 0, name="day")
        return dict(b, _pk=(eco, b["package"]), _key=key)

    validate_yanks = validate_releases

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
        bisect.insort(self.rel_keys.setdefault(pk, []), key)
        return 201, {"release": {"ecosystem": pk[0], "package": pk[1],
                                 "version": b["version"], "day": b["day"]}}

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
                self.open[(did, aid)] = {"version": run[0], "opened_day": b["day"],
                                         "fix_by": fix_by_for(b["day"], a["severity"])}
                self.dep_open.setdefault(did, set()).add(aid)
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
        d["packages"] = dict(packages)
        d["last_scan_day"] = b["day"]
        holds = {}
        for pk, (text, key) in packages.items():
            for aid in self.adv_by_pkg.get(pk, ()):
                if in_ranges(key, self.advs[aid]["ranges"]):
                    holds[aid] = text
        current = self.dep_open.setdefault(did, set())
        for aid in list(current):
            if aid not in holds:
                current.discard(aid)
                del self.open[(did, aid)]
        for aid, text in holds.items():
            if aid in current:
                self.open[(did, aid)]["version"] = text
            else:
                current.add(aid)
                self.open[(did, aid)] = {
                    "version": text, "opened_day": b["day"],
                    "fix_by": fix_by_for(b["day"], self.advs[aid]["severity"])}
        return 200, {"deployment": self.dep_view(did)}

    def post_changes(self, caller, ids, b):
        d = self.deps[ids[0]]
        if "criticality" in b:
            d["criticality"] = b["criticality"]
        if "windows" in b:
            d["windows"] = list(b["windows"])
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
        cands = []
        for key in self.open:
            did, aid = key
            d = self.deps[did]
            if day % 7 not in d["windows"]:
                continue
            if any(f <= day <= u for f, u in d["freezes"]):
                continue
            a = self.advs[aid]
            pk = (a["ecosystem"], a["package"])
            run = d["packages"].get(pk)
            if run is None:
                continue
            cands.append((-self.weight(key, day), did, aid, pk, run[1]))
        cands.sort(key=lambda c: (c[0], c[1], c[2]))
        upgrades = []
        taken = set()
        groups = set()
        used = 0
        for _w, did, aid, pk, cur in cands:
            if used >= slots and not groups:
                break
            if (did, pk) in taken:
                continue
            ranges = self.advs[aid]["ranges"]
            keys = self.rel_keys.get(pk, [])
            chosen = None
            for vk in keys[bisect.bisect_right(keys, cur):]:
                if (pk, vk) in self.yanked or in_ranges(vk, ranges):
                    continue
                if (pk, vk) in groups or used < slots:
                    chosen = vk
                    break
            if chosen is None:
                continue
            taken.add((did, pk))
            if (pk, chosen) not in groups:
                used += 1
                if pk[0] != "plain":
                    groups.add((pk, chosen))
            upgrades.append({"deployment_id": did, "ecosystem": pk[0], "package": pk[1],
                             "version": self.rel_text[pk][chosen]})
        plan = {"day": day, "slots": slots, "upgrades": upgrades}
        self.plans[day] = plan
        return 201, {"plan": plan}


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
