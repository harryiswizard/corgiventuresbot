#!/usr/bin/env python3
"""Twenty CRM -> Telegram deal-stage bot.

Posts one Telegram message every time a deal changes stage in Twenty, and
answers /daily, /weekly and /monthly reports.

Stages watched, in order:
    Meeting Booked -> Quote Received -> Quote Sent
    -> Agreement Signed -> Closed Won

Modes:
    python3 bot.py once              one poll + answer queued commands, then exit
    python3 bot.py loop              poll every `poll_seconds` for RUN_SECONDS,
                                     then exit (this is what GitHub Actions runs:
                                     one run per cron tick, polling throughout)
    python3 bot.py serve             resident loop, instant replies
    python3 bot.py report daily      post a digest for a period and exit
                                     (add "previous" for the last complete period)
    python3 bot.py seed              record current stages without notifying

Credentials (env var first, so GitHub Actions secrets work, then local file):
    TWENTY_TOKEN          | ~/.twenty_team_token
    TELEGRAM_BOT_TOKEN    | ~/.telegram_twenty_bot  {"bot_token":..,"chat_id":..}
    TELEGRAM_CHAT_ID      |
"""
import html
import random, json, os, re, sys, threading, time, traceback
# reports.py does `import bot`; point that at this running module so it shares
# the live deal cache instead of loading a second, empty copy.
if __name__ == "__main__":
    sys.modules.setdefault("bot", sys.modules["__main__"])
import urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import twenty_api as tw
import instance
import stages as stages_module
from stages import (HIDDEN_STAGES, STAGE_ORDER, STAGE_EMOJI, stage_label, pipeline_label,
                    stage_rank)

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = instance.STATE_DIR
STATE_FILE = os.path.join(STATE_DIR, "state.json")
EVENTS_FILE = os.path.join(STATE_DIR, "events.jsonl")
OFFSET_FILE = os.path.join(STATE_DIR, "tg_offset.json")
APPOINTED_FILE = os.path.join(STATE_DIR, "appointed.json")
CONFIG_FILE = instance.CONFIG_FILE
TG_FILE = instance.TG_FILE

BULLET = "•"
_last_log = 0.0          # when the roster log was last written
DEFAULT_CONFIG = {
    "pipelines": ["ES_CARRIER"],
    "include_unassigned": True,
    "poll_seconds": 60,
    "app_base_url": "https://app.twenty.com",
    "timezone": "America/New_York",
    "notify_new": True,
    "notify_removed": False,
    # A deal row exists from the moment someone clicks New in Twenty, so
    # nothing is announced until the deal is explicitly submitted: the rep
    # ticks the Submitted checkbox on the record. Everything before that is a
    # draft as far as the bot is concerned.
    "submitted_field": "submitted",
    # Fallback for when the Submitted field is missing from the workspace:
    # announce once the required fields are filled and the record has been
    # idle this long. Set require_submitted_flag false to use it deliberately.
    "require_submitted_flag": True,
    "new_deal_settle_minutes": 5,
    "new_deal_required_fields": ["name"],
    # The Appointed toggle on a company record.
    "notify_appointed": True,
    "notify_unappointed": True,
    # Editing the stage options in Twenty rewrites every deal at once. Past
    # this many stage changes in one poll, send a single summary instead of a
    # card per deal.
    "burst_threshold": 10,
    "burst_notify": False,
    "quiet_hours": [],
}

# Short name used in the header line, e.g. "E&S — QUOTE SENT".
PIPELINE_SHORT = {"ES_CARRIER": "E&S", "DIRECT_SOLD": "DIRECT",
                  "BROKER_SOLD": "BROKER", "REINSURANCE": "REINSURANCE",
                  # London deals are all E&S; Atlas stopped filling the old
                  # `pipeline` dropdown on 2026-11-24, so blank means E&S there.
                  None: "E&S" if tw.TEAM_ID else "UNASSIGNED"}
# Stages whose message always carries a value, $0 included.
MONEY_STAGES = {"CLOSED_WON", "QUOTE_SENT"}
SYMBOLS = {"USD": "$", "GBP": "£", "EUR": "€"}
TZ_SHORT = {"EDT": "ET", "EST": "ET", "PDT": "PT", "PST": "PT",
            "CDT": "CT", "CST": "CT", "MDT": "MT", "MST": "MT",
            "BST": "UK", "GMT": "UK"}


# ------------------------------------------------------------------ plumbing
def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _env_overrides(cfg):
    """Workspace switches set by the workflow (see poll.yml)."""
    if os.environ.get("APP_BASE_URL"):
        cfg["app_base_url"] = os.environ["APP_BASE_URL"]
    # New Twenty: Appointed lives on Partners (brokerFirm); see poll_appointments.
    if os.environ.get("TWENTY_TEAM_ID"):
        # Atlas moves quotes in batches, so "many moves at once" is real rep work
        # here, not a pipeline edit: never swallow stage moves (Harry 2026-10-08).
        cfg["burst_threshold"] = 0
    return cfg


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    cfg.update({k: v for k, v in load_json(CONFIG_FILE, {}).items()
                if not k.startswith("_")})
    return _env_overrides(cfg)


def tz(cfg):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(cfg.get("timezone") or "America/New_York")
    except Exception:
        return None


def now_local(cfg):
    return datetime.now(tz(cfg))


def preflight():
    """Say which credentials arrived, without printing any of them. Makes a
    failed Actions run diagnosable from the log alone."""
    have = {
        "TWENTY_TOKEN": bool(os.environ.get("TWENTY_TOKEN")),
        "TELEGRAM_BOT_TOKEN": bool(os.environ.get("TELEGRAM_BOT_TOKEN")),
        "TELEGRAM_CHAT_ID": bool(os.environ.get("TELEGRAM_CHAT_ID")),
    }
    if any(have.values()) or os.environ.get("CI"):
        log("credentials: " + ", ".join(
            f"{k}={'set' if v else 'MISSING'}" for k, v in have.items()))
        missing = [k for k, v in have.items() if not v]
        if missing:
            log("Add the missing secret(s) under Settings -> Secrets and "
                "variables -> Actions -> Repository secrets. Names are "
                "case-sensitive, and repository secrets are not the same as "
                "variables or environment secrets.")


def env_home(chats):
    """Pinned topic from the environment. TELEGRAM_HOME is "chat_id:thread_id"
    (lets the owner DM stay chats[0]); TELEGRAM_THREAD_ID alone pins chats[0]."""
    spec = os.environ.get("TELEGRAM_HOME", "").strip()
    if spec:
        chat, _, thread = spec.partition(":")
        return {"chat_id": chat, "thread_id": int(thread) if thread else None}
    if chats and os.environ.get("TELEGRAM_THREAD_ID"):
        return {"chat_id": chats[0], "thread_id": int(os.environ["TELEGRAM_THREAD_ID"])}
    return None


def tg_config():
    env_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if env_token:
        chats = [c.strip() for c in
                 (os.environ.get("TELEGRAM_CHAT_ID") or "").split(",") if c.strip()]
        return {"bot_token": env_token.strip(),
                "chat_id": chats[0] if chats else None,
                "allowed_chats": chats[1:],
                "home": env_home(chats)}
    cfg = load_json(TG_FILE, None)
    if not cfg or not cfg.get("bot_token"):
        sys.exit(f"No Telegram credentials. Set TELEGRAM_BOT_TOKEN, or create {TG_FILE} "
                 "with:  python3 setup_bot.py <BOT_TOKEN>")
    return cfg


_ME = {"username": None}


def me_username(tg):
    """Our own @name, fetched once. Telegram privacy mode still delivers every
    slash command in a group to every bot in it, so `/dials@pfadialbot` arrives
    here too and has to be filtered out by name."""
    if _ME["username"] is None:
        r = tg_api("getMe", tg) or {}
        _ME["username"] = ((r.get("result") or {}).get("username") or "").lower()
    return _ME["username"]


def chat_ids(tg):
    ids = []
    if tg.get("chat_id"):
        ids.append(str(tg["chat_id"]))
    for c in tg.get("allowed_chats") or []:
        if str(c) not in ids:
            ids.append(str(c))
    return ids


def tg_api(method, tg, params=None, timeout=60, attempts=6):
    """Telegram call with retries — a dropped TLS handshake would otherwise
    swallow a ping silently."""
    url = f"https://api.telegram.org/bot{tg['bot_token']}/{method}"
    for attempt in range(attempts):
        req = urllib.request.Request(url,
                                     data=urllib.parse.urlencode(params or {}).encode())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            body = e.read()[:200].decode("utf-8", "replace")
            if e.code == 429 and attempt < attempts - 1:
                # Groups take ~20 messages a minute; wait as long as Telegram asks
                # (a batch of Atlas quotes used to lose everything after the 20th).
                try:
                    wait = int(json.loads(body).get("parameters", {}).get("retry_after") or 0)
                except ValueError:
                    wait = 0
                time.sleep(max(wait + 1, 2 ** attempt))
                continue
            if e.code == 409:
                # Another copy of the bot is holding the long poll. Harmless in
                # itself, but it means two instances are running.
                log("telegram getUpdates: another bot instance is polling")
                return None
            log(f"telegram {method}: {e.code} {body}")
            return None
        except Exception as e:
            if attempt < attempts - 1:
                time.sleep(2 ** attempt)
                continue
            log(f"telegram {method} gave up after {attempts}: {e}")
    return None


def home(tg):
    """(chat_id, thread_id) the bot is pinned to with /here, or None."""
    h = tg.get("home") or {}
    return (str(h["chat_id"]), h.get("thread_id")) if h.get("chat_id") else None


def targets(tg):
    """Where pings go: the pinned chat/topic if set, else every listed chat."""
    return [home(tg)] if home(tg) else [(c, None) for c in chat_ids(tg)]


def set_home(tg, chat_id, thread_id):
    """Pin pings to one chat and, in a forum group, one topic."""
    data = load_json(TG_FILE, {})
    h = {"chat_id": str(chat_id)}
    if thread_id:
        h["thread_id"] = int(thread_id)
    data["home"] = h
    allowed = [str(c) for c in data.get("allowed_chats") or []]
    if str(chat_id) not in allowed and str(chat_id) != str(data.get("chat_id")):
        allowed.append(str(chat_id))
    data["allowed_chats"] = allowed
    save_json(TG_FILE, data)
    os.chmod(TG_FILE, 0o600)
    tg["home"], tg["allowed_chats"] = h, allowed


def off_home(tg, chat_id, thread_id):
    """True for anything outside the pinned chat/topic.

    Once /here has pinned the bot, that chat — and that topic, in a forum group
    — is the only place it answers. Other topics, other groups and DMs are
    ignored, so two bots sharing a group never answer each other's commands.
    The owner's DM keeps the admin commands handled above this check, so there
    is always a way to re-pin.
    """
    h = home(tg)
    if not h:
        return False
    if str(chat_id) != h[0]:
        return True
    return bool(h[1]) and str(thread_id or "") != str(h[1])


