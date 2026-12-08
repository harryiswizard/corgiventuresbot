"""Atlas -> Twenty backup sync for Corgi Ventures London deals, read from the Atlas MCP.

Atlas's own CRM sync (atlas-cbl-twenty-crm) is the primary. This is the backup:
it never makes a second deal for a quote, it only moves stages forward, and it
fills blank deal fields (owner, Partner, Partner contact, payment plan/method,
dates, policy, fees ...) from Atlas. It does not overwrite a value someone set.

Runs on GitHub Actions (atlas-sync.yml) in a loop, one tick a minute.
The repo is public: log lines carry counts and quote numbers only, never names
or money. State (fingerprints, grace timers) is in state/atlas_sync.json, kept
in the Actions cache.

Env: ATLAS_OAUTH (the bot's Atlas MCP sign-in, read-only scopes; renewed
itself and carried in state/atlas_oauth.json), TWENTY_TOKEN,
TWENTY_BASE, TWENTY_TEAM_ID, RUN_SECONDS (0 = one tick), TICK_SECONDS,
DRY_RUN=1 (plan only, no Twenty writes), VERBOSE=1 (local only: names in log).
"""
import datetime as dt
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.parse
import urllib.request

MCP_URL = os.environ.get("ATLAS_MCP_URL", "https://v2.api.corgi.insure/api/mcp")
ROOT_PARTNER = "d74fa0fe-935f-4c4a-b47a-59e625cb3806"  # "Corgi Ventures MGA": every London partner sits under it
LONDON_TEAM_ATLAS = "e9d82b01-33b5-4fdf-8d11-b151819b5456"
TB = os.environ.get("TWENTY_BASE", "https://corgi-ventures.crm.corgiinsure.com").rstrip("/") + "/rest/"
TEAM = os.environ.get("TWENTY_TEAM_ID", "7f2f3692-04aa-4eec-8d16-7cce0ff6cbf2")
DRY = os.environ.get("DRY_RUN") == "1"
VERBOSE = os.environ.get("VERBOSE") == "1"
STATE_FILE = os.environ.get("ATLAS_SYNC_STATE", "state/atlas_sync.json")
GRACE_MIN = float(os.environ.get("CREATE_GRACE_MINUTES", "0"))  # 0 = create at once; Atlas's own sync updates our deal, never dupes it
MAX_PER_TICK = int(os.environ.get("MAX_PER_TICK", "25"))
BUDGET = float(os.environ.get("TICK_BUDGET", "55"))  # seconds of work per tick
WORKERS = int(os.environ.get("WORKERS", "4"))
ATLAS_LINK = "https://atlas.corgi.insure/quotes/"

RANK = {"QUOTE_RECEIVED": 1, "QUOTED": 2, "CLOSED_WON": 3}
STAGE_OF = {"needs_review": "QUOTE_RECEIVED", "submitted": "QUOTE_RECEIVED", "under_review": "QUOTE_RECEIVED",
            "quoted": "QUOTED", "purchased": "CLOSED_WON"}
PLAN = {"annual": ("PAID_IN_FULL", "ANNUAL"), "pay_in_full": ("PAID_IN_FULL", "ANNUAL"),
        "25-down-10-monthly": ("DOWN_25_PLUS_10", "MONTHLY"),
        "20-down-10-monthly": ("DOWN_25_PLUS_10", "MONTHLY"),  # Harry: 20% down goes in as 25% down
        "monthly": ("MONTHLY_12", "MONTHLY"), "quarterly": ("QUARTERLY", None), "semi_annual": ("SEMI_ANNUAL", None)}
COVER = [  # Atlas line slug fragment -> Twenty coveragesRequested option
    ("general-liability", "GL"), ("cgl", "GL"), ("commercial-property", "COMMERCIAL_PROPERTY"),
    ("business-owners", "BOP"), ("businessowners", "BOP"), ("sports-club-bop", "BOP"), ("umbrella", "UMBRELLA"),
    ("liquor", "LIQUOR_LIABILITY"), ("inland-marine", "INLAND_MARINE"), ("contractors-equipment", "INLAND_MARINE"),
    ("installation-floater", "INLAND_MARINE"), ("builders-risk", "BUILDERS_RISK"), ("cyber", "CYBER"),
    ("directors-and-officers", "D_O"), ("errors-and-omissions", "E_O"), ("professional-liability", "E_O"),
    ("employment-practices", "EPLI"), ("products-liability", "PRODUCT_LIABILITY"), ("short-term-rental", "SHORT_TERM_RENTAL"),
    ("landlord-rental-dwelling", "LANDLORDS_INSURANCE_DP3"), ("community-association", "HOA_COA"), ("crime", "CRIME_FIDELITY"),
    ("hired-and-non-owned-auto", "COMMERCIAL_AUTO"), ("commercial-auto", "COMMERCIAL_AUTO"), ("medical-professional", "MEDICAL_MALPRACTICE"),
    ("med-malpractice", "MEDICAL_MALPRACTICE"),
    ("earthquake", "COMMERCIAL_PROPERTY"), ("owners-interest", "GL"),
    ("cannabis", "GL"), ("workers-comp", "WORKERS_COMPENSATION"), ("pollution", "POLLUTION_ENVIRONMENTAL"),
    ("cargo", "MOTOR_TRUCK_CARGO"), ("garage", "GARAGEKEEPERS"), ("business-income", "BUSINESS_INCOME"),
]
STATES = set("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split())
# Atlas partner name -> its Partner's name in Twenty, where the two differ
PARTNER_ALIAS = {
    "inszone insurance services": "Inszone Insurance Services (HQ)",
    "concise insurance marketing": "Concise Insurance",
}
GENERIC = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "aol.com", "icloud.com", "msn.com", "live.com",
           "comcast.net", "att.net", "sbcglobal.net", "me.com", "protonmail.com", "ymail.com"}
STAFF = ("corgi.com", "trycorgi.com", "corgi.insure", "insurecorgi.tech", "corgi.team", "beagleforpm.com")
try:
    _BL = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "blocklist_hashes.json")))
except (OSError, ValueError):
    _BL = {"names": [], "domains": []}
_BLN, _BLD = set(_BL["names"]), set(_BL["domains"])


def host(u):
    u = re.sub(r"^https?://", "", (u or "").lower().strip())
    return re.sub(r"^www\.", "", u).split("/")[0]


def blocked(name=None, domain=None):
    """Harry's never-push list (hashed copy of ~/twenty-blocklist)."""
    import hashlib
    h = lambda x: hashlib.sha256(x.encode()).hexdigest()
    if name:
        n = name.lower().replace("&", " and ")
        n = re.sub(r"[^a-z0-9 ]", " ", n)
        n = re.sub(r"\b(inc|llc|co|corp|ltd|the|dba)\b", " ", n)
        if h(re.sub(r"\s+", " ", n).strip()) in _BLN:
            return True
    if domain:
        d = re.sub(r"^www\.", "", re.sub(r"^https?://", "", domain.lower().strip())).split("/")[0]
        if h(d) in _BLD:
            return True
    return False


ALIAS = {"allie karen": "allie k", "ned frost": "edward frost", "matthew": "matthew bebb"}