def wrong_topic(tg, chat_id, thread_id):
    """Kept for callers that only care about the topic within the pinned chat."""
    h = home(tg)
    if not h or not h[1] or str(chat_id) != h[0]:
        return False
    return str(thread_id or "") != str(h[1])


TG_LIMIT = 3900          # Telegram rejects anything over 4096 characters


def send_long(tg, text, chat_id=None, thread_id=None):
    """Split a long message on line boundaries rather than losing the tail."""
    if len(text) <= TG_LIMIT:
        send(tg, text, chat_id, thread_id)
        return
    chunk = ""
    for line in text.split("\n"):
        if len(chunk) + len(line) + 1 > TG_LIMIT:
            send(tg, chunk, chat_id, thread_id)
            chunk = ""
        chunk += (line + "\n")
    if chunk.strip():
        send(tg, chunk, chat_id, thread_id)


def send(tg, text, chat_id=None, thread_id=None):
    for cid, tid in ([(chat_id, thread_id)] if chat_id else targets(tg)):
        params = {"chat_id": cid, "text": text, "parse_mode": "HTML",
                  "disable_web_page_preview": "true"}
        if tid:
            params["message_thread_id"] = tid
        tg_api("sendMessage", tg, params)
        time.sleep(0.35)


def key_alert(tg, err):
    """DM the owner when Twenty rejects the API key (revoked/expired), at most
    once every 6 hours, so a dead key never fails silently again."""
    text = str(err)
    if not any(k in text for k in ("revoked", "401", "403", "expired")):
        return
    mark = os.path.join(STATE_DIR, "key_alert.txt")
    try:
        if time.time() - os.path.getmtime(mark) < 6 * 3600:
            return
    except OSError:
        pass
    try:
        send(tg, "\u26a0\ufe0f <b>Corgi Ventures bot can't read Twenty</b> \u2014 the API key "
                 "looks revoked or expired, so deal pings are paused. Send Claude a new key.",
             str(tg.get("chat_id")).split(",")[0].strip())
        open(mark, "w").write(text[:300])
    except Exception as e:
        log(f"key alert failed: {e}")


def send_gif(tg, url, chat_id=None, thread_id=None):
    """A GIF under a card. A failed GIF never blocks the card itself."""
    for cid, tid in ([(chat_id, thread_id)] if chat_id else targets(tg)):
        params = {"chat_id": cid, "animation": url}
        if tid:
            params["message_thread_id"] = tid
        try:
            tg_api("sendAnimation", tg, params, attempts=3)
        except Exception as e:
            log(f"gif failed ({url}): {e}")
        time.sleep(0.35)


def won_gif(cfg, tg):
    gifs = cfg.get("won_gifs") or []
    if gifs:
        send_gif(tg, random.choice(gifs))


# ---------------------------------------------------------------- formatting
def amount_value(amount):
    """The deal amount as a float, or None when it has not been filled in."""
    micros = (amount or {}).get("amountMicros")
    if micros in (None, ""):
        return None
    try:
        return int(micros) / 1_000_000
    except (TypeError, ValueError):
        return None


def fmt_money(val, currency="USD"):
    sym = SYMBOLS.get((currency or "USD").upper(), (currency or "USD").upper() + " ")
    return f"{sym}{val:,.2f}" if val % 1 else f"{sym}{val:,.0f}"


def money(amount):
    val = amount_value(amount)
    return None if val is None else fmt_money(val, (amount or {}).get("currencyCode"))


def fmt_time(iso, cfg):
    """'September 22, 2026 at 9:52 AM ET'."""
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(tz(cfg)) if tz(cfg) else dt
    label = TZ_SHORT.get(local.strftime("%Z"), local.strftime("%Z"))
    return f"{local.strftime('%B %-d, %Y at %-I:%M %p')} {label}".strip()


def fmt_date(value):
    """'December 23, 2026' from a date-only field. No timezone shift: an
    effective date is a calendar day, and converting it would move it back one."""
    try:
        return datetime.strptime(str(value or "")[:10], "%Y-%m-%d").strftime("%B %-d, %Y")
    except ValueError:
        return None


ATLAS_SYNC = "atlas-cbl-twenty-crm"


def effective_date(opp, stage):
    """Policy effective date for a card, or None.

    Atlas's own sync leaves policyEffectiveDate blank and writes the quote's
    effective date into closeDate instead, so that is the fallback for the open
    deals it creates. Never on won/lost deals: closeDate is the close day there."""
    eff = fmt_date(opp.get("policyEffectiveDate"))
    if eff:
        return eff
    if (stage in ("QUOTE_RECEIVED", "QUOTE_SENT")
            and (opp.get("createdBy") or {}).get("name") == ATLAS_SYNC):
        return fmt_date(opp.get("closeDate"))
    return None


def pretty_enum(value):
    """INSURANCE_BROKER -> Insurance Broker."""
    if not value:
        return None
    return " ".join(w.capitalize() for w in str(value).replace("_", " ").split())


def deal_title(opp, ctx=None):
    """Deals created in the Twenty UI start blank, so fall back to the company."""
    name = (opp.get("name") or "").strip()
    if name:
        return name
    company = company_field(opp, ctx, "name") or opp.get("company")
    return f"{company} (unnamed deal)" if company else "(unnamed deal)"


def company_field(opp, ctx, field):
    rec = (ctx or {}).get("companies", {}).get(opp.get("companyId")) or {}
    if field == "state":
        return (rec.get("address") or {}).get("addressState") or rec.get("region")
    if field == "type":
        return pretty_enum(rec.get("leadType"))
    return rec.get(field)


def member(ctx, member_id):
    return (ctx or {}).get("members", {}).get(member_id)


def tg_tag(name):
    """' @handle' for a rep listed in config "rep_telegram" (first name or full
    name -> Telegram username), so the card pings them; '' if not listed."""
    text = (name or "").lower()
    for rep, handle in (load_config().get("rep_telegram") or {}).items():
        if rep and handle and rep.lower() in text:
            return " @" + esc(handle.lstrip("@"))
    return ""


def deal_owner(ctx, opp):
    """Who owns the account that submitted the deal: the Partner's owner in the
    new Twenty (the deal's own owner field is Atlas-managed), else the deal owner."""
    return (member(ctx, company_field(opp, ctx, "partnerOwnerId"))
            or member(ctx, opp.get("ownerId")) or opp.get("hubspotOwner"))


def rep_of(ctx, opp):
    """The rep a deal is credited to: its owner, else whoever created it.

    Not `updatedBy` - bulk tidy-ups in Twenty make that the admin, not the rep
    who actually sent the quote."""
    made = opp.get("createdBy") or {}
    old_owner = None
    if not opp.get("ownerId"):
        import legacy
        if legacy.available():
            try:
                old_owner = legacy.owners().get(opp.get("id"))
            except Exception:
                old_owner = None
    # No deal owner (Atlas-created deals): credit the submitting Partner's owner.
    return (member(ctx, opp.get("ownerId")) or old_owner or opp.get("hubspotOwner")
            or member(ctx, company_field(opp, ctx, "partnerOwnerId"))
            or (made.get("name") if made.get("source") == "MANUAL" else None)
            or "Unassigned")


MEDALS = ["\U0001f947", "\U0001f948", "\U0001f949"]


def rep_hidden(name):
    """True for reps config "hidden_reps" drops from leaderboards (matched on
    any part of the name, case-insensitive). Deal totals still count them."""
    text = str(name or "").lower()
    return any(h.lower() in text for h in load_config().get("hidden_reps") or [] if h)


def leaderboard(tally, values=None, limit=10, by_value=True):
    """Ranked rep lines: highest $ value first, count breaks a tie.
    by_value=False ranks by count instead."""
    values = values or {}
    tally = {k: v for k, v in tally.items() if not rep_hidden(k)}
    if by_value:
        ranked = sorted(tally, key=lambda k: (-(values.get(k) or 0), -tally[k], k))
    else:
        ranked = sorted(tally, key=lambda k: (-tally[k], -(values.get(k) or 0), k))
    out = []
    for i, rep in enumerate(ranked[:limit]):
        badge = MEDALS[i] if i < len(MEDALS) else f"{i + 1}."
        money_part = f" \u00b7 {fmt_money(values[rep])}" if values.get(rep) else ""
        out.append(f"   {badge} {esc(rep)} \u2014 <b>{tally[rep]}</b>{money_part}")
    if len(ranked) > limit:
        out.append(f"   \u2026 and {len(ranked) - limit} more")
    return out


def arrow(old, new):
    """Forward through the funnel, or back."""
    return "\u2192" if stage_rank(new) >= stage_rank(old) else "\u21a9"


def deal_url(cfg, opp_id):
    return f"{cfg['app_base_url'].rstrip('/')}/object/opportunity/{opp_id}"


def esc(v):
    return html.escape(str(v))


def card(cfg, opp, ctx, headline, updated_label, stage=None, transition=None):
    """The message body. Lines with nothing behind them are left out."""
    stage = stage or opp.get("stage")
    pipeline = opp.get("pipeline")
    emoji = STAGE_EMOJI.get(stage, "\U0001f514")
    prefix = f"{PIPELINE_SHORT.get(pipeline, pipeline_label(pipeline).upper())} — "
    if tw.TEAM_ID and headline == "New Deal":
        prefix = ""          # London: the title is just NEW DEAL (Harry 2026-11-30)
    header = f"{emoji} <b>{prefix}{headline.upper()}</b> {emoji}"

    lines = [header, ""]
    company = company_field(opp, ctx, "name")
    if tw.TEAM_ID:
        # New Twenty: the broker firm that submitted the deal is its Partner.
        if company:
            purl = f"{cfg['app_base_url'].rstrip('/')}/object/brokerFirm/{opp['companyId']}"
            lines.append(f'\U0001f91d Partner: <b><a href="{purl}">{esc(company)}</a></b>')
        else:
            lines.append("\U0001f91d Partner: <i>not set in Twenty</i>")
    elif company:
        lines.append(f"\U0001f3e2 {esc(company)}")
    lines.append(f"\U0001f3af Deal: <b>{esc(deal_title(opp, ctx))}</b>")
    ctype = company_field(opp, ctx, "type")
    if ctype:
        lines.append(f"\U0001f3f7 Type: {esc(ctype)}")
    state = company_field(opp, ctx, "state")
    if state:
        lines.append(f"\U0001f30e State: {esc(state)}")
    if updated_label != "Stage Updated":  # stage changes: the title says it
        lines.append(f"\U0001f504 {updated_label}: {transition or ''}<b>{stage_label(stage)}</b>")

    amt = money(opp.get("amount"))
    if stage in MONEY_STAGES:
        val = amount_value(opp.get("amount")) or 0
        cur = (opp.get("amount") or {}).get("currencyCode")
        lines.append(f"\U0001f4b0 Amount: <b>{fmt_money(val, cur)}</b>")
    elif amt:
        lines.append(f"\U0001f4b0 Amount: <b>{amt}</b>")

    eff = effective_date(opp, stage)
    lines.append(f"\U0001f5d3 Effective Date: <b>{eff}</b>" if eff
                 else "\U0001f5d3 Effective Date: <i>not set in Twenty</i>")

    people = []
    owner = deal_owner(ctx, opp)
    people.append(f"\U0001f468‍\U0001f4bc Deal Owner: <b>{esc(owner)}</b>{tg_tag(owner)}" if owner
                  else "\U0001f468‍\U0001f4bc Deal Owner: <i>not set in Twenty</i>")
    lines += [""] + people

    close = fmt_time(opp.get("closeDate"), cfg)
    if close:
        lines += ["", f"\U0001f4c5 Close Date: {close}"]

    lines += ["", atlas_link_line(cfg, opp)]
    return "\n".join(lines)


def atlas_link_line(cfg, opp):
    """Atlas quote number linked to the quote; the Twenty deal if there is none."""
    link = opp.get("atlasQuoteLink") or {}
    url = (link.get("primaryLinkUrl") or "").strip()
    num = (link.get("primaryLinkLabel") or opp.get("atlasQuoteNumbers") or "").strip()
    if url:
        if not num:
            num = url.rstrip("/").rsplit("/", 1)[-1]
        return f'\U0001f517 Atlas quote: <b><a href="{esc(url)}">{esc(num)}</a></b>'
    return (f'\U0001f517 <a href="{deal_url(cfg, opp["id"])}">'
            f'View Opportunity in Twenty</a>')


def stage_change_msg(cfg, opp, old, new, ctx):
    moved_back = old is not None and stage_rank(new) < stage_rank(old)
    headline = f"{stage_label(new)}{' (moved back)' if moved_back else ''}"
    transition = f"{stage_label(old)} {arrow(old, new)} " if old else ""
    return card(cfg, opp, ctx, headline, "Stage Updated",
                stage=new, transition=transition)


def new_deal_msg(cfg, opp, ctx):
    # Keyed in straight at Closed Won (submitted and won in one save): that is
    # a win, so it gets the Closed Won card, not a "New Deal" one.
    if opp.get("stage") == "CLOSED_WON":
        return card(cfg, opp, ctx, f"{stage_label('CLOSED_WON')} (new deal)", "Stage")
    msg = card(cfg, opp, ctx, "New Deal", "Created At")
    # Atlas quotes normally land straight at Quote Sent. Anything that arrives
    # at an earlier stage needs a look, so tag the checker from config.
    checker = (cfg.get("quote_checker") or "").lstrip("@")
    if checker and opp.get("stage") not in ("QUOTE_SENT", "CLOSED_WON"):
        msg += (f"\n\n\u26a0\ufe0f Didn't go straight to {esc(stage_label('QUOTE_SENT'))}"
                f" \u2014 @{esc(checker)} please check")
    return msg


def burst_msg(cfg, stage_moves):
    """One message for a bulk change, instead of a card per deal.

    Editing the stage options in Twenty rewrites every deal's stage at once;
    130 cards is noise, and the shape of the change is what matters."""
    by_stage = {}
    for _, opp, old in stage_moves:
        by_stage.setdefault(opp.get("stage"), []).append(opp)
    lines = [f"\u26a0\ufe0f <b>BULK STAGE CHANGE \u2014 {len(stage_moves)} deals</b> \u26a0\ufe0f", "",
             "This looks like a pipeline edit in Twenty rather than reps moving "
             "deals, so here is the summary instead of one card each:", ""]
    for st in sorted(by_stage, key=stage_rank):
        lines.append(f"{STAGE_EMOJI.get(st, BULLET)} \u2192 {stage_label(st)}: "
                     f"<b>{len(by_stage[st])}</b>")
    lines += ["", f"\u23f0 {fmt_time(now_local(cfg).isoformat(), cfg)}"]
    return "\n".join(lines)


def removed_msg(cfg, prev, ctx):
    pipeline = prev.get("pipeline")
    return (f"\U0001f5d1 <b>{PIPELINE_SHORT.get(pipeline, pipeline_label(pipeline).upper())}"
            f" — DEAL REMOVED</b> \U0001f5d1\n\n"
            f"\U0001f3af Deal: <b>{esc(prev.get('name') or '(unnamed deal)')}</b>\n"
            f"\U0001f4cd Last stage: {stage_label(prev.get('stage'))}\n"
            f"⏰ Noticed: {fmt_time(now_local(cfg).isoformat(), cfg)}")


def company_card(cfg, rec, appointed=True):
    """Card for a company whose Appointed toggle just changed."""
    head = "APPOINTED" if appointed else "APPOINTMENT REMOVED"
    emoji = "\U0001f91d" if appointed else "\u21a9"
    kind = "PARTNER" if tw.TEAM_ID else "AGENCY"
    lines = [f"{emoji} <b>{kind} \u2014 {head}</b> {emoji}", ""]
    lines.append(f"\U0001f3e2 <b>{esc(rec.get('name') or '(unnamed company)')}</b>")

    ctype = pretty_enum(rec.get("leadType"))
    if ctype:
        lines.append(f"\U0001f3f7 Type: {esc(ctype)}")
    state = (rec.get("address") or {}).get("addressState") or rec.get("region")
    if state:
        lines.append(f"\U0001f30e State: {esc(state)}")
    domain = (rec.get("domainName") or {}).get("primaryLinkUrl")
    if domain:
        lines.append(f"\U0001f310 {esc(domain)}")
    phone = (rec.get("phone") or {}).get("primaryPhoneNumber")
    if phone:
        lines.append(f"\U0001f4de {esc(phone)}")

    when = fmt_time(rec.get("updatedAt"), cfg)
    if when:
        lines.append(f"\u23f0 {'Appointed' if appointed else 'Changed'}: {when}")
    by = (rec.get("updatedBy") or {}).get("name") or "Unassigned"
    lines.append(f"\U0001f468\u200d\U0001f4bc By: {esc(by)}")

    obj = "brokerFirm" if tw.TEAM_ID else "company"
    url = f"{cfg['app_base_url'].rstrip('/')}/object/{obj}/{rec['id']}"
    lines += ["", f'\U0001f517 <a href="{url}">View {"Partner" if tw.TEAM_ID else "Company"} in Twenty</a>']
    return "\n".join(lines)


def record_appointment(rec, appointed, cfg):
    ev = {
        "ts": now_local(cfg).isoformat(timespec="seconds"),
        "kind": "appointed" if appointed else "unappointed",
        "id": rec.get("id"),
        "name": rec.get("name"),
        "by": (rec.get("updatedBy") or {}).get("name"),
        "state": (rec.get("address") or {}).get("addressState") or rec.get("region"),
    }
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(EVENTS_FILE, "a") as f:
        f.write(json.dumps(ev) + "\n")
    return ev


def poll_appointments(cfg, tg, seed=False):
    """Ping when a rep flips the Appointed toggle on a company.

    Only appointed companies are fetched, so this stays one small query however
    large the company table gets."""
    if not cfg.get("notify_appointed"):
        return 0
    if not os.path.exists(APPOINTED_FILE):
        seed = True   # first run (e.g. a new workspace): record, don't announce
    known = load_json(APPOINTED_FILE, {})
    try:
        # Incremental: changed firms are merged in, so a firm that was
        # un-appointed stays in the copy with appointed=false until the next
        # full fetch drops it; filter on the flag either way.
        recs = _APPTS.get()
    except tw.TwentyError as e:
        log(f"appointed lookup failed: {e}")
        return 0

    live = {r["id"]: r for r in recs if r.get("appointed")}
    silent = set(cfg.get("appointed_silent_ids") or [])
    sent = 0
    for cid, rec in live.items():
        if cid in known:
            continue
        if not seed and cid not in silent:
            record_appointment(rec, True, cfg)
            send(tg, company_card(cfg, rec, appointed=True))
            log(f"sent appointed: {rec.get('name')}")
            sent += 1
        known[cid] = {"name": rec.get("name"),
                      "since": now_local(cfg).isoformat(timespec="seconds")}

    for cid in [c for c in known if c not in live]:
        prev = known.pop(cid)
        if not seed and cfg.get("notify_unappointed"):
            rec = {"id": cid, "name": prev.get("name")}
            try:
                rec = (tw.get(f"/brokerFirms/{cid}")["data"]["brokerFirm"] if tw.TEAM_ID
                       else tw.get(f"/companies/{cid}")["data"]["company"])
            except tw.TwentyError:
                pass
            record_appointment(rec, False, cfg)
            send(tg, company_card(cfg, rec, appointed=False))
            log(f"sent unappointed: {prev.get('name')}")
            sent += 1

    save_json(APPOINTED_FILE, known)
    if seed:
        log(f"seeded {len(known)} appointed companies")
    return sent


# --------------------------------------------------------------- poll engine
class Incremental:
    """A live copy of a Twenty table kept fresh cheaply.

    A full fetch (every page) runs every `full_every` seconds; in between only
    records with updatedAt since the last fetch (minus an overlap for clock
    skew) are pulled and merged in. Twenty allows 100 requests a minute, and a
    full deal fetch is ~5 pages, so this is what lets the bot poll every few
    seconds. Deletions only show up on the next full fetch."""

    def __init__(self, fetch, full_every=120, overlap=60):
        self.fetch, self.full_every, self.overlap = fetch, full_every, overlap
        self.by_id, self.last_full, self.last = {}, 0.0, 0.0
        self.lock = threading.RLock()

    def get(self):
        with self.lock:
            return self._get()

    def fresh(self, max_age=30):
        """The live copy if it was refreshed in the last `max_age` seconds,
        else refresh it now. Commands use this so they don't re-download every
        deal (~5s) when the poller fetched them a moment ago."""
        # Never queue behind the poller: when Twenty is rate-limiting, a poll
        # can sit in 429 back-offs for minutes while holding the lock, and a
        # command waiting on it looked like a dead bot. Any copy the poller
        # already has (it refreshes every few seconds when Twenty lets it) is
        # good enough for a report.
        if self.by_id:
            for _ in range(3):
                try:
                    return list(self.by_id.values())
                except RuntimeError:     # dict resized by a concurrent merge
                    time.sleep(0.05)
        with self.lock:
            if self.by_id and time.time() - self.last <= max_age:
                return list(self.by_id.values())
            return self._get()

    def _get(self):
        started = time.time()
        if started - self.last_full > self.full_every:
            self.by_id = {r["id"]: r for r in self.fetch(None)}
            self.last_full = started
        else:
            since = datetime.fromtimestamp(self.last - self.overlap, timezone.utc)
            for r in self.fetch(since.strftime("%Y-%m-%dT%H:%M:%SZ")):
                self.by_id[r["id"]] = r
        self.last = started
        return list(self.by_id.values())


_OPPS = Incremental(lambda since: tw.opportunities(updated_since=since))