def alert(text):
    """DM Harry on Telegram (once per run per text) when the sync needs a person."""
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("ALERT_CHAT_ID")
    if not tok or not chat or text in _alerted:
        return
    _alerted.add(text)
    try:
        urllib.request.urlopen(urllib.request.Request(
            "https://api.telegram.org/bot%s/sendMessage" % tok,
            data=urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()), timeout=20)
    except Exception:
        pass


_alerted = set()


def log(*a):
    print(dt.datetime.utcnow().strftime("%H:%M:%S"), *a, flush=True)


def now():
    return dt.datetime.now(dt.timezone.utc)


def et_day():
    return (now() - dt.timedelta(hours=5)).strftime("%Y-%m-%d")


def money(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return {"amountMicros": int(round(v * 1e6)), "currencyCode": "USD"} if v > 0 else None


def blank(v):
    if v in (None, "", [], {}):
        return True
    if isinstance(v, dict):
        if "amountMicros" in v:
            return not v.get("amountMicros")
        if "primaryEmail" in v:
            return not v.get("primaryEmail")
        if "primaryLinkUrl" in v:
            return not v.get("primaryLinkUrl")
        return not any(v.values())
    return False


norm = lambda s: re.sub(r"[^a-z0-9]", "", re.sub(r"\b(llc|inc|corp|ltd|co|the|lp|incorporated|llp|dba)\b", "", (s or "").lower()))


# ---------------------------------------------------------------- Atlas MCP sign-in
AS = "https://v2.api.corgi.insure"
OAUTH_STATE = os.path.join(os.path.dirname(STATE_FILE) or ".", "atlas_oauth.json")
OAUTH_LOCAL = os.path.expanduser("~/.atlas_mcp_oauth.json")


class Login:
    """The bot's own Atlas MCP sign-in (OAuth, read-only scopes), renewed with the
    refresh token. The newest token set is written to the state dir straight away,
    so a rotated refresh token survives into the next run via the Actions cache."""

    def __init__(self):
        cands = []
        for src in (OAUTH_STATE, OAUTH_LOCAL):
            if os.path.exists(src):
                try:
                    cands.append(json.load(open(src)))
                except ValueError:
                    pass
        if os.environ.get("ATLAS_OAUTH"):
            cands.append(json.loads(os.environ["ATLAS_OAUTH"]))
        if not cands:
            sys.exit("no Atlas sign-in (ATLAS_OAUTH)")
        self.t = max(cands, key=lambda c: c.get("obtained_at", 0))
        self.t.setdefault("obtained_at", 0)

    def save(self):
        for p in (OAUTH_STATE,) + ((OAUTH_LOCAL,) if os.path.exists(OAUTH_LOCAL) else ()):
            os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
            fd = os.open(p + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.write(fd, json.dumps(self.t).encode())
            os.close(fd)
            os.replace(p + ".tmp", p)

    def refresh(self):
        body = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": self.t["refresh_token"],
                                       "client_id": self.t["client_id"], "resource": AS + "/api/mcp"}).encode()
        for i in range(5):
            try:
                req = urllib.request.Request(AS + "/oauth/token", data=body,
                                             headers={"Content-Type": "application/x-www-form-urlencoded"})
                new = json.load(urllib.request.urlopen(req, timeout=60))
                break
            except urllib.error.HTTPError as e:
                if e.code >= 500 or e.code == 429:
                    time.sleep(10 * (i + 1))
                    continue
                alert("Atlas → Twenty backup sync: Atlas refused the bot's sign-in (%s). "
                      "It needs signing in again in Claude Code." % e.code)
                raise SystemExit("Atlas sign-in refresh refused (%s): sign the bot in again" % e.code)
            except (urllib.error.URLError, TimeoutError, OSError):
                time.sleep(10 * (i + 1))
        else:
            raise RuntimeError("Atlas sign-in refresh: no answer")
        new.setdefault("refresh_token", self.t["refresh_token"])
        new["client_id"] = self.t["client_id"]
        new["obtained_at"] = time.time()
        self.t = new
        self.save()

    lock = threading.Lock()

    def token(self, force=False):
        with self.lock:
            exp = self.t.get("obtained_at", 0) + float(self.t.get("expires_in") or 0) - 300
            if force or time.time() > exp:
                self.refresh()
            return self.t["access_token"]