def start_timeline_sync(cfg):
    """Keep a local copy of the team's deal timeline so reports make no
    Twenty calls (see timeline_store). New Twenty (team) mode only."""
    if not tw.TEAM_ID:
        return
    import timeline_store
    since = datetime.fromisoformat(cfg.get("history_since") or "2026-10-08T00:00:00+00:00")
    horizon = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    timeline_store.start(lambda: [o for o in (_OPPS.fresh() if _OPPS.by_id else [])
                                  if watched(o, cfg)], horizon, log)


def live_opportunities():
    """Every deal, from the poller's live copy (seconds old) when it has one."""
    return _OPPS.fresh()


def _appointed_fetch(since):
    """Full fetch: appointed firms only. Incremental: every firm edited since,
    appointed or not, so an un-appointed one is seen flipping off."""
    obj = "brokerFirms" if tw.TEAM_ID else "companies"
    flt = [f"teamId[eq]:{tw.TEAM_ID}"] if tw.TEAM_ID else []
    flt.append(f"updatedAt[gte]:{since}" if since else "appointed[eq]:true")
    params = {"filter": flt[0] if len(flt) == 1 else "and(" + ",".join(flt) + ")"}
    return tw.find_many(obj, params, page_size=200, max_pages=40)


_APPTS = Incremental(_appointed_fetch)


_SEGMENT_COS = {"at": 0.0, "ids": set()}


def segment_company_ids(cfg):
    """Company ids in the `watch_segments` lists, refreshed every 10 minutes.

    Lets the Reinsurance bot flag any deal with a CorgiRe broker, even one
    nobody moved onto the Reinsurance pipeline."""
    segs = cfg.get("watch_segments") or []
    if not segs:
        return set()
    if time.time() - _SEGMENT_COS["at"] > 600:
        try:
            recs = tw.find_many("companies",
                                {"filter": "segmentId[in]:[" + ",".join(segs) + "]"})
            _SEGMENT_COS["ids"] = {r["id"] for r in recs}
            _SEGMENT_COS["at"] = time.time()
        except tw.TwentyError as e:
            log(f"segment lookup failed: {e}")
    return _SEGMENT_COS["ids"]


def watched(opp, cfg):
    if opp.get("companyId") and opp["companyId"] in segment_company_ids(cfg):
        return True
    p = opp.get("pipeline")
    if p is None:
        return bool(cfg.get("include_unassigned"))
    pipes = cfg.get("pipelines") or []
    return (not pipes) or (p in pipes)


def hidden(opp):
    """A deal on a stage the bot ignores (Closed Lost)."""
    return opp.get("stage") in HIDDEN_STAGES


def build_ctx(opps, caches):
    """Resolve the people and company details needed to render `opps`.

    Only ever called with the handful of deals about to appear in a message;
    resolving all of them up front stalled the poll."""
    members, companies = caches
    if not members:
        try:
            members.update(tw.workspace_members())
        except tw.TwentyError as e:
            log(f"member lookup failed: {e}")
    missing = {o.get("companyId") for o in opps if o.get("companyId")} - set(companies)
    if missing:
        try:
            companies.update(tw.companies_by_id(missing))
        except tw.TwentyError as e:
            log(f"company lookup failed: {e}")
    return {"members": members, "companies": companies}


def warm_ctx(caches):
    """Look up every deal's Partner and the team's members once at start-up,
    so the first leaderboard command doesn't wait on them. Runs in the
    background (~25s) so pings and commands aren't held up."""
    opps = list(_OPPS.by_id.values())

    def run():
        try:
            build_ctx(opps, caches)
        except Exception as e:
            log(f"warm-up lookup failed: {e}")
    threading.Thread(target=run, name="warm-ctx", daemon=True).start()


def record_event(kind, opp, old, new, ctx, cfg, bulk=False):
    """Append to the event log that /daily, /weekly and /monthly read."""
    ev = {
        "ts": now_local(cfg).isoformat(timespec="seconds"),
        "kind": kind,
        "id": opp.get("id"),
        "name": deal_title(opp, ctx),
        "pipeline": opp.get("pipeline"),
        "from": old,
        "to": new,
        "owner": deal_owner(ctx, opp),
        "bdr": member(ctx, opp.get("bdrId")),
        "rep": rep_of(ctx, opp),
        "company": company_field(opp, ctx, "name"),
        "amount": money(opp.get("amount")),
        "amount_value": amount_value(opp.get("amount")),
        "currency": (opp.get("amount") or {}).get("currencyCode") or "USD",
    }
    if bulk:
        ev["bulk"] = True          # a pipeline edit, not a rep moving a deal
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(EVENTS_FILE, "a") as f:
        f.write(json.dumps(ev) + "\n")
    return ev


def parse_iso(iso):
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def field_filled(opp, field):
    val = opp.get(field)
    if field == "company":
        return bool(opp.get("companyId"))
    if field == "owner":
        return bool(opp.get("ownerId") or opp.get("hubspotOwner"))
    if field == "amount":
        return amount_value(opp.get("amount")) is not None
    if isinstance(val, str):
        return bool(val.strip())
    return val not in (None, "", {}, [])


def is_submitted(opp, cfg):
    """Has this deal been submitted?

    The rep ticking <b>Submitted</b> on the record is the trigger: opening the
    New form, saving a half-filled draft and editing it later all leave the box
    unticked, so none of them announce anything.

    Only when the workspace has no Submitted field (or `require_submitted_flag`
    is off) does it fall back to "required fields filled and idle for a while".

    Returns (ready, reason) so the log says what it is waiting on."""
    field = cfg.get("submitted_field") or "submitted"
    # A ticked Submitted box always goes out at once, whichever rule is on.
    if opp.get(field):
        return True, "submitted"
    if cfg.get("require_submitted_flag"):
        if field not in opp:
            log(f"no '{field}' field on opportunities; falling back to the idle rule")
        else:
            return (True, "submitted") if opp.get(field) else (False, "draft, not submitted")

    for field in cfg.get("new_deal_required_fields") or []:
        if not field_filled(opp, field):
            return False, f"no {field} yet"
    settle = float(cfg.get("new_deal_settle_minutes") or 0)
    if settle:
        touched = parse_iso(opp.get("updatedAt"))
        if touched:
            idle = (datetime.now(timezone.utc) - touched).total_seconds() / 60
            if idle < settle:
                return False, f"edited {idle:.1f}m ago, settling"
    return True, "submitted"


def in_quiet_hours(cfg):
    hours = cfg.get("quiet_hours") or []
    if len(hours) != 2:
        return False
    start, end = hours
    h = now_local(cfg).hour
    return (start <= h or h < end) if start > end else (start <= h < end)


# ------------------------------------------------- underwriting review ping
# A deal landing on Submission Received was quoted but went to underwriting
# review. Each one is posted once to the team-requests API (Telegram / Relay
# chat) so Yusef checks it. Ids already sent live in state/uw_pinged.json.
UW_FILE = os.path.join(STATE_DIR, "uw_pinged.json")
UW_URL = os.environ.get("UW_API_URL",
                        "https://oleqnjeezkorwepjmwvx.supabase.co/functions/v1/team-requests")
UW_GROUP_ID = os.environ.get("UW_GROUP_ID", "").strip()  # off until set
UW_REQUESTED_BY = os.environ.get("UW_REQUESTED_BY", "@yusefshkh456")


def uw_text(cfg, opp, ctx):
    """[Manual Review] - Needs Cleared - <Atlas link> (Quote <no.>)"""
    name = deal_title(opp, ctx)
    link = ((opp.get("atlasQuoteLink") or {}).get("primaryLinkUrl") or "").strip()
    qns = " / ".join(dict.fromkeys(
        re.findall(r"[A-Z0-9]{8}", opp.get("atlasQuoteNumbers") or "")))
    where = (f"{link} (Quote {qns})" if link and qns else link or
             (f"Quote {qns}" if qns else f"Twenty: {deal_url(cfg, opp['id'])}"))
    bits = [f"[Manual Review] - Needs Cleared - {where}", "",
            f"Insured: {name}"]
    partner = company_field(opp, ctx, "name")
    if partner:
        bits.append(f"Partner: {partner}")
    owner = deal_owner(ctx, opp)
    if owner:
        bits.append(f"Rep: {owner}")
    amt = money(opp.get("amount"))
    if amt:
        bits.append(f"Amount: {amt}")
    return "\n".join(bits)


def uw_post(text):
    body = json.dumps({"text": text, "groupId": int(UW_GROUP_ID),
                       "requestedBy": UW_REQUESTED_BY}).encode()
    req = urllib.request.Request(UW_URL, data=body, method="POST", headers={
        "Authorization": f"Bearer {os.environ['UW_API_KEY']}",
        "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.status, r.read()[:300].decode("utf-8", "replace")


def ping_underwriting(cfg, live, caches):
    """Post every deal sitting on Submission Received that hasn't been sent yet."""
    if not (os.environ.get("UW_API_KEY") and UW_GROUP_ID):
        return
    sent = load_json(UW_FILE, None)
    queue = [o for o in live.values() if o.get("stage") == "QUOTE_RECEIVED"]
    if sent is None:
        # First run: the current backlog counts as done; only new arrivals fire.
        save_json(UW_FILE, sorted(o["id"] for o in queue))
        log(f"uw ping: seeded {len(queue)} deals already on Submission Received")
        return
    sent = set(sent)
    todo = [o for o in queue if o["id"] not in sent and not hidden(o)
            and is_submitted(o, cfg)[0]]
    if not todo:
        return
    ctx = build_ctx(todo, caches)
    for opp in todo:
        try:
            status, resp = uw_post(uw_text(cfg, opp, ctx))
            sent.add(opp["id"])
            log(f"uw ping {status}: {deal_title(opp, ctx)[:60]} {resp[:120]}")
        except Exception as e:
            detail = e.read()[:200].decode("utf-8", "replace") if hasattr(e, "read") else ""
            log(f"uw ping failed for {opp['id']}: {e} {detail}")  # retried next poll
    save_json(UW_FILE, sorted(sent))


# ------------------------------------------------------- submission chaser
SLOW_FILE = os.path.join(STATE_DIR, "slow_nag.json")
_SCOLDS = [
    "\U0001f422 @{who} you're being slow. Nothing has come off {sr} in {quiet}.",
    "\u23f0 @{who} still waiting on you. {quiet} and not one deal moved off {sr}.",
    "\U0001f440 @{who} the queue isn't going to quote itself. {quiet} with no movement on {sr}.",
    "\U0001f6a8 @{who} hello?? {quiet} and {sr} hasn't budged.",
]


def _slow_cfg(cfg):
    c = dict({"enabled": True, "quiet_minutes": 120, "repeat_minutes": 120,
              "hours": [9, 18], "weekdays_only": True}, **(cfg.get("slow_nag") or {}))
    c["who"] = (c.get("tag") or cfg.get("quote_checker") or "").lstrip("@")
    return c


def _span(minutes):
    h, m = divmod(int(minutes), 60)
    return (f"{h}h" + (f" {m}m" if m else "")) if h else f"{m}m"


def submission_queue(live):
    return [o for o in live.values()
            if o.get("stage") == "QUOTE_RECEIVED" and not hidden(o)]


def chase_submissions(cfg, tg, live, cleared):
    """Scold the quote checker when nothing has left Submission Received for a while."""
    c = _slow_cfg(cfg)
    if not c["enabled"] or not c["who"]:
        return
    now = now_local(cfg)
    rec = load_json(SLOW_FILE, {})
    if cleared or not rec.get("last_clear"):
        rec["last_clear"] = now.isoformat(timespec="seconds")
        save_json(SLOW_FILE, rec)
        return
    queue = submission_queue(live)
    start, end = c["hours"]
    if (not queue or (c["weekdays_only"] and now.weekday() >= 5)
            or not (start <= now.hour < end)):
        return
    since_clear = (now - parse_iso(rec["last_clear"])).total_seconds() / 60
    last_nag = parse_iso(rec.get("last_nag"))
    since_nag = (now - last_nag).total_seconds() / 60 if last_nag else 1e9
    if since_clear < c["quiet_minutes"] or since_nag < c["repeat_minutes"]:
        return
    n = int(rec.get("nags", 0))
    sr = stage_label("QUOTE_RECEIVED")
    msg = html.escape(_SCOLDS[n % len(_SCOLDS)].format(who=c["who"], sr=sr, quiet=_span(since_clear)), quote=False)
    oldest = min(queue, key=lambda o: o.get("createdAt") or "9")
    age = parse_iso(oldest.get("createdAt"))
    msg += f"\n\n<b>{len(queue)}</b> deals sitting on {esc(sr)}, not yet {esc(stage_label('QUOTE_SENT'))}."
    if age:
        days = (now - age).total_seconds() / 86400
        msg += (f"\nOldest: {esc(deal_title(oldest))}, waiting "
                f"{_span(days * 1440) if days < 1 else f'{days:.0f} days'}.")
    msg += "\nGet quoting."
    send(tg, msg)
    rec.update(last_nag=now.isoformat(timespec="seconds"), nags=n + 1)
    save_json(SLOW_FILE, rec)
    log(f"scolded {c['who']}: {len(queue)} on {sr}")


def is_backfill(opp, cfg):
    """A historic Atlas quote added to Twenty after the fact (config
    "backfill_quotes"): never announced, and not counted as new activity."""
    wanted = set(cfg.get("backfill_quotes") or [])
    return bool(wanted and wanted & set(str(opp.get("atlasQuoteNumbers") or "").replace("/", " ").split()))


def poll_once(cfg, tg, state, caches, seed=False):
    opps = _OPPS.get()
    live = {o["id"]: o for o in opps if watched(o, cfg)}

    # Work out what changed before resolving any names.
    changes = []          # (kind, opp, old_stage)
    waiting = 0
    for oid, opp in live.items():
        prev = state.get(oid)
        if prev is None:
            # First sighting: record it, announce nothing. The row may be a
            # half-filled form someone has only just opened.
            quiet = is_backfill(opp, cfg)
            state[oid] = {"stage": opp.get("stage"), "name": opp.get("name"),
                          "pipeline": opp.get("pipeline"),
                          # A seed (fresh host, new workspace) records live deals
                          # quietly, but drafts stay held so they still go out
                          # when someone ticks Submitted.
                          "announced": bool(quiet or (seed and is_submitted(opp, cfg)[0])),
                          "submitted": bool(opp.get(cfg.get("submitted_field")
                                                    or "submitted")),
                          "first_seen": now_local(cfg).isoformat(timespec="seconds"),
                          "updatedAt": opp.get("updatedAt")}
            if not seed and not quiet:
                # Atlas ticks Submitted when it creates the deal, so a ticked
                # deal goes out on first sight instead of a poll later.
                if (opp.get(cfg.get("submitted_field") or "submitted")
                        and cfg.get("notify_new") and not hidden(opp)):
                    changes.append(("new", opp, None))
                else:
                    waiting += 1
            continue
        field = cfg.get("submitted_field") or "submitted"
        if not prev.get("announced", True):
            ready, reason = is_submitted(opp, cfg)
            if ready and hidden(opp):
                state[oid] = dict(prev, announced=True)
                log(f"{deal_title(opp)} submitted at {opp.get('stage')}; not announced")
            elif ready and cfg.get("notify_new"):
                changes.append(("new", opp, None))
            elif not ready:
                waiting += 1
                log(f"holding {deal_title(opp)}: {reason}")
            continue
        # Announced already: a deal that was un-submitted and submitted again
        # is a deliberate resubmit, and only then does it go out a second time.
        if prev.get("submitted") and not opp.get(field):
            state[oid] = dict(prev, announced=False, submitted=False)
            log(f"{deal_title(opp)} un-submitted; back to draft")
            continue
        if prev.get("stage") != opp.get("stage"):
            if hidden(opp) or is_backfill(opp, cfg):
                log(f"{deal_title(opp)} moved to {opp.get('stage')}; ignored")
                continue
            changes.append(("stage", opp, prev.get("stage")))

    # A stage nobody has seen before means the options were edited in the UI.
    if any(c[1].get("stage") not in STAGE_ORDER for c in changes):
        if stages_module.refresh():
            log("stage options changed in Twenty; mappings refreshed")

    ctx = build_ctx([c[1] for c in changes], caches)
    burst = int(cfg.get("burst_threshold") or 0)
    stage_moves = [c for c in changes if c[0] == "stage"]
    is_burst = bool(burst and len(stage_moves) > burst)

    pending = []
    for kind, opp, old in changes:
        stage = opp.get("stage")
        if kind == "new":
            record_event("new", opp, None, stage, ctx, cfg)
            pending.append(("won" if stage == "CLOSED_WON" else "new",
                            new_deal_msg(cfg, opp, ctx)))
        else:
            record_event("stage", opp, old, stage, ctx, cfg, bulk=is_burst)
            if not is_burst:
                pending.append(("won" if stage == "CLOSED_WON" else "stage",
                                stage_change_msg(cfg, opp, old, stage, ctx)))

    announced_now = {c[1]["id"] for c in changes if c[0] == "new"}
    for oid, opp in live.items():
        prev = state.get(oid) or {}
        state[oid] = {"stage": opp.get("stage"), "name": deal_title(opp, ctx),
                      "pipeline": opp.get("pipeline"),
                      "owner": member(ctx, opp.get("ownerId")) or opp.get("hubspotOwner"),
                      "announced": bool(prev.get("announced", True)
                                        or oid in announced_now),
                      "submitted": bool(opp.get(cfg.get("submitted_field")
                                                or "submitted")),
                      "first_seen": prev.get("first_seen"),
                      "updatedAt": opp.get("updatedAt")}

    for oid in [i for i in state if i not in live]:
        prev = state.pop(oid)
        if not seed and cfg.get("notify_removed") and prev.get("announced", True):
            record_event("removed", {"id": oid, "name": prev.get("name"),
                                     "pipeline": prev.get("pipeline")},
                         prev.get("stage"), None, ctx, cfg)
            pending.append(("removed", removed_msg(cfg, prev, ctx)))

    # Roster log: refreshed whenever something changed, and at least every
    # few minutes so the file is never stale.
    global _last_log
    # On GitHub the logs/ folder isn't cached, so the CSV is thrown away;
    # rebuilding it cost ~15 Twenty calls per change and starved commands
    # once the London key got a 600/min budget.
    if not os.environ.get("GITHUB_ACTIONS") and (changes or time.time() - _last_log > 300):
        try:
            import deal_log
            deal_log.write(deal_log.collect([o for o in live.values() if not hidden(o)]))
            _last_log = time.time()
        except Exception:
            log("deal log failed:\n" + traceback.format_exc())

    save_json(STATE_FILE, state)
    if seed:
        log(f"seeded {len(state)} deals; notifying from the next poll")
        poll_appointments(cfg, tg, seed=True)
        return 0
    if waiting:
        log(f"{waiting} new deal(s) not submitted yet; holding")
    if pending and in_quiet_hours(cfg):
        log(f"{len(pending)} events held by quiet hours")
        return 0
    if is_burst:
        # The flood is still suppressed and the events are still tagged in the
        # history; it just goes out silently unless burst_notify is turned on.
        if cfg.get("burst_notify"):
            send(tg, burst_msg(cfg, stage_moves))
        log(f"burst: {len(stage_moves)} stage changes swallowed "
            f"(pipeline edit, not rep activity)")

    # Deals leaving Submission Received: credit the checker on the card.
    cleared = [c for c in stage_moves
               if c[2] == "QUOTE_RECEIVED" and c[1].get("stage") != "QUOTE_RECEIVED"]
    who = _slow_cfg(cfg)["who"]
    if cleared and who and not is_burst:
        left = len(submission_queue(live))
        ids = {c[1]["id"] for c in cleared}
        tagged = []
        for (kind, msg), (ckind, opp, old) in zip(pending, changes):
            if ckind == "stage" and opp["id"] in ids:
                msg += (f"\n\n\u2705 @{esc(who)} got one off {esc(stage_label('QUOTE_RECEIVED'))}"
                        f" \u2014 <b>{left}</b> left")
            tagged.append((kind, msg))
        pending = tagged

    for kind, msg in pending:
        send(tg, msg)
        if kind == "won":
            won_gif(cfg, tg)
        log(f"sent {kind}: {msg.splitlines()[0][:70]}")
    # Cards are out; everything else (appointed Partners, the UW ticket API,
    # the leaderboard dispatch, the chaser) runs off the poll's critical path
    # so it can never delay the next card.
    after_cards(cfg, tg, state, live, caches, bool(cleared))
    return len(pending)


_SIDE_LOCK = threading.Lock()


def _side_jobs(cfg, tg, state, live, caches, cleared):
    for name, job in (
            ("appointments", lambda: poll_appointments(cfg, tg)),
            ("uw ping", lambda: ping_underwriting(cfg, live, caches)),
            ("board publish", lambda: __import__("board").publish(cfg, state, live, caches)),
            ("submission chaser", lambda: chase_submissions(cfg, tg, live, cleared))):
        try:
            job()
        except tw.TwentyError as e:
            log(f"{name} failed: {e}")
        except Exception:
            log(f"{name} failed:\n" + traceback.format_exc())


def after_cards(cfg, tg, state, live, caches, cleared):
    """Run the side jobs on a background thread. One batch at a time: if the
    last batch is still going (slow UW API, GitHub dispatch), skip this round;
    the next poll picks up anything outstanding, so nothing is double-posted."""
    if not _SIDE_LOCK.acquire(blocking=False):
        return
    live, state = dict(live), dict(state)

    def run():
        try:
            _side_jobs(cfg, tg, state, live, caches, cleared)
        finally:
            _SIDE_LOCK.release()
    threading.Thread(target=run, name="side-jobs", daemon=True).start()


# ------------------------------------------------------------------ commands
COMMANDS = [
    ("deals", "Every deal and the stage it sits on"),
    ("daily", "Today's stage changes and closed business"),
    ("weekly", "This week (since Monday)"),
    ("monthly", "This month (since the 1st)"),
    ("yesterday", "Yesterday's full day"),
    ("lastweek", "Last full week (Mon-Sun)"),
    ("lastmonth", "Last full month"),
    ("pipeline", "Deal counts and value by stage now"),
    ("quotes", "Who has sent quotes: rep leaderboard"),
    ("closed", "Submissions and closed won leaderboards"),
    ("bymonth", "Book growth month by month"),
    ("byweek", "Book growth week by week"),
    ("broker", "Top producing Partners by closed won"),
    ("collected", "Premium collected to date (from Atlas)"),
    ("monthlycollected", "Premium collected this month"),
    ("appointed", "Appointed agencies per rep: quoting vs not"),
]
_BOT_NAME = html.escape(load_config().get("bot_label") or "E&S")
HELP = ("<b>Twenty deal bot</b>\n"
        f"I ping this chat on every {_BOT_NAME} deal stage change.\n\n"
        + "\n".join(f"/{c} — {d}" for c, d in COMMANDS))


def won_first(order):
    """Stage list with Closed Won on top (most informative first)."""
    return [s for s in order if s == "CLOSED_WON"] + [s for s in order if s != "CLOSED_WON"]


def cmd_pipeline(cfg, caches):
    opps = [o for o in live_opportunities() if watched(o, cfg) and not hidden(o)]
    counts, totals = {}, {}
    for o in opps:
        s = o.get("stage")
        counts[s] = counts.get(s, 0) + 1
        totals[s] = totals.get(s, 0.0) + (amount_value(o.get("amount")) or 0.0)
    # Every stage is listed, empty ones included, so the shape of the pipeline
    # is always visible.
    order = won_first(list(STAGE_ORDER) + [s for s in counts if s not in STAGE_ORDER])
    lines = [f"<b>Pipeline now</b> — {len(opps)} deals"]
    for s in order:
        lines.append(f"{STAGE_EMOJI.get(s, BULLET)} {stage_label(s)}: "
                     f"<b>{counts.get(s, 0)}</b> · {fmt_money(totals.get(s) or 0)}")
    open_val = sum(v for k, v in totals.items() if k != "CLOSED_WON")
    lines.append(f"Open pipeline value: <b>{fmt_money(open_val)}</b>")

    if cfg.get("show_appointments", True):
        lines.append("")
        lines.append(appointments_line(cfg))
    return "\n".join(lines)


def appointments_line(cfg):
    """Appointed agencies: the running total, and how many this week and month."""
    total = sum(v["total"] for v in atlas_book()["owners"].values())

    import reports
    recent = {"weekly": 0, "monthly": 0}
    cutoffs = {p: reports.period_start(now_local(cfg), p) for p in recent}
    if os.path.exists(EVENTS_FILE):
        with open(EVENTS_FILE) as f:
            for line in f:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("kind") != "appointed":
                    continue
                ts = parse_iso(ev.get("ts"))
                if not ts:
                    continue
                for d, cutoff in cutoffs.items():
                    if ts >= cutoff:
                        recent[d] += 1

    out = f"\U0001f91d <b>Appointed agencies: {total}</b>"
    if any(recent.values()):
        out += f"\n   {recent['weekly']} this week \u00b7 {recent['monthly']} this month"

    return out


def cmd_quotes(cfg, caches):
    """Quotes sent (Quote Sent or further on): total + rep leaderboard.
    Counts and money only - no deal lists (Harry 2026-10-19)."""
    sent = stage_rank("QUOTE_SENT")
    opps = [o for o in live_opportunities()
            if watched(o, cfg) and o.get("stage") in STAGE_ORDER
            and stage_rank(o.get("stage")) >= sent]
    ctx = build_ctx(opps, caches)
    by_rep, values = {}, {}
    for o in opps:
        rep = rep_of(ctx, o)
        by_rep.setdefault(rep, []).append(o)
        values[rep] = values.get(rep, 0.0) + (amount_value(o.get("amount")) or 0.0)
    if not opps:
        return "\U0001f4e4 <b>Quotes sent</b>\n\nNo quotes sent yet."

    total = sum(values.values())
    lines = [f"\U0001f4e4 <b>Quotes sent \u2014 {len(opps)}</b>"
             + (f" \u00b7 {fmt_money(total)}" if total else ""),
             "", "\U0001f3c6 <b>Leaderboard</b>"]
    lines += leaderboard({k: len(v) for k, v in by_rep.items()}, values, limit=20)
    return "\n".join(lines)


def cmd_closed(cfg, caches):
    """Two short leaderboards: submissions per rep, and closed won per rep.
    Counts and money only - no deal lists (Harry 2026-10-12)."""
    opps = [o for o in live_opportunities() if watched(o, cfg) and not hidden(o)]
    ctx = build_ctx(opps, caches)
    sub_n, sub_v, won_n, won_v = {}, {}, {}, {}
    for o in opps:
        rep, val = rep_of(ctx, o), amount_value(o.get("amount")) or 0.0
        sub_n[rep] = sub_n.get(rep, 0) + 1
        sub_v[rep] = sub_v.get(rep, 0.0) + val
        if o.get("stage") == "CLOSED_WON":
            won_n[rep] = won_n.get(rep, 0) + 1
            won_v[rep] = won_v.get(rep, 0.0) + val
    # Closed won leads (Harry 2026-11-23: most informative first).
    total = sum(won_v.values())
    n_won = sum(won_n.values())
    lines = [f"\U0001f4b0 <b>Closed won \u2014 {fmt_money(total)}</b>",
             f"{n_won} deal{'s' if n_won != 1 else ''}"]
    won_n = {k: v for k, v in won_n.items() if not rep_hidden(k)}
    if won_n:
        ranked = sorted(won_n, key=lambda k: (-won_v[k], -won_n[k], k))
        for i, rep in enumerate(ranked[:20]):
            badge = MEDALS[i] if i < len(MEDALS) else f"{i + 1}."
            lines.append(f"   {badge} {esc(rep)} \u2014 <b>{won_n[rep]}</b> \u00b7 {fmt_money(won_v[rep])}")
    else:
        lines.append("   Nothing closed won yet.")
    lines += ["", f"\U0001f4e5 <b>Submissions \u2014 {len(opps)}</b>"]
    lines += leaderboard(sub_n, sub_v, limit=20)
    return "\n".join(lines)


def cmd_bymonth(cfg, caches):
    """Book growth by month: Closed Won premium per month (by Close date, else
    created date), the running book total and month-on-month growth."""
    opps = [o for o in live_opportunities()
            if watched(o, cfg) and not hidden(o) and o.get("stage") == "CLOSED_WON"]
    tz = now_local(cfg).tzinfo
    months = {}
    for o in opps:
        when = parse_iso(o.get("closeDate")) or parse_iso(o.get("createdAt"))
        if not when:
            continue
        if tz is not None:
            when = when.astimezone(tz)
        key = (when.year, when.month)
        n, v = months.get(key, (0, 0.0))
        months[key] = (n + 1, v + (amount_value(o.get("amount")) or 0.0))
    if not months:
        return "\U0001f4c8 <b>Book by month</b>\n\nNothing closed won yet."

    # Every month from the first win to now, empty ones included.
    now = now_local(cfg)
    y, m = min(months)
    keys = []
    while (y, m) <= (now.year, now.month):
        keys.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)

    total_n = sum(n for n, _ in months.values())
    total_v = sum(v for _, v in months.values())
    lines = [f"\U0001f4c8 <b>Book by month</b> \u2014 {fmt_money(total_v)} \u00b7 "
             f"{total_n} deal{'s' if total_n != 1 else ''}", ""]
    book, prev_won = 0.0, None
    for y, m in keys:
        n, v = months.get((y, m), (0, 0.0))
        before = book
        book += v
        label = datetime(y, m, 1).strftime("%b %Y")
        if (y, m) == (now.year, now.month):
            label += " (so far)"
        growth = f" (+{v / before * 100:.0f}%)" if before and v else ""
        mom = ""
        # No month-on-month for the month in progress: a partial month always
        # looks like a collapse.
        if prev_won and (y, m) != (now.year, now.month):
            delta = (v - prev_won) / prev_won * 100
            arrow = "\u25b2" if delta >= 0 else "\u25bc"
            mom = f" \u00b7 {arrow}{abs(delta):.0f}% vs prior month"
        lines.append(f"<b>{label}</b>")
        lines.append(f"   Won {n} \u00b7 {fmt_money(v)}{mom}")
        lines.append(f"   Book {fmt_money(book)}{growth}")
        prev_won = v
    return "\n".join(lines)


def _collected(o):
    return amount_value(o.get("premiumCollected")) or 0.0


def cmd_collected(cfg, caches):
    """Premium collected to date: the sum of every London deal's
    premiumCollected, which the Atlas sync writes daily (~07:15 UK)."""
    opps = [o for o in live_opportunities() if watched(o, cfg) and _collected(o)]
    ctx = build_ctx(opps, caches)
    n, v = {}, {}
    for o in opps:
        rep = rep_of(ctx, o)
        n[rep] = n.get(rep, 0) + 1
        v[rep] = v.get(rep, 0.0) + _collected(o)
    total = sum(v.values())
    lines = [f"\U0001f4b5 <b>Collected to date \u2014 {fmt_money(total)}</b>",
             f"{len(opps)} deal{'s' if len(opps) != 1 else ''} with premium collected", ""]
    lines += leaderboard(n, v, limit=20) or ["   Nothing collected yet."]
    lost = sum(_collected(o) for o in opps if hidden(o))
    if lost:
        lines += ["", f"<i>Includes {fmt_money(lost)} on Closed Lost deals.</i>"]
    lines += ["", "<i>Synced from Atlas daily.</i>"]
    return "\n".join(lines)


def collected_since(cfg, start):
    """{deal id: premium collected since `start`}, from Twenty's timeline: the
    rise in premiumCollected on each edit (or its value on a create) since then."""
    since = start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    ids = [o["id"] for o in live_opportunities()
           if watched(o, cfg) and (o.get("updatedAt") or "") >= since]
    if not ids:
        return {}
    got = {}
    for t in tw._fetch_timeline(since, ids=ids):
        props = t.get("properties") or {}
        if isinstance(props, str):
            try:
                props = json.loads(props)
            except ValueError:
                continue
        d = (props.get("diff") or {}).get("premiumCollected")
        if d:
            delta = (amount_value(d.get("after")) or 0.0) - (amount_value(d.get("before")) or 0.0)
        elif isinstance(props.get("after"), dict) and not props.get("diff"):
            delta = amount_value(props["after"].get("premiumCollected")) or 0.0
        else:
            continue
        if delta:
            oid = t.get("targetOpportunityId")
            got[oid] = got.get(oid, 0.0) + delta
    return got


def cmd_monthlycollected(cfg, caches):
    """Premium collected since the 1st of this month (UK time)."""
    import reports
    start, _end, title = reports.window(cfg, "monthly")
    got = collected_since(cfg, start)
    by_id = {o["id"]: o for o in live_opportunities()}
    opps = [by_id[i] for i, val in got.items() if i in by_id and val]
    ctx = build_ctx(opps, caches)
    n, v = {}, {}
    for o in opps:
        rep = rep_of(ctx, o)
        n[rep] = n.get(rep, 0) + 1
        v[rep] = v.get(rep, 0.0) + got[o["id"]]
    total = sum(v.values())
    lines = [f"\U0001f4b5 <b>Collected in {esc(title)} \u2014 {fmt_money(total)}</b>",
             f"{len(opps)} deal{'s' if len(opps) != 1 else ''} with a collection this month", ""]
    lines += leaderboard(n, v, limit=20) or ["   Nothing collected yet this month."]
    lines += ["", "<i>Synced from Atlas daily.</i>"]
    return "\n".join(lines)


def cmd_broker(cfg, caches):
    """Producing Partners (at least one Closed Won deal) ranked by $ won, deal
    count breaking ties; each line also shows their submissions and owning rep."""
    opps = [o for o in live_opportunities() if watched(o, cfg) and not hidden(o)]
    won = [o for o in opps if o.get("stage") == "CLOSED_WON"]
    ctx = build_ctx(won, caches)
    subs, won_n, won_v, names, reps = {}, {}, {}, {}, {}
    for o in opps:
        cid = o.get("companyId")
        if cid:
            subs[cid] = subs.get(cid, 0) + 1
    no_partner = 0
    for o in won:
        cid = o.get("companyId")
        if not cid:
            no_partner += 1
            continue
        won_n[cid] = won_n.get(cid, 0) + 1
        won_v[cid] = won_v.get(cid, 0.0) + (amount_value(o.get("amount")) or 0.0)
        names[cid] = (company_field(o, ctx, "name") or "").strip() or "(unnamed Partner)"
        reps[cid] = member(ctx, company_field(o, ctx, "partnerOwnerId"))
    if not won_n:
        return "\U0001f91d <b>Top producing Partners</b>\n\nNothing closed won yet."

    total = sum(won_v.values())
    lines = [f"\U0001f91d <b>Top 10 Partners by closed won</b>", ""]
    ranked = sorted(won_n, key=lambda c: (-won_v[c], -won_n[c], names[c].lower()))
    for i, cid in enumerate(ranked[:10]):
        badge = MEDALS[i] if i < len(MEDALS) else f"{i + 1}."
        lines.append(f"{badge} {esc(names[cid][:48].strip())} \u2014 {fmt_money(won_v[cid])}")
    return "\n".join(lines)


def atlas_book():
    """atlas_book.json: appointed agencies per owner, built from a read of Atlas
    (Twenty's Appointed flag can't be corrected with the team key)."""
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "atlas_book.json")) as f:
        return json.load(f)