# ---------------------------------------------------------------- Atlas MCP
class MCP:
    def __init__(self, login):
        self.login, self.sid, self.n = login, None, 0

    def _post(self, msg):
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             "Authorization": "Bearer " + self.login.token(), "MCP-Protocol-Version": "2025-06-18"}
        if self.sid:
            h["Mcp-Session-Id"] = self.sid
        req = urllib.request.Request(MCP_URL, data=json.dumps(msg).encode(), headers=h, method="POST")
        with urllib.request.urlopen(req, timeout=90) as r:
            sid = r.headers.get("Mcp-Session-Id")
            if sid:
                self.sid = sid
            body = r.read().decode()
            if "event-stream" in (r.headers.get("Content-Type") or ""):
                out = None
                for line in body.splitlines():
                    if line.startswith("data:"):
                        j = json.loads(line[5:].strip())
                        if j.get("id") == msg.get("id"):
                            out = j
                return out
            return json.loads(body) if body.strip() else None

    def init(self):
        self.sid = None
        self.n += 1
        self._post({"jsonrpc": "2.0", "id": self.n, "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                               "clientInfo": {"name": "corgiventures-atlas-sync", "version": "1"}}})
        try:
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except urllib.error.HTTPError as e:
            if e.code not in (202, 204):
                raise

    def call(self, tool, **args):
        for attempt in range(6):
            if not self.sid:
                self.init()
            self.n += 1
            try:
                j = self._post({"jsonrpc": "2.0", "id": self.n, "method": "tools/call",
                                "params": {"name": tool, "arguments": args}})
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt < 2:  # access token expired early
                    self.login.token(force=True)
                    self.sid = None
                    continue
                if e.code in (400, 404) and self.sid:  # session expired
                    self.sid = None
                    continue
                if e.code in (429, 500, 502, 503, 504):
                    ra = e.headers.get("Retry-After")
                    time.sleep(min(60, float(ra)) if ra and ra.replace(".", "").isdigit() else 5 * (attempt + 1))
                    continue
                raise RuntimeError("Atlas %s HTTP %s" % (tool, e.code))
            except (urllib.error.URLError, TimeoutError, OSError):
                time.sleep(5 * (attempt + 1))
                continue
            if j is None:
                raise RuntimeError("Atlas %s: empty reply" % tool)
            if "error" in j:
                raise RuntimeError("Atlas %s: %s" % (tool, str(j["error"].get("message"))[:120]))
            res = j["result"]
            if res.get("isError"):
                txt = (res.get("structuredContent") or {}).get("error") or (res.get("content") or [{}])[0].get("text")
                raise LookupError("Atlas %s refused: %s" % (tool, str(txt)[:160]))
            if res.get("structuredContent") is not None:
                return res["structuredContent"]
            txt = "".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
            return json.loads(txt) if txt.strip() else {}
        raise RuntimeError("Atlas %s: gave up after retries" % tool)


# ---------------------------------------------------------------- Twenty
class Twenty:
    def __init__(self, token):
        self.t = token
        self.writes = 0

    def http(self, path, method="GET", body=None):
        for i in range(7):
            req = urllib.request.Request(TB + path, method=method,
                                         data=json.dumps(body).encode() if body is not None else None,
                                         headers={"Authorization": "Bearer " + self.t, "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    return json.loads(r.read().decode() or "{}")
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and i < 6:
                    time.sleep(5 * (i + 1))
                    continue
                raise RuntimeError("Twenty %s %s -> %s %s" % (method, path.split("?")[0], e.code, e.read().decode()[:200] if VERBOSE else ""))
            except (urllib.error.URLError, TimeoutError, OSError):
                if i < 6:
                    time.sleep(5 * (i + 1))
                    continue
                raise

    def find(self, obj, flt, limit=60):
        q = urllib.parse.urlencode({"limit": str(limit), "depth": "0", "filter": flt})
        return self.http(obj + "?" + q)["data"][obj]

    def all(self, obj, flt):
        out, cur = [], None
        while True:
            q = {"limit": "200", "depth": "0", "filter": flt}
            if cur:
                q["starting_after"] = cur
            r = self.http(obj + "?" + urllib.parse.urlencode(q))
            out += r["data"][obj]
            pi = r.get("pageInfo") or {}
            if not pi.get("hasNextPage"):
                return out
            cur = pi["endCursor"]

    def patch(self, oid, body):
        self.writes += 1
        if DRY:
            return
        self.http("opportunities/" + oid, "PATCH", body)

    def create(self, body):
        self.writes += 1
        if DRY:
            return {"id": "dry-run"}
        return self.http("opportunities", "POST", body)["data"]["createOpportunity"]


# ---------------------------------------------------------------- the sync
class Sync:
    def __init__(self, login, tw):
        self.login, self.tw = login, tw
        self.local = threading.local()
        self.slock = threading.Lock()
        # long-lived pools, so each thread keeps its MCP session between ticks
        self.lpool = ThreadPoolExecutor(6)
        self.wpool = ThreadPoolExecutor(WORKERS)
        self.fpool = ThreadPoolExecutor(4)  # fast lane's own list readers
        self.ilocks, self.ilocks_lock = {}, threading.Lock()
        self.st = {"fp": {}, "missing": {}, "uw": {}, "pay": {}, "cancel_done": [], "alerts": {}, "has_deal": {}, "review": {}}
        if os.path.exists(STATE_FILE):
            try:
                self.st.update(json.load(open(STATE_FILE)))
            except ValueError:
                pass
        self.partners, self.partner_at = {}, 0
        self.pdetail = {}
        self.members, self.firms_by_name, self.lookup_at = {}, {}, 0
        self.firms_by_id = {}
        self.no_create = False
        self.cancel_at = time.time() - 1500  # first cancellation pass ~5 min in
        self.skip = set(x for x in os.environ.get("SKIP_QUOTES", "").split() if x)

    @property
    def a(self):  # one MCP session per thread
        if not hasattr(self.local, "mcp"):
            self.local.mcp = MCP(self.login)
        return self.local.mcp

    def save(self):
        with self.slock:
            self._save()

    def _save(self):
        os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        json.dump(json.loads(json.dumps(self.st)), open(tmp, "w"))
        os.replace(tmp, STATE_FILE)

    # ---- reference data
    def refresh_refs(self):
        t = time.time()
        if t - self.partner_at > 1800 or not self.partners:
            ps, cur = {}, None
            while True:
                args = {"limit": 100}
                if cur:
                    args["cursor"] = cur
                r = self.a.call("partner_list", **args)
                for p in r.get("partners", []):
                    if (p.get("referring_team") or {}).get("id") == LONDON_TEAM_ATLAS or p["id"] == ROOT_PARTNER:
                        ps[p["id"]] = p
                cur = r.get("next_cursor")
                if not cur:
                    break
            self.partners, self.partner_at = ps, t
        if t - self.lookup_at > 1800 or not self.members:
            ms = self.tw.http("workspaceMembers?limit=200")["data"]["workspaceMembers"]
            self.members = {(m["name"]["firstName"] + " " + m["name"]["lastName"]).strip().lower(): m["id"] for m in ms}
            try:
                firms = self.tw.all("brokerFirms", "teamId[eq]:%s" % TEAM)
            except RuntimeError as e:
                # key without Partner read (2026-12-03 new key): keep filling every other field
                if " 403" not in str(e):
                    raise
                self.no_create = True  # can't see existing Partners: never create (would duplicate)
                if not getattr(self, "firm_alerted", False):
                    self.firm_alerted = True
                    log("Partners unreadable (403): syncing without Partner linking")
                    alert("Atlas → Twenty sync: the Twenty key can't read Partners (403). "
                          "Deals still sync, but Partner and Partner-Owner fill is off until the key's role gets Partners access.")
                firms = list(getattr(self, "firms_by_id", {}).values())
            by = {}
            for f in firms:
                by.setdefault(norm(f["name"]), []).append(f)
            self.firms_by_name, self.lookup_at = by, t
            self.firms_by_id = {f["id"]: f for f in firms}

    def partner_info(self, pid):
        d = self.pdetail.get(pid)
        if d and time.time() - d[0] < 86400:
            return d[1]
        try:
            info = self.a.call("partner_get", partner=pid)
        except LookupError:
            info = self.partners.get(pid) or {}
        self.pdetail[pid] = (time.time(), info)
        return info

    def member(self, name):
        n = (name or "").strip().lower()
        return self.members.get(n) or self.members.get(ALIAS.get(n, "\0"))

    def firm_for(self, pname, emails=(), create=False, owner=None, producer=None):
        """The London Partner for an Atlas partner. Exact name, then the same name
        give or take punctuation/LLC (several: the owned, oldest one), then the
        broker's email domain. With create, a broker missing from Twenty is added
        as a London Partner (never one on the never-push blocklist)."""
        pname = PARTNER_ALIAS.get(pname.strip().lower(), pname)
        exact = [f for f in self.firms_by_id.values() if (f.get("name") or "").strip().lower() == pname.strip().lower()]
        c = exact or self.firms_by_name.get(norm(pname)) or []
        if c:
            return sorted(c, key=lambda f: (not f.get("partnerOwnerId"), f.get("createdAt") or ""))[0]
        doms = [e.split("@")[-1].lower() for e in emails if e and "@" in e]
        doms = [d for d in dict.fromkeys(doms) if d not in GENERIC and not d.endswith(STAFF)]
        for d in doms:
            hit = [f for f in self.firms_by_id.values() if host((f.get("domainName") or {}).get("primaryLinkUrl")) == d]
            if hit:
                return sorted(hit, key=lambda f: (not f.get("partnerOwnerId"), f.get("createdAt") or ""))[0]
        if not create or self.no_create or blocked(pname, doms[0] if doms else None):
            return None
        body = {"name": pname.strip(), "teamId": TEAM}
        if owner:
            body["partnerOwnerId"] = owner
        if doms:
            body["domainName"] = {"primaryLinkUrl": "https://" + doms[0], "primaryLinkLabel": "", "secondaryLinks": []}
        if DRY:
            log("   would create Partner" + ((" " + pname) if VERBOSE else ""))
            return None
        body.pop("partnerOwnerId", None)  # Twenty refuses Partner Owner from this key (403)
        f = None
        for b in (body, {k: v for k, v in body.items() if k != "domainName"}):  # domain may be another team's
            try:
                f = self.tw.http("brokerFirms", "POST", b)["data"]["createBrokerFirm"]
                break
            except RuntimeError as e:
                if " 403" in str(e) or "PERMISSION" in str(e):
                    self.no_create = True
                    log("   Twenty refuses new Partners from this key; broker left unlinked")
                    return None
        if not f:
            return None
        self.firms_by_id[f["id"]] = f
        self.firms_by_name.setdefault(norm(f["name"]), []).append(f)
        log("   created Partner" + ((" " + pname) if VERBOSE else ""))
        if producer and producer.get("email"):
            self.new_contact(producer, f["id"], owner)
        return f

    def new_contact(self, producer, firm_id, owner):
        email = producer["email"].strip().lower()
        if self.broker_for(email, firm_id) or blocked(None, email.split("@")[-1]):
            return
        parts = (producer.get("name") or "").strip().split(" ", 1)
        body = {"teamId": TEAM, "brokerFirmId": firm_id, "emails": {"primaryEmail": email, "additionalEmails": []},
                "name": {"firstName": parts[0] if parts[0] else email.split("@")[0], "lastName": parts[1] if len(parts) > 1 else ""}}
        if owner:
            body["ownerId"] = owner
        if DRY:
            return
        try:
            self.tw.http("brokers", "POST", body)
            log("   created Partner contact")
        except RuntimeError:
            pass

    def broker_for(self, email, firm_id):
        if not email:
            return None
        try:
            got = self.tw.find("brokers", 'and(teamId[eq]:%s,emails.primaryEmail[ilike]:"%s")' % (TEAM, email.replace('"', "")), 5)
        except RuntimeError:
            return None
        if firm_id:
            got = [b for b in got if b.get("brokerFirmId") == firm_id] or got
        return got[0]["id"] if len(got) == 1 or (got and firm_id) else None

    # ---- Atlas reads
    def _list(self, pages, scoped=True, **args):
        """One Atlas quote list. Atlas answers "[timeout]" when a list is slow (it
        varies with load), so a failed list is logged and skipped for this tick."""
        out, cur = [], None
        for _ in range(pages):
            a = dict(args, partner_id=ROOT_PARTNER) if scoped else dict(args)
            if cur:
                a["cursor"] = cur
            try:
                r = self.a.call("quote_list", **a)
            except LookupError:
                self.slow.append(args.get("status") or "newest")
                break
            out += [q for q in r.get("quotes", []) if q.get("live_mode", True)
                    and (scoped or q.get("partner_id") in self.partners)]
            cur = r.get("next_cursor")
            if not cur:
                break
        return out

    def recent_quotes(self, deep=False):
        """Atlas's full 'quoted' list times out, so: bound quotes and quotes in
        review (both fast), the newest quotes, and every quote that has just left
        review, read one by one."""
        out = {}
        self.slow = []

        def newest_list():
            # the London-scoped newest list mostly times out; the whole book, London kept, doesn't
            got = self._list(1, scoped=False, limit=10)
            if deep:
                got += self._list(3, limit=10)
            return got
        ex = self.lpool
        f1 = ex.submit(self._list, 2 if deep else 1, status="purchased", limit=100 if deep else 50)
        f2 = ex.submit(self._list, 3 if deep else 1, status="needs_review", limit=100)
        f3 = ex.submit(newest_list)
        # London brokers not filed under the London parent in Atlas (e.g. Firebird): whole book, London kept
        f4 = ex.submit(self._list, 1, scoped=False, status="purchased", limit=50)
        f5 = ex.submit(self._list, 1, scoped=False, status="needs_review", limit=100)
        f6 = ex.submit(self._list, 3 if deep else 1, status="quoted", limit=100 if deep else 50)
        bought, rev, newest = f1.result(), f2.result(), f3.result()
        for q in f4.result():
            bought.append(q)
        extra_rev = f5.result()
        rev = rev + [q for q in extra_rev if q["quote_number"] not in {r["quote_number"] for r in rev}]
        for q in bought:
            out[q["quote_number"]] = q
        if "needs_review" in self.slow:
            rev = []  # don't treat every review quote as "left review"
        for q in rev:
            out[q["quote_number"]] = q
        for q in f6.result():
            out[q["quote_number"]] = q
        for q in newest:
            out.setdefault(q["quote_number"], q)
        now_rev = {q["quote_number"] for q in rev}
        oldest = min((q.get("created_at") or "" for q in rev), default="")
        left = [] if not rev else [qn for qn, c in self.st.get("review", {}).items() if qn not in now_rev and qn not in out and c >= oldest]
        for qn in left[:15]:
            try:
                out[qn] = self.a.call("quote_get", quote_number=qn)
            except LookupError:
                pass
        self.st["review"] = {**{qn: c for qn, c in self.st.get("review", {}).items() if qn not in left[:15] and c >= oldest},
                             **{q["quote_number"]: q.get("created_at") or "" for q in rev}}
        return out

    def checkout(self, qn):
        try:
            items = self.a.call("quote_checkout_sessions", quote_number=qn).get("items", [])
        except LookupError:
            return None
        live = [s for s in items if s.get("standing") in ("paid", "processing", "partial")]
        return live[0] if live else None

    # ---- Twenty lookups
    def deals_for(self, qn):
        live = self.tw.find("opportunities", 'and(teamId[eq]:%s,atlasQuoteNumbers[ilike]:"%%%s%%")' % (TEAM, qn), 10)
        dead = self.tw.find("opportunities", 'and(teamId[eq]:%s,atlasQuoteNumbers[ilike]:"%%%s%%",deletedAt[is]:NOT_NULL)' % (TEAM, qn), 5)
        rx = re.compile(r"\b%s\b" % qn)
        live = [o for o in live if rx.search(o.get("atlasQuoteNumbers") or "") and not o.get("deletedAt")]
        dead = [o for o in dead if rx.search(o.get("atlasQuoteNumbers") or "")]
        live.sort(key=lambda o: o.get("createdAt") or "")
        return live, dead

    def same_insured(self, name, firm_id):
        n = norm(name)
        if not n:
            return []
        frag = re.sub(r"[%\"]", "", (name or "").strip())[:40]
        got = self.tw.find("opportunities", 'and(teamId[eq]:%s,name[ilike]:"%%%s%%")' % (TEAM, frag), 20)
        return [o for o in got if norm(o.get("name")) == n and not o.get("deletedAt")
                and (not firm_id or not o.get("brokerFirmId") or o.get("brokerFirmId") == firm_id)]

    # ---- desired field values for one quote
    def desired(self, q, o):
        """What the deal should hold. o = the existing deal (None for a new one).
        Atlas is slow, so only the reads whose fields are still blank are made."""
        qn = q["quote_number"]
        B = (lambda *ks: True) if o is None else (lambda *ks: any(blank(o.get(k)) for k in ks))
        bound = q.get("status") == "purchased"
        pay = self.st["pay"].get(qn, {})
        need_qget = B("atlasProducerEmail", "brokerId") or (bound and B("policyNumber", "boundAt", "policyExpirationDate"))
        need_uw = not self.st["uw"].get(qn) and B("atlasRequestedEffectiveDate", "atlasFees", "atlasInsuredLegalName", "policyEffectiveDate")
        need_pol = bound and B("policyNumber", "boundAt", "policyExpirationDate", "atlasPolicyStatus")
        need_pay = bound and not pay.get("done") and (o is None or o.get("atlasPaymentPending") or
                                                      B("paymentMethod", "paymentPlan", "premiumCollected", "firstPaymentDate"))
        if bound and o is not None and not need_pay and not pay.get("done"):
            self.st["pay"].setdefault(qn, {})["done"] = True  # payment fields all set, nothing pending: stop re-checking every tick
        if (need_qget or need_pol) and "created_by" not in q:
            q = {**q, **self.a.call("quote_get", quote_number=qn)}
        d = {}
        pid = q.get("partner_id")
        ap = self.partners.get(pid) or {}
        need_firm = B("brokerFirmId")
        pinfo = self.partner_info(pid) if pid and B("brokerCommissionRate", "ownerId", "brokerFirmId", "brokerId") else {}
        pname = q.get("partner_name") or ap.get("name")
        atlas_owner = self.member(((ap.get("deal_owner") or pinfo.get("deal_owner") or {}) or {}).get("name")) \
            or self.member(((pinfo.get("invited_by") or {}) or {}).get("name"))
        cb0 = q.get("created_by") or {}
        firm = None
        if pname and need_firm:
            mails = [cb0.get("email") or ""] + [m.get("email") or "" for m in pinfo.get("members") or []]
            prod = cb0 if (cb0.get("email") or "").lower().split("@")[-1] not in GENERIC and \
                not (cb0.get("email") or "").lower().endswith(STAFF) else None
            # only real London brokers get a Partner made (not the house "Corgi Ventures MGA")
            real = pid != ROOT_PARTNER and (pid in self.partners or o is not None)  # o = a London deal already
            firm = self.firm_for(pname, mails, create=real, owner=atlas_owner, producer=prod) if real or pid != ROOT_PARTNER else None
        elif o is not None and o.get("brokerFirmId"):
            firm = self.firms_by_id.get(o["brokerFirmId"])
        if firm:
            d["brokerFirmId"] = firm["id"]
        owner = (firm or {}).get("partnerOwnerId") or atlas_owner
        if owner:
            d["ownerId"] = owner
        cb = q.get("created_by") or {}
        email = (cb.get("email") or "").strip().lower()
        if email and not email.split("@")[-1].endswith(STAFF):
            b = self.broker_for(email, (firm or {}).get("id"))
            if b:
                d["brokerId"] = b
            d["atlasProducerEmail"] = {"primaryEmail": email, "additionalEmails": []}
            if cb.get("name"):
                d["atlasProducerName"] = cb["name"]
        if pname:
            d["atlasPartnerName"] = pname
            d["dealSource"] = "AGENCY"
            d["atlasChannel"] = "PARTNER"
        if pinfo.get("commission_rate_percent") not in (None, ""):
            try:
                d["brokerCommissionRate"] = float(pinfo["commission_rate_percent"])
            except ValueError:
                pass
        d["pipeline"] = "ES_CARRIER"
        d["insuredName"] = q.get("insured_name")
        hs = (q.get("home_state") or "").upper()
        if hs in STATES:
            d["insuredState"] = hs
            d["atlasPrincipalState"] = hs
        if q.get("premium"):
            d["amount"] = money(q["premium"])
            d["atlasBasePremium"] = money(q["premium"])
        if q.get("quoted_at"):
            d["atlasQuotedAt"] = q["quoted_at"]
            d["enteredQuotedAt"] = q["quoted_at"]
        cov = []
        for slug in q.get("coverage_slugs") or []:
            hit = next((opt for frag, opt in COVER if frag in slug), None)
            if not hit:  # a line not mapped yet: never leave Coverages blank
                hit = "COMMERCIAL_PROPERTY" if "property" in slug else "GL"
                log("   unmapped Atlas line", slug, "->", hit)
            if hit not in cov:
                cov.append(hit)
        if cov:
            d["coveragesRequested"] = cov
        if q.get("coverage_slugs"):
            d["policyType"] = ", ".join(s.replace("es-", "").replace("-main", "").replace("-", " ").title() for s in q["coverage_slugs"])
        d["atlasQuoteLink"] = {"primaryLinkLabel": qn, "primaryLinkUrl": ATLAS_LINK + qn, "secondaryLinks": []}
        # underwriting file: requested effective date, agency fee, fees, legal name
        if need_uw and q.get("status") in ("quoted", "purchased", "needs_review"):
            self.st["uw"][qn] = 1
            try:
                uw = self.a.call("quote_underwriting_get", quote_number=qn)
                effs = sorted(str(l.get("answers", {}).get("effective_date"))[:10] for l in uw.get("lines", [])
                              if (l.get("answers") or {}).get("effective_date"))
                if effs:
                    d["atlasRequestedEffectiveDate"] = effs[0]
                    d["policyEffectiveDate"] = effs[0]
                if money(uw.get("agency_fee")):
                    d["atlasAgencyFee"] = money(uw["agency_fee"])
                if money(uw.get("fees_total")):
                    d["atlasFees"] = money(uw["fees_total"])
                ln = (uw.get("applicant") or {}).get("legal_name")
                if ln:
                    d["atlasInsuredLegalName"] = ln
            except LookupError:
                pass
        # bound: policies, payment plan and method
        pols = []
        if need_pol:
            for pn in q.get("policy_numbers") or []:
                try:
                    pols.append(self.a.call("policy_get", policy_number=pn).get("policy") or {})
                except LookupError:
                    pass
            if pols:
                p0 = sorted(pols, key=lambda p: p.get("effective_on") or "9")[0]
                if p0.get("effective_on"):
                    d["policyEffectiveDate"] = p0["effective_on"]
                if p0.get("expires_on"):
                    d["policyExpirationDate"] = p0["expires_on"]
                if p0.get("purchased_at"):
                    d["boundAt"] = p0["purchased_at"]
                    d["boundDate"] = p0["purchased_at"][:10]
                    d["enteredClosedWonAt"] = p0["purchased_at"]
                d["policyNumber"] = ", ".join(p.get("policy_number") for p in pols if p.get("policy_number"))
                sts = {str(p.get("status") or "").upper() for p in pols}
                ps = "ACTIVE" if "ACTIVE" in sts else ("PENDING" if "PENDING" in sts else ("CANCELLED" if sts == {"CANCELLED"} else None))
                if ps:
                    d["atlasPolicyStatus"] = ps
        if need_pay:
            if True:
                self.st["pay"].setdefault(qn, {})["checked"] = time.time()
                s = self.checkout(qn)
                if s:
                    plan = PLAN.get(s.get("billing_plan"))
                    if plan:
                        d["paymentPlan"] = plan[0]
                        if plan[1]:
                            d["atlasBillingFrequency"] = plan[1]
                    pay = self.st["pay"].setdefault(qn, {})
                    if s.get("standing") == "processing":
                        pay["processing"] = True
                        d["paymentMethod"] = "ACH"
                        d["atlasPaymentPending"] = True
                    elif s.get("standing") == "paid":
                        d["atlasPaymentPending"] = False
                        if pay.get("processing"):
                            d["paymentMethod"] = "ACH"
                        try:
                            br = self.a.call("quote_price_breakdown", quote_number=qn)
                        except LookupError:
                            br = {}
                        if not pay.get("processing"):
                            m = self.card_or_ach(s, br)
                            if m:
                                d["paymentMethod"] = m
                        monthly = s.get("billing_plan") == "monthly"
                        prem = sum(float(c.get("first_payment" if monthly else "pay_in_full") or 0) for c in br.get("coverages", []))
                        if prem > 0:
                            d["premiumCollected"] = money(prem)
                        if monthly:
                            mo = [b for b in br.get("billing_options", []) if b.get("plan") == "monthly"]
                            if mo and money(mo[0].get("regular_payment")):
                                d["atlasMonthlyPremium"] = money(mo[0]["regular_payment"])
                        fp = (d.get("boundAt") or (o or {}).get("boundAt") or "")[:10] if not pay.get("processing") else et_day()
                        if fp:
                            d["firstPaymentDate"] = fp
                        pay["done"] = True
        return {k: v for k, v in d.items() if v not in (None, "", [])}, q, pols

    def card_or_ach(self, s, br):
        """Card checkouts charge the card fee, so the paid amount equals the plan's
        card price; an ACH payment comes in below it (flat $2 bank fee)."""
        try:
            paid = float(s.get("amount_paid"))
        except (TypeError, ValueError):
            return None
        plan = {"annual": "pay_in_full"}.get(s.get("billing_plan"), s.get("billing_plan"))
        due = [o for o in br.get("billing_options", []) if o.get("plan") == plan]
        if not due:
            return None
        card = float(due[0].get("due_now") or 0)
        fee = sum(float(t.get("first_payment" if plan == "monthly" else "pay_in_full") or 0)
                  for t in br.get("taxes_and_fees", []) if "processing" in (t.get("label") or "").lower())
        if card and abs(paid - card) <= 0.05:
            return "CARD"
        if fee and abs(paid - (card - fee)) <= max(3.0, 0.002 * card):
            return "ACH"
        return None

    # ---- one quote
    def process(self, q, fp, fill_only=False):
        """fill_only (backfill of older deals): blanks only, never a new deal or a
        stage move, so old deals don't set off a burst of Telegram cards."""
        qn = q["quote_number"]
        stage = STAGE_OF.get(q.get("status"))
        if qn in self.skip or (not stage and not fill_only):
            return "skip"
        live, dead = self.deals_for(qn)
        if not live and dead:
            if stage == "CLOSED_WON":
                self.st["alerts"][qn] = "bound-but-deal-deleted"
            return "deleted"
        if live or dead:
            self.st["missing"].pop(qn, None)  # has a deal: stop re-working it every tick
        if live:
            o = live[0]
            self.st["has_deal"][qn] = 1
            want, q2, pols = self.desired(q, o)
            # the deal's own Partner decides the owner first (deal owner = Partner Owner)
            po = (self.firms_by_id.get(o.get("brokerFirmId")) or {}).get("partnerOwnerId")
            if po:
                want["ownerId"] = po
            body = {}
            cur = o.get("stage")
            if fill_only:
                stage = None
            cancelled = pols and all(str(p.get("status")).lower() == "cancelled" for p in pols)
            if stage == "CLOSED_WON" and cancelled:
                if cur == "CLOSED_WON" and qn not in self.st["cancel_done"]:
                    body.update({"stage": "CLOSED_LOST", "lostReason": "CANCELLED"})
                    self.st["cancel_done"].append(qn)
                stage = None
            if stage and cur in RANK and RANK[stage] > RANK[cur]:
                body["stage"] = stage
                if want.get("amount"):
                    body["amount"] = want["amount"]
                if stage == "CLOSED_WON":
                    body["closeDate"] = et_day() + "T12:00:00.000Z"
            elif stage == "CLOSED_WON" and cur == "CLOSED_WON" and want.get("atlasPaymentPending") is False and o.get("atlasPaymentPending"):
                body["atlasPaymentPending"] = False  # ACH landed
            for k, v in want.items():
                if k in body:
                    continue
                if blank(o.get(k)):
                    body[k] = v
            if blank(o.get("closeDate")) and "closeDate" not in body:
                e = want.get("policyEffectiveDate")
                if e:
                    body["closeDate"] = e + "T12:00:00.000Z"
            if o.get("submitted") is None:
                body["submitted"] = True
            if not o.get("brokerFirmId") and not body.get("brokerFirmId") and want.get("atlasPartnerName"):
                self.st.setdefault("nofirm", {})[qn] = time.time()
            else:
                self.st.get("nofirm", {}).pop(qn, None)
            if body:
                self.tw.patch(o["id"], body)
                return "updated:" + ",".join(sorted(body))
            return "ok"
        # no deal for this quote yet
        if fill_only:
            return "no-deal"
        miss = self.st["missing"].setdefault(qn, now().isoformat())
        if (now() - dt.datetime.fromisoformat(miss)).total_seconds() < GRACE_MIN * 60:
            return "wait"
        want, q2, pols = self.desired(q, None)
        name = q2.get("insured_name") or qn
        firm_id = want.get("brokerFirmId")
        same = self.same_insured(name, firm_id)
        if stage != "CLOSED_WON" and any(x.get("stage") == "CLOSED_WON" for x in same):
            self.st["missing"].pop(qn, None)
            return "alt-of-won"
        open_ = [x for x in same if x.get("stage") in RANK and x.get("stage") != "CLOSED_WON"]
        if open_:  # a re-quote of an insured who already has a deal: add the number, no new deal
            x = open_[0]
            old = x.get("atlasQuoteNumbers") or ""
            body = {"atlasQuoteNumbers": (old + " / " + qn) if old else qn}
            if RANK[stage] > RANK.get(x.get("stage"), 9):
                body["stage"] = stage
                if want.get("amount"):
                    body["amount"] = want["amount"]
                if stage == "CLOSED_WON":
                    body["closeDate"] = et_day() + "T12:00:00.000Z"
                    body["atlasQuoteLink"] = want["atlasQuoteLink"]
            for k, v in want.items():
                if k not in body and blank(x.get(k)):
                    body[k] = v
            self.tw.patch(x["id"], body)
            self.st["missing"].pop(qn, None)
            return "requote"
        # last check right before creating: Atlas's own sync may have just made it
        if self.deals_for(qn)[0]:
            self.st["missing"].pop(qn, None)
            return "raced"
        if stage == "CLOSED_WON" and pols and all(str(p.get("status")).lower() == "cancelled" for p in pols):
            self.st["missing"].pop(qn, None)
            return "cancelled-not-created"
        body = {"name": name, "stage": stage, "teamId": TEAM, "submitted": True, "inAppetite": True,
                "atlasQuoteNumbers": qn, **want}
        body.setdefault("dealSource", "AGENCY")
        if stage == "CLOSED_WON":
            body["closeDate"] = et_day() + "T12:00:00.000Z"
        elif want.get("policyEffectiveDate"):
            body["closeDate"] = want["policyEffectiveDate"] + "T12:00:00.000Z"
        self.tw.create(body)
        self.st["missing"].pop(qn, None)
        return "created"

    # ---- one tick
    def cancellations(self):
        """Harry's rule: a bound quote whose policies are all cancelled is Closed Lost.
        Done once per quote, so it never fights a deliberate move back."""
        try:
            r = self.a.call("policy_list", partner_id=ROOT_PARTNER, status="cancelled", limit=100)
        except LookupError:
            return 0
        cpol = {p.get("policy_number") for p in r.get("policies", [])}
        n = 0
        chk = self.st.setdefault("cancel_checked", {})
        looked = 0
        for qn in sorted({p.get("quote_number") for p in r.get("policies", []) if p.get("quote_number")}):
            if qn in self.st["cancel_done"] or qn in self.skip or time.time() - chk.get(qn, 0) < 86400:
                continue
            if looked >= 5:  # a few per pass: Atlas reads are slow
                break
            looked += 1
            chk[qn] = time.time()
            try:
                pns = self.a.call("quote_get", quote_number=qn).get("policy_numbers") or []
            except LookupError:
                continue
            if not pns or not set(pns) <= cpol:
                continue
            live, _ = self.deals_for(qn)
            for o in live:
                if o.get("stage") == "CLOSED_WON":
                    self.tw.patch(o["id"], {"stage": "CLOSED_LOST", "lostReason": "CANCELLED", "atlasPolicyStatus": "CANCELLED"})
                    log("  ", qn, "cancelled -> closed lost")
                    n += 1
            self.st["cancel_done"].append(qn)
            self.save()
        return n

    GAP_ALL = ("ownerId", "brokerFirmId", "atlasPartnerName", "insuredName", "insuredState", "policyType", "coveragesRequested")
    GAP_PRICED = ("amount", "atlasBasePremium", "atlasQuotedAt")
    GAP_WON = ("policyEffectiveDate", "paymentPlan", "policyNumber", "boundAt")

    def gap_sweep(self):
        """Safety net (2026-12-04, Harry: fields must always come over from Atlas).
        Every 10 min: London deals from the last 45 days still missing a field Atlas
        holds go to the FRONT of the backfill queue, whatever the fingerprint or
        weekly backfill say. A deal is retried every 30 min (6h after 6 tries)."""
        since = (now() - dt.timedelta(days=45)).strftime("%Y-%m-%dT%H:%M:%SZ")
        deals = self.tw.all("opportunities", "and(teamId[eq]:%s,createdAt[gte]:%s)" % (TEAM, since))
        tries = self.st.setdefault("gap_try", {})
        front, gaps = [], 0
        for o in deals:
            qns = re.findall(r"\b[A-Z0-9]{8}\b", o.get("atlasQuoteNumbers") or "")
            st = o.get("stage")
            if not qns or st not in RANK or any(q in self.skip for q in qns):
                continue
            keys = self.GAP_ALL + (self.GAP_PRICED if st in ("QUOTED", "CLOSED_WON") else ()) + \
                (self.GAP_WON if st == "CLOSED_WON" else ())
            miss = [k for k in keys if k in o and blank(o.get(k))]
            if not miss:
                tries.pop(o["id"], None)
                continue
            gaps += 1
            n, last = tries.get(o["id"], [0, 0])
            if time.time() - last < (1800 if n < 6 else 6 * 3600):
                continue
            tries[o["id"]] = [n + 1, time.time()]
            front.append((o["id"], qns))
            if n >= 2:
                log("   gap", qns[-1], "still blank after", n, "tries:", ",".join(miss))
        self.gap_ids = {i: q[-1] for i, q in front}
        if front:
            ids = {i for i, _ in front}
            self.queue = front + [x for x in getattr(self, "queue", []) if x[0] not in ids]
        self.gap_at = time.time()
        return gaps, len(front)

    def load_backfill(self):
        """Every London deal with an Atlas quote number, not filled in the last week:
        worked through in the time the live checks leave free. Won deals first."""
        deals = self.tw.all("opportunities", "teamId[eq]:%s" % TEAM)
        done = self.st.setdefault("backfilled", {})
        order = {"CLOSED_WON": 0, "QUOTED": 1, "QUOTE_RECEIVED": 2}
        q = []
        for o in deals:
            qns = re.findall(r"\b[A-Z0-9]{8}\b", o.get("atlasQuoteNumbers") or "")
            if qns and time.time() - done.get(o["id"], 0) > 7 * 86400:
                q.append((order.get(o.get("stage"), 3), o.get("createdAt") or "", o["id"], qns))
        q.sort(key=lambda t: t[1], reverse=True)
        q.sort(key=lambda t: t[0])
        self.queue = [(i, qns) for _, _, i, qns in q]
        self.queue_at = time.time()

    def backfill_one(self, deal_id, qns):
        """Read the deal's quotes, take the bound one (else the latest priced), fill blanks."""
        got = []
        for qn in dict.fromkeys(qns):
            try:
                got.append(self.a.call("quote_get", quote_number=qn))
            except LookupError:
                pass
        rank = {"purchased": 3, "quoted": 2, "needs_review": 1}
        got = [g for g in got if g.get("live_mode", True)]  # drafts too: insured/partner/state still fill
        r = "no-quote"
        if got:
            best = max(got, key=lambda g: (rank.get(g.get("status"), 0), g.get("created_at") or ""))
            r = self.process(best, None, fill_only=True)
        self.st["backfilled"][deal_id] = time.time()
        return r

    def ilock(self, k):
        """One lock per insured, shared by the fast lane and the minute tick, so
        the two never create the same deal twice."""
        with self.ilocks_lock:
            return self.ilocks.setdefault(k, threading.Lock())

    def fast(self):
        """Fast lane: the newest London quotes in each live status, read every few
        seconds; a quote with no deal yet or a new status is synced at once. The
        tick does everything else (field fills, payments, backfill)."""
        fs = [self.fpool.submit(self._list, 1, status=st, limit=10) for st in ("quoted", "needs_review", "purchased")]
        # brand-new quotes from London brokers not filed under the London parent (Pro-am, Firebird): whole book, London kept
        fs.append(self.fpool.submit(self._list, 1, scoped=False, limit=25))
        done = []
        for f in fs:
            for q in f.result():
                qn = q["quote_number"]
                if not STAGE_OF.get(q.get("status")) or qn in self.skip:
                    continue
                fp = "|".join(str(q.get(k)) for k in ("status", "premium", "partner_id", "quoted_at"))
                if qn in self.st["has_deal"] and self.st["fp"].get(qn) == fp:
                    continue
                with self.ilock(norm(q.get("insured_name")) or qn):
                    if qn in self.st["has_deal"] and self.st["fp"].get(qn) == fp:
                        continue  # the tick got there first
                    r = self.process(q, fp)
                    if r not in ("wait", "error", "atlas-refused"):
                        self.st["fp"][qn] = fp
                done.append(qn + " " + r)
                self.save()
        return done

    def tick(self, deep=False):
        t0 = time.time()
        self.refresh_refs()
        if time.time() - self.cancel_at > 1800:
            self.cancel_at = time.time()
            self.cancellations()
        qs = self.recent_quotes(deep)
        todo = []
        for qn, q in qs.items():
            if not STAGE_OF.get(q.get("status")):
                continue
            fp = "|".join(str(q.get(k)) for k in ("status", "premium", "partner_id", "quoted_at"))
            pend = self.st["pay"].get(qn, {})
            # bound but payment not settled (ACH clearing): re-read every 30 min, not every tick
            waiting_pay = (q.get("status") == "purchased" and not pend.get("done")
                           and time.time() - pend.get("checked", 0) > 1800)
            nofirm = time.time() - self.st.get("nofirm", {}).get(qn, time.time()) > 1800
            if nofirm:
                self.st["nofirm"][qn] = time.time()
            if self.st["fp"].get(qn) != fp or qn in self.st["missing"] or waiting_pay or nofirm:
                urgent = qn not in self.st["has_deal"] or (qn in self.st["fp"] and self.st["fp"][qn] != fp)
                todo.append(((not urgent, q.get("status") != "purchased"), q.get("created_at") or "", qn, q, fp))
        # quotes with no deal yet or a status change first, binds before quotes, newest first;
        # the rest (blank-field fill) uses whatever time is left in the minute
        todo.sort(key=lambda t: t[1], reverse=True)
        todo.sort(key=lambda t: t[0])
        res = {}
        groups, order = {}, []
        for item in todo[:MAX_PER_TICK]:  # one insured's quotes stay in one worker: no racing duplicates
            k = norm(item[3].get("insured_name")) or item[2]
            if k not in groups:
                groups[k] = []
                order.append(k)
            groups[k].append(item)
        stop = time.time() + max(10.0, BUDGET - (time.time() - t0))
        rlock = threading.Lock()

        def run(k):
            for _, _, qn, q, fp in groups[k]:
                if time.time() > stop:
                    return
                try:
                    with self.ilock(k):
                        r = self.process(q, fp)
                except LookupError:
                    r = "atlas-refused"
                except RuntimeError as e:
                    r = "error"
                    log("  ", qn, "error:", str(e)[:160] if VERBOSE else str(e).split(" -> ")[0][:80])
                with rlock:
                    if r not in ("wait", "error", "atlas-refused") and fp:
                        self.st["fp"][qn] = fp
                    if r != "ok" and r != "wait" or VERBOSE:
                        log("  ", qn, r + ((" " + (q.get("insured_name") or "")) if VERBOSE else ""))
                    res[r.split(":")[0]] = res.get(r.split(":")[0], 0) + 1
                self.save()
        list(self.wpool.map(run, order))
        # leftover time: backfill older deals, a few at a time
        if time.time() - getattr(self, "queue_at", 0) > 6 * 3600 or not hasattr(self, "queue"):
            try:
                self.load_backfill()
            except RuntimeError:
                self.queue = []
        if time.time() - getattr(self, "gap_at", 0) > 600:
            try:
                g = self.gap_sweep()
                log("   gap sweep: %d deals with blanks, %d queued" % g)
            except RuntimeError as e:
                log("   gap sweep failed:", str(e).split(" -> ")[0][:80])
        bf = {}
        blk = threading.Lock()

        def back(_):
            while time.time() < stop - 8:
                with blk:
                    if not self.queue:
                        return
                    deal_id, qns = self.queue.pop(0)
                try:
                    r = self.backfill_one(deal_id, qns)
                except LookupError:
                    r = "atlas-refused"
                except RuntimeError:
                    r = "error"
                with rlock:
                    k = r.split(":")[0]
                    bf[k] = bf.get(k, 0) + 1
                    if deal_id in getattr(self, "gap_ids", {}):
                        log("   gap", self.gap_ids.pop(deal_id), r)
                self.save()
        if time.time() < stop - 8:
            list(self.wpool.map(back, range(WORKERS)))
        if bf:
            res["backfill"] = bf
            res["backfill_left"] = len(self.queue)
        # forget fingerprints of quotes long gone from the window
        if len(self.st["fp"]) > 6000:
            keep = set(qs)
            self.st["fp"] = {k: v for k, v in self.st["fp"].items() if k in keep}
        self.save()
        return len(qs), len(todo), res


def main():
    tok = os.environ.get("TWENTY_TOKEN") or open(os.path.expanduser("~/.twenty_admin_token")).read().strip()
    s = Sync(Login(), Twenty(tok))
    acct = s.a.call("account_get")
    log("atlas: staff session" if acct.get("spans_every_organization") else "atlas: WARNING not a staff session",
        "| writes", "on" if acct.get("writes_allowed") else "off", "| dry run" if DRY else "")
    run = float(os.environ.get("RUN_SECONDS", "0"))
    every = float(os.environ.get("TICK_SECONDS", "60"))
    end = time.time() + run
    fast_every = float(os.environ.get("FAST_SECONDS", "5"))

    def fast_loop():
        ok_at, warned = time.time(), False
        while time.time() < end:
            t0 = time.time()
            try:
                for d in s.fast():
                    log("fast", d)
                ok_at = time.time()
                if warned:
                    alert("Atlas → Twenty sync: fast lane working again.")
                    warned = False
            except Exception as e:  # keep going; tell Harry if it stays broken
                log("fast failed:", type(e).__name__, re.sub(r'"[^"]*"|\'[^\']*\'', '"…"', str(e))[:120])
            if time.time() - ok_at > 300 and not warned:
                alert("Atlas → Twenty sync: fast lane has failed for 5 min (new quotes are slow). The minute sync is still running.")
                warned = True
            time.sleep(max(0.5, fast_every - (time.time() - t0)))
    n = 0
    while True:
        t0 = time.time()
        deep = n % 30 == 0  # a wider sweep every 30 minutes
        try:
            seen, todo, res = s.tick(deep)
            log("tick", n, "deep" if deep else "", "| quotes", seen, "| slow lists", s.slow or "-", "| changed", todo, "|", res or "nothing to do", "| twenty writes", s.tw.writes)
        except Exception as e:  # keep the loop alive; next tick retries
            # error text carries tool/path/status codes; quoted bits (could be names) are masked
            msg = str(e)[:160] if VERBOSE else re.sub(r'"[^"]*"|\'[^\']*\'', '"…"', str(e))[:160]
            log("tick", n, "failed:", type(e).__name__, msg)
            if not VERBOSE and n < 3:
                import traceback
                log("  at", " <- ".join("%s:%s" % (f.name, f.lineno) for f in reversed(traceback.extract_tb(e.__traceback__))))
        if n == 0 and fast_every > 0:  # after the first tick has loaded Partners/owners
            threading.Thread(target=fast_loop, daemon=True).start()
        n += 1
        if time.time() + every > end:
            break
        time.sleep(max(1, every - (time.time() - t0)))
    s.save()


if __name__ == "__main__":
    main()