def cmd_appointed(cfg, caches):
    """Active Atlas partners per deal owner. Quoting = at least one live Atlas
    quote that is quoted or purchased."""
    book = atlas_book()
    skip = [h.lower() for h in cfg.get("appointed_hidden") or [] if h]
    rows = {k: v for k, v in book["owners"].items()
            if not rep_hidden(k) and not any(h in k.lower() for h in skip)}
    n_all = sum(v["total"] for v in rows.values())
    n_active = sum(v["quoting"] for v in rows.values())
    lines = [f"\U0001f91d <b>Appointed agencies \u2014 {n_all}</b>",
             f"{n_active} quoting \u00b7 {n_all - n_active} not quoting",
             f"From Atlas, {esc(book['as_of'])}", ""]
    ranked = sorted(rows, key=lambda k: (-rows[k]["total"], -rows[k]["quoting"], k))
    for i, rep in enumerate(ranked):
        badge = MEDALS[i] if i < len(MEDALS) else f"{i + 1}."
        t, q = rows[rep]["total"], rows[rep]["quoting"]
        lines.append(f"{badge} {esc(rep)} \u2014 <b>{t}</b>")
        lines.append(f"   {q} quoting \u00b7 {t - q} not")
    return "\n".join(lines)


def cmd_byweek(cfg, caches):
    """Book growth by week (Mon-Sun): Closed Won premium per week (by Close
    date, else created date), the running book total and week-on-week growth."""
    opps = [o for o in live_opportunities()
            if watched(o, cfg) and not hidden(o) and o.get("stage") == "CLOSED_WON"]
    now = now_local(cfg)
    tz = now.tzinfo
    weeks = {}
    for o in opps:
        when = parse_iso(o.get("closeDate")) or parse_iso(o.get("createdAt"))
        if not when:
            continue
        if tz is not None:
            when = when.astimezone(tz)
        key = (when - timedelta(days=when.weekday())).date()
        n, v = weeks.get(key, (0, 0.0))
        weeks[key] = (n + 1, v + (amount_value(o.get("amount")) or 0.0))
    if not weeks:
        return "\U0001f4c8 <b>Book by week</b>\n\nNothing closed won yet."

    # Every week from the first win to now, empty ones included.
    this_week = (now - timedelta(days=now.weekday())).date()
    keys, k = [], min(weeks)
    while k <= this_week:
        keys.append(k)
        k += timedelta(days=7)

    total_n = sum(n for n, _ in weeks.values())
    total_v = sum(v for _, v in weeks.values())
    lines = [f"\U0001f4c8 <b>Book by week</b> \u2014 {fmt_money(total_v)} \u00b7 "
             f"{total_n} deal{'s' if total_n != 1 else ''}", ""]
    book, prev_won = 0.0, None
    for k in keys:
        n, v = weeks.get(k, (0, 0.0))
        before = book
        book += v
        label = f"Week of {k.strftime('%-d %b %Y')}"
        if k == this_week:
            label += " (so far)"
        growth = f" (+{v / before * 100:.0f}%)" if before and v else ""
        wow = ""
        # No week-on-week for the week in progress: a partial week always
        # looks like a collapse.
        if prev_won and k != this_week:
            delta = (v - prev_won) / prev_won * 100
            arrow = "\u25b2" if delta >= 0 else "\u25bc"
            wow = f" \u00b7 {arrow}{abs(delta):.0f}% vs prior week"
        lines.append(f"<b>{label}</b>")
        lines.append(f"   Won {n} \u00b7 {fmt_money(v)}{wow}")
        lines.append(f"   Book {fmt_money(book)}{growth}")
        prev_won = v
    return "\n".join(lines)


def cmd_deals(cfg, caches, arg=""):
    """Every deal grouped by stage, by company. Long lists are trimmed."""
    import deal_log
    opps = [o for o in live_opportunities() if watched(o, cfg) and not hidden(o)]
    rows = deal_log.collect(opps)
    deal_log.write(rows)

    by_stage = {}
    for r in rows:
        by_stage.setdefault(r["stage"], []).append(r)
    order = [stage_label(v) for v in STAGE_ORDER]
    order += [s for s in by_stage if s not in order]

    wanted = arg.strip().lower()
    if wanted:
        order = [s for s in order if wanted in s.lower()] or order

    lines = [f"<b>Deals by stage</b> \u2014 {len(rows)} total"]
    for st in order:
        group = by_stage.get(st, [])
        lines.append(f"\n{STAGE_EMOJI.get(next((v for v in STAGE_ORDER if stage_label(v) == st), ''), BULLET)}"
                     f" <b>{st}: {len(group)}</b>")
        if not group:
            continue
        shown = group if (wanted or len(group) <= 12) else group[:12]
        for r in shown[:40]:
            who = r["company"] or r["deal"]
            amt = f" \u00b7 ${float(r['amount']):,.0f}" if r["amount"] else ""
            lines.append(f"   {html.escape(who[:44])} \u2014 {html.escape(r['owner'])}{amt}")
        if len(group) > len(shown[:40]):
            lines.append(f"   \u2026 and {len(group) - len(shown[:40])} more "
                         f"(/deals {st.split()[0].lower()} for the full list)")
    return "\n".join(lines)


SLOW_COMMANDS = {"/daily", "/today", "/weekly", "/week", "/monthly", "/month",
                 "/yesterday", "/lastweek", "/lastmonth", "/deals",
                 "/pipeline", "/quotes", "/leaderboard", "/closed", "/won",
                 "/bymonth", "/byweek", "/broker", "/brokers", "/appointed",
                 "/collected", "/monthlycollected", "/monthlycollectedt"}


def handle_command(text, chat_id, cfg, tg, state, caches, thread_id=None):
    import reports
    cmd = text.strip().split()[0].lower().split("@")[0]
    if cmd in SLOW_COMMANDS:
        # Show "typing…" straight away; the reports take a few seconds.
        p = {"chat_id": chat_id, "action": "typing"}
        if thread_id:
            p["message_thread_id"] = thread_id
        tg_api("sendChatAction", tg, p)
    try:
        if cmd in ("/start", "/help"):
            send(tg, HELP, chat_id, thread_id)
        elif cmd in ("/daily", "/today"):
            send(tg, reports.report(cfg, "daily", caches), chat_id, thread_id)
        elif cmd in ("/weekly", "/week"):
            send(tg, reports.report(cfg, "weekly", caches), chat_id, thread_id)
        elif cmd in ("/monthly", "/month"):
            send(tg, reports.report(cfg, "monthly", caches), chat_id, thread_id)
        elif cmd == "/yesterday":
            send(tg, reports.report(cfg, "daily", caches, previous=True), chat_id, thread_id)
        elif cmd == "/lastweek":
            send(tg, reports.report(cfg, "weekly", caches, previous=True), chat_id, thread_id)
        elif cmd == "/lastmonth":
            send(tg, reports.report(cfg, "monthly", caches, previous=True), chat_id, thread_id)
        elif cmd == "/deals":
            send_long(tg, cmd_deals(cfg, caches, " ".join(text.strip().split()[1:])),
                      chat_id, thread_id)
        elif cmd == "/pipeline":
            send(tg, cmd_pipeline(cfg, caches), chat_id, thread_id)
        elif cmd in ("/quotes", "/leaderboard"):
            send_long(tg, cmd_quotes(cfg, caches), chat_id, thread_id)
        elif cmd in ("/closed", "/won"):
            send_long(tg, cmd_closed(cfg, caches), chat_id, thread_id)
        elif cmd in ("/bymonth", "/growth"):
            send_long(tg, cmd_bymonth(cfg, caches), chat_id, thread_id)
        elif cmd in ("/byweek", "/weekly_growth"):
            send_long(tg, cmd_byweek(cfg, caches), chat_id, thread_id)
        elif cmd in ("/broker", "/brokers"):
            send_long(tg, cmd_broker(cfg, caches), chat_id, thread_id)
        elif cmd == "/collected":
            send_long(tg, cmd_collected(cfg, caches), chat_id, thread_id)
        elif cmd in ("/monthlycollected", "/monthlycollectedt"):
            send_long(tg, cmd_monthlycollected(cfg, caches), chat_id, thread_id)
        elif cmd == "/appointed":
            send_long(tg, cmd_appointed(cfg, caches), chat_id, thread_id)
        elif cmd == "/chatid":          # undocumented, for adding a group
            send(tg, f"Chat id: <code>{chat_id}</code>"
                 + (f" · topic <code>{thread_id}</code>" if thread_id else ""),
                 chat_id, thread_id)
        elif not str(chat_id).startswith("-"):
            # Unknown command: answer in a one-to-one chat, but stay quiet in a
            # group, where it would just be noise alongside the other bots.
            send(tg, f"I don't know <code>{html.escape(cmd)}</code>.\n\n" + HELP,
                 chat_id, thread_id)
        else:
            return
        log(f"answered {cmd} for {chat_id}")
    except tw.TwentyError as e:
        send(tg, f"Twenty API error: {html.escape(str(e))}", chat_id, thread_id)


def drain_commands(*a, **k):
    """BOT_NO_COMMANDS=1: a notify-only instance (e.g. the Mac watching the new
    Twenty) must not read Telegram updates, or it fights the hosted bot for
    getUpdates. It just waits out the interval instead."""
    if os.environ.get("BOT_NO_COMMANDS"):
        time.sleep(max(1, int(k.get("wait") or 15)))
        return
    return _drain_commands(*a, **k)


_OFFSET_CHECKED = []


def _drain_commands(cfg, tg, state, caches, wait=0):
    """Answer queued Telegram commands. The offset is persisted so a `once`
    run never replays a command it has already answered."""
    offset = load_json(OFFSET_FILE, {}).get("offset", 0)
    allowed = set(chat_ids(tg))
    if not _OFFSET_CHECKED:
        # A saved offset ahead of Telegram's update ids (ids can jump, and the
        # cache can restore an old run's file) makes getUpdates return nothing
        # forever: every command goes unanswered with no error. Peek at what
        # Telegram still holds unconfirmed and drop a saved offset past it.
        _OFFSET_CHECKED.append(True)
        peek = tg_api("getUpdates", tg, {"offset": 0, "timeout": 0, "limit": 100}, timeout=25)
        ids = [u["update_id"] for u in (peek or {}).get("result", []) or []]
        if ids and offset > max(ids) + 1:
            log(f"telegram offset {offset} is past pending updates {min(ids)}-{max(ids)}; resetting")
            offset = min(ids)
    d = tg_api("getUpdates", tg, {"offset": offset, "timeout": wait}, timeout=wait + 25)
    if _OFFSET_CHECKED and len(_OFFSET_CHECKED) == 1:
        _OFFSET_CHECKED.append(True)
        log(f"command loop: first getUpdates ok (offset {offset}, {len((d or {}).get('result') or [])} updates)")
    for u in (d or {}).get("result", []) or []:
        offset = u["update_id"] + 1
        msg = u.get("message") or u.get("channel_post") or {}
        text = msg.get("text") or ""
        chat = str((msg.get("chat") or {}).get("id") or "")
        thread = msg.get("message_thread_id")  # set in forum-group topics
        if not text.startswith("/"):
            continue
        head = text.split()[0]
        if "@" in head and head.split("@", 1)[1].lower() != me_username(tg):
            continue                     # addressed to a different bot
        cmd = head.lower().split("@")[0]
        owner = chat == str(tg.get("chat_id"))
        if cmd == "/pin" and owner:
            # Owner approves a /here request: /pin <chat_id> [topic_id]
            parts = text.split()
            if len(parts) < 2:
                send(tg, "Usage: <code>/pin &lt;chat_id&gt; [topic_id]</code>", chat)
                continue
            set_home(tg, parts[1], parts[2] if len(parts) > 2 else None)
            allowed = set(chat_ids(tg))
            send(tg, "\U0001F4CC Pinned. Deal pings now post only in that "
                 + ("topic." if len(parts) > 2 else "chat."), chat)
            send(tg, "\U0001F4CC Deal pings will post here from now on.",
                 parts[1], parts[2] if len(parts) > 2 else None)
            continue
        if cmd == "/unpin" and owner:
            data = load_json(TG_FILE, {})
            data.pop("home", None)
            save_json(TG_FILE, data)
            os.chmod(TG_FILE, 0o600)
            tg.pop("home", None)
            send(tg, "Unpinned. Pings go back to every listed chat.", chat)
            continue
        if cmd == "/here":
            if str(chat).startswith("-") and "@" not in head:
                # Bare /here in a group is ambiguous: every bot present receives
                # it. Make the sender name the bot they mean.
                send(tg, "In a group, address me directly: "
                         f"<code>/here@{me_username(tg)}</code>", chat, thread)
                continue
            if chat in allowed:
                set_home(tg, chat, thread)
                allowed = set(chat_ids(tg))
                send(tg, "\U0001F4CC Pinned to this " + ("topic" if thread else "chat")
                     + ". Deal pings post here, and I'll ignore other topics.",
                     chat, thread)
            else:
                # Unknown group: ask the owner rather than leak deals to it.
                title = (msg.get("chat") or {}).get("title") or chat
                send(tg, f"\U0001F512 <b>{html.escape(title)}</b> asked for deal pings"
                     + (f" in topic {thread}" if thread else "")
                     + f".\nReply <code>/pin {chat}" + (f" {thread}" if thread else "")
                     + "</code> to approve.")
                send(tg, "Asked the owner to approve this topic.", chat, thread)
            continue
        # The owner's DM is private, so it can always read reports.
        if off_home(tg, chat, thread) and not owner:
            log(f"ignoring {cmd} from outside the pinned topic ({chat}/{thread})")
            continue
        if allowed and chat not in allowed:
            log(f"ignoring command from unlisted chat {chat}")
            tg_api("sendMessage", tg, {"chat_id": chat,
                                       "text": f"This chat ({chat}) isn't on the allow list."})
            continue
        handle_command(text, chat, cfg, tg, state, caches, thread)
    save_json(OFFSET_FILE, {"offset": offset})


# ---------------------------------------------------------------------- main
def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "serve"
    preflight()
    cfg = load_config()
    tg = tg_config()
    state = load_json(STATE_FILE, {})
    # Stage values remembered under a since-renamed name (see tw.STAGE_ALIASES)
    # would otherwise read as a move back on the next poll.
    for rec in state.values():
        if isinstance(rec, dict) and rec.get("stage") in tw.STAGE_ALIASES:
            rec["stage"] = tw.STAGE_ALIASES[rec["stage"]]
    caches = ({}, {})
    # Moving to another Twenty workspace: deals the bot has never seen there
    # are recorded silently on the first poll instead of announced as new.
    ws_file = os.path.join(os.path.dirname(STATE_FILE), "workspace.json")
    ws_now = tw.BASE + "|" + tw.TEAM_ID
    ws_was = load_json(ws_file, {}).get("workspace")
    if ws_was != ws_now:
        if state and (ws_was or tw.TEAM_ID):
            log(f"workspace changed to {ws_now}; re-seeding quietly")
            state.clear()
        save_json(ws_file, {"workspace": ws_now})

    if mode == "seed":
        poll_once(cfg, tg, state, caches, seed=True)
        return

    if mode == "report":
        import reports
        # "report weekly previous" = the last complete week (used by the Monday cron).
        send(tg, reports.report(cfg, sys.argv[2] if len(sys.argv) > 2 else "daily", caches,
                                previous="previous" in sys.argv[3:]))
        return

    if mode == "loop":
        # GitHub Actions: one run lives for RUN_SECONDS. Polling and Telegram
        # commands run on separate threads (as in serve), so a report never
        # delays a card and a poll never delays a reply.
        budget = int(os.environ.get("RUN_SECONDS") or 240)
        deadline = time.time() + budget
        log(f"loop: {budget}s budget, polling every {cfg['poll_seconds']}s")
        stats = {"polls": 0}

        def loop_poller():
            seed = not state
            while time.time() < deadline:
                started = time.time()
                try:
                    poll_once(cfg, tg, state, caches, seed=seed)
                    seed = False
                    stats["polls"] += 1
                    if stats["polls"] == 1:
                        warm_ctx(caches)
                    wait = cfg["poll_seconds"] - (time.time() - started)
                except tw.TwentyError as e:
                    log(f"poll failed: {e}")
                    key_alert(tg, e)
                    wait = 30
                except Exception:
                    log("poll crashed:\n" + traceback.format_exc())
                    wait = 30
                time.sleep(max(0.5, min(wait, deadline - time.time())))

        poller_t = threading.Thread(target=loop_poller, name="poller", daemon=True)
        poller_t.start()
        start_timeline_sync(cfg)
        beat = {"t": time.time(), "dumped": False}

        def cmd_watchdog():
            # Commands have hung silently before with the poller healthy: if a
            # drain makes no progress for 90s, dump every thread's stack once.
            import faulthandler
            while time.time() < deadline:
                time.sleep(15)
                if time.time() - beat["t"] > 90 and not beat["dumped"]:
                    beat["dumped"] = True
                    log("command loop stalled >90s; thread stacks:")
                    faulthandler.dump_traceback(file=sys.stdout, all_threads=True)
                    sys.stdout.flush()
        threading.Thread(target=cmd_watchdog, name="cmd-watchdog", daemon=True).start()
        log("command loop: starting")
        while time.time() < deadline and poller_t.is_alive():
            beat["t"] = time.time()
            try:
                drain_commands(cfg, tg, state, caches,
                               wait=max(1, min(25, int(deadline - time.time()))))
            except Exception:
                log("command loop error:\n" + traceback.format_exc())
                time.sleep(5)
        poller_t.join(timeout=60)
        # Let an in-flight side-job batch finish so its state is saved.
        if _SIDE_LOCK.acquire(timeout=60):
            _SIDE_LOCK.release()
        log(f"loop done: {stats['polls']} polls")
        return

    if mode == "once":
        try:
            poll_once(cfg, tg, state, caches, seed=not state)
        except tw.TwentyError as e:
            log(f"poll failed: {e}")
        drain_commands(cfg, tg, state, caches)
        return

    log(f"serve: watching {cfg.get('pipelines') or 'all pipelines'}, "
        f"every {cfg['poll_seconds']}s, {len(state)} deals in state")

    def poller():
        # Deal polling runs on its own thread so a slow poll never holds up a
        # command reply (replies used to queue behind each 6-9s poll).
        nonlocal cfg
        seed = not state
        warmed = False
        while True:
            wait = cfg["poll_seconds"]
            try:
                poll_once(cfg, tg, state, caches, seed=seed)
                if not warmed:
                    warm_ctx(caches)
                    warmed = True
                seed = False
                cfg = load_config()
            except tw.TwentyError as e:
                log(f"poll failed: {e}")
                key_alert(tg, e)
                wait = max(cfg["poll_seconds"], 120)
            except Exception:
                log("poll crashed:\n" + traceback.format_exc())
                wait = max(cfg["poll_seconds"], 120)
            time.sleep(wait)

    threading.Thread(target=poller, name="poller", daemon=True).start()
    start_timeline_sync(cfg)
    while True:
        try:
            drain_commands(cfg, tg, state, caches, wait=25)
        except Exception:
            log("command loop error:\n" + traceback.format_exc())
            time.sleep(5)


if __name__ == "__main__":
    main()
