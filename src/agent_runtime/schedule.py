"""A campaign that sends itself (campaign page, Schedule): the user approves the whole sequence once, says when, and the app
sends each step to each person when it is due, for as long as the app is running.

One approval covers exactly the messages it was given for: a hash of them is kept (Campaign.digest), and a campaign that
changed since is paused, not sent. Before every follow-up the person's reply is looked for, and one who answered, bounced or
opted out gets nothing more. The same generator (timeline) decides what goes out next and draws the forecast the user sees, so
the two cannot differ. All of a user's campaigns share one mailbox, so they are planned together.
"""

import asyncio
import hashlib
import heapq
import itertools
import json
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock
from types import SimpleNamespace
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from loguru import logger
from pydantic import AfterValidator, BaseModel, Field, model_validator

from src.agent_runtime import clicks, creatives, delivery, designs, leads, postcards, prefs, sender, watcher
from src.agent_runtime.tools import artifacts, campaign
from src.configs.datetime_utils import dt
from src.database import (
    claim_send, drop_claim, find_artifacts, get_schedule, list_claims, list_creatives, list_schedules, list_suppressed, save_schedule, set_schedule,
)

TICK_SECONDS = 30
LOOK_AGAIN = timedelta(minutes=10)  # at the latest, a running campaign is read again: it may have been edited, or people opted out
RETRY = timedelta(minutes=15)
MAX_FAILS = 3  # tries in a row the mail service refuses or drops before the campaign is paused
UNSURE = timedelta(minutes=2)  # a send with no answer may still be under way for this long
SERVICE_GAP = timedelta(seconds=2)  # a sending service or a printer needs no pause between two people, only not all at once
DAY = timedelta(hours=24, seconds=1)
KIND = {"email": "email", "direct_mail": "postcard"}  # the channels the schedule sends; calls stay with the user
STATE_ZONES = {  # the zone most of a state's people live in
    "America/New_York": "CT DC DE FL GA IN KY MA MD ME MI NC NH NJ NY OH PA RI SC VA VT WV",
    "America/Chicago": "AL AR IA IL KS LA MN MO MS ND NE OK SD TN TX WI", "America/Denver": "CO ID MT NM UT WY", "America/Phoenix": "AZ",
    "America/Los_Angeles": "CA NV OR WA", "America/Anchorage": "AK", "Pacific/Honolulu": "HI",
}
ZONE_OF = {state: zone for zone, states in STATE_ZONES.items() for state in states.split()}


def _zone(name: str) -> str:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as e:
        raise ValueError(f"Unknown time zone: {name}") from e
    return name


class Settings(BaseModel):
    """What the user sets on the Schedule tab."""

    type: Literal["prospects", "opted_in"] = "prospects"  # opted_in: customers and people who agreed to hear from the user
    consent: bool = False  # the user's own word that they did; without it an opted_in campaign is not started
    service: Literal["gmail", "resend"] = "gmail"  # what emails go out through (delivery.py); postcards go through lob
    service_from: Annotated[str, Field(max_length=200, pattern=r"^([^@\s]+@[^@\s]+\.[^@\s]+)?$")] = ""  # resend only: the address they come from
    start: date = Field(default_factory=date.today)
    weekdays: Annotated[list[Annotated[int, Field(ge=1, le=7)]], Field(min_length=1, max_length=7)] = [1, 2, 3, 4, 5]  # 1 Monday to 7 Sunday
    opens: clock = clock(9)
    closes: clock = clock(17)
    timezone: Annotated[str, AfterValidator(_zone)] = "America/New_York"
    recipient_time: bool = False  # the hours are each person's own, from their US state; one without a state keeps `timezone`
    gap_minutes: int = Field(5, ge=1, le=240)  # between two emails from the mailbox
    daily_cap: int = Field(25, ge=1, le=100_000)  # emails a day through this service, across every campaign

    @model_validator(mode="after")
    def _hours(self):
        if self.closes <= self.opens:
            raise ValueError("The sending hours must end after they start")
        if self.service == "gmail" and self.daily_cap > 2000:
            raise ValueError("Gmail lets a mailbox send at most 2,000 emails a day")
        return self


@dataclass
class Step:
    n: int
    day: int  # days after the person's first message
    lane: str  # the service it goes out through
    m: dict[str, Any]  # the finished message (creatives.message)


@dataclass
class Person:
    to: str
    row: dict[str, Any]
    zone: str
    steps: list[Step]  # still to go, in order
    last: tuple[datetime, int] | None = None  # when the latest step went out, and its day
    history: dict[str, Any] = field(default_factory=dict)


@dataclass
class Campaign:
    plan_id: str
    chat_id: str
    settings: Settings
    ctx: SimpleNamespace
    title: str
    brief: dict[str, Any]
    saved: dict[str, Any]  # the user's email designs
    assets: dict[str, dict]
    people: list[Person] = field(default_factory=list)
    held: Counter = field(default_factory=Counter)  # people who get nothing, by why
    listed: list[tuple[str, dict[str, Any], str]] = field(default_factory=list)  # everyone once: address, contact row, why they get nothing
    no_card: Counter = field(default_factory=Counter)  # people who get no postcard but the rest, by why
    steps: dict[int, dict[str, Any]] = field(default_factory=dict)  # per step: channel, role, day, total, sent
    replied: int = 0
    bounced: int = 0
    results: Counter = field(default_factory=Counter)  # emails the sending service says were delivered, opened, clicked
    unsure: bool = False  # someone is held only because a check could not be made just now
    digest: str = ""
    problems: list[str] = field(default_factory=list)


# ---- When a message may go out ---------------------------------------------------


def next_open(t: datetime, zone: str, s: Settings) -> datetime:
    """The first moment from t on that is inside the campaign's days and hours."""
    tz = ZoneInfo(zone)
    local = t.astimezone(tz)
    for i in range(8):
        day = local.date() + timedelta(days=i)
        if day.isoweekday() in s.weekdays:
            opens, closes = (datetime.combine(day, at, tz) for at in (s.opens, s.closes))
            if i or local < closes:
                return max(local, opens)
    raise AssertionError("a week has every weekday")


@dataclass
class Lane:
    """One service: what it sent lately (oldest first), and the daily limit all campaigns share (0: none)."""

    cap: int
    sent: list[datetime]

    def free(self, gap: timedelta) -> datetime:
        at = self.sent[-1] + gap if self.sent else datetime.min.replace(tzinfo=UTC)
        return max(at, self.sent[-self.cap] + DAY) if self.cap and len(self.sent) >= self.cap else at


@dataclass
class Send:
    at: datetime
    campaign: Campaign
    person: Person
    step: Step


@dataclass
class _Queue:
    """People of one campaign waiting for the same service in the same time zone, the longest waiting first."""

    campaign: Campaign
    zone: str
    lane: str
    first: bool  # their first message; a follow-up goes before it
    waiting: list = field(default_factory=list)


def timeline(campaigns: list[Campaign], lanes: dict[str, Lane], now: datetime) -> Iterator[Send]:
    """Every message still to go, in the order and at the time it goes out if nobody answers. Uses `lanes` up."""
    queues: dict[tuple, _Queue] = {}
    order = itertools.count()

    def wait(c: Campaign, p: Person, i: int, last: tuple[datetime, int] | None) -> None:
        tz, step = ZoneInfo(p.zone), p.steps[i]
        # whole days, so a follow-up is not pushed a day on because the message before it went out late in the afternoon
        day = c.settings.start if last is None else last[0].astimezone(tz).date() + timedelta(days=max(1, step.day - last[1]))
        q = queues.setdefault((c.plan_id, p.zone, step.lane, last is None), _Queue(c, p.zone, step.lane, last is None))
        heapq.heappush(q.waiting, (datetime.combine(day, clock(0), tz), next(order), p, i))

    for c in campaigns:
        for p in c.people:
            if p.steps:
                wait(c, p, 0, p.last)
    while True:
        best = None
        for q in queues.values():
            if not q.waiting:
                continue
            s = q.campaign.settings
            gap = timedelta(minutes=s.gap_minutes) if q.lane == "gmail" else SERVICE_GAP
            at = next_open(max(now, q.waiting[0][0], lanes[q.lane].free(gap)), q.zone, s)
            if best is None or (at, q.first) < best[:2]:
                best = (at, q.first, q)
        if best is None:
            return
        at, _, q = best
        _, _, person, i = heapq.heappop(q.waiting)
        lanes[q.lane].sent.append(at.astimezone(UTC))
        step = person.steps[i]
        if i + 1 < len(person.steps):
            wait(q.campaign, person, i + 1, (at, step.day))
        yield Send(at, q.campaign, person, step)


async def lanes_of(user_id: str, caps: dict[str, int] | None = None) -> dict[str, Lane]:
    """What the user's campaigns sent through each service in the last day, from every send log; caps: daily limits not saved yet."""
    sending = await prefs.get(user_id, "sending")
    lanes = {s: Lane((caps or {}).get(s, sending[leads.CAPS[s]] if s in leads.CAPS else 0), []) for s in delivery.NAMES}
    since = (dt.now() - DAY).isoformat()
    for record in await find_artifacts(user_id, "", "send_log", 2000):
        for r in leads._rows(record["path"]):
            if r.get("status") == "sent" and str(r.get("at") or "") >= since:
                lanes[r.get("service") or "gmail"].sent.append(datetime.fromisoformat(r["at"]))
    for lane in lanes.values():
        lane.sent.sort()
    return lanes


# ---- Who gets what ---------------------------------------------------------------


async def load(user_id: str, chat_id: str, plan_id: str, s: Settings) -> Campaign:
    """The campaign as it stands now: the finished messages each person still gets, and why the others get none.
    Raises FileNotFoundError when the plan or its contact list is gone."""
    record, plan = await artifacts.load_record(chat_id, plan_id)
    ctx = watcher.context(record, user_id)
    meta = plan.get("meta") or {}
    if not meta.get("audience_artifact_id"):
        raise FileNotFoundError("This campaign has no contact list yet")
    rows = (await artifacts.find(ctx, meta["audience_artifact_id"]))[0]["rows"]
    c = Campaign(plan_id, chat_id, s, ctx, record["title"], meta.get("brief") or {}, await prefs.get(user_id, "email_designs"),
                 {a["id"]: a for a in await list_creatives(chat_id, plan_id)})
    history = await campaign._history(ctx, plan_id)
    suppressed, written = await leads.sets(user_id, chat_id)
    await leads.settle(chat_id, rows)
    if s.type == "opted_in":  # the user's own list: no finder checked it
        await leads.check(rows)
    own = await sender.own_domains(user_id) | {s.service_from.rsplit("@", 1)[-1].lower()} - {""}
    facts = {"history": history, "suppressed": suppressed, "written": written, "proven": await leads.proven(chat_id), "own": own,
             "shared": await leads.passed_shared(chat_id)}
    await asyncio.to_thread(_fill, c, plan, rows, facts)  # a long list takes a moment, and the app goes on meanwhile
    return c


def _fill(c: Campaign, plan: dict[str, Any], rows: list[dict[str, Any]], facts: dict[str, Any]) -> None:
    s, digest, resort, seen, used, doubled, cards = c.settings, hashlib.sha256(), leads.last_resorts(rows), set(), set(), False, False
    for row in rows:
        steps = sorted((x for x in creatives.steps_for(plan, row) if (x.get("channel") or "email") in KIND), key=lambda x: int(x.get("step") or 1))
        doubled |= len({int(x.get("step") or 1) for x in steps}) < len(steps)
        to, ready, wrong, no_card = leads.email_of(row), [], [], []
        for x in steps:
            m = creatives.message(x, row, c.brief, c.assets, c.saved)
            step = Step(int(x.get("step") or 1), int(x.get("send_after_days") or 0), "lob" if m["channel"] == "direct_mail" else s.service, m)
            digest.update(json.dumps([to, step.n, step.day, m["channel"], m["to"], m["subject"], m["body"], m["template_id"], m["attachments"], m["inline_image"],
                                      (c.assets.get(m["inline_image"]) or {}).get("url"), postcards.address(row)[0] if step.lane == "lob" else None], default=str).encode())
            total = c.steps.setdefault(step.n, {"step": step.n, "channel": m["channel"], "role": x.get("role") or "", "day": step.day, "total": 0, "sent": 0})
            issues = creatives.blocking(m["issues"])
            if step.lane == "lob":
                cards = True
                for i in issues:  # wrong with the card itself, not with this person's address: it would be left out for everyone
                    if i.startswith("postcard:") and i not in postcards.address(row)[1] and (line := f"Step {step.n}, the {i}") not in c.problems:
                        c.problems.append(line)
                if issues:  # no card, but the emails still go
                    no_card += issues[:1]
                    continue
            else:
                used.add(m["template_id"])
                if m["to"].lower() != to:
                    issues.append("the step names another address than the contact's")
                if leads.is_shared(to) and to not in facts["shared"]:
                    issues.append("shared or role inbox")
                if s.service != "gmail" and not m["subject"].strip():
                    issues.append("an email with no subject")
                issues += leads.send_problems([to], m["subject"], designs.plain(m["body"]), set(), facts["own"], {to})
                wrong += issues
            ready.append((step, total))
        h = facts["history"].get(to) or {}
        verdict, why = leads.gate(row, facts["suppressed"], facts["written"], facts["proven"], resort, s.type == "opted_in")
        sent = {int(n): datetime.fromisoformat(at) for n, at in (h.get("sent_at") or {}).items() if n is not None}
        if to and to in seen:
            c.held["listed twice"] += 1
            continue
        seen.add(to)
        for step, total in ready:
            total["sent"] += step.n in sent
        c.results.update(name for m in (h.get("mails") or {}).values() for name in ("delivered", "opened", "clicked")
                         if delivery.RANK[name] <= delivery.RANK.get(m["event"], 0) < delivery.RANK["bounced"])
        stopped = h.get("bounced") or h.get("replied")
        c.listed.append((to, row, (why or wrong[0]) if not stopped and (verdict != "pass" or wrong) else ""))
        if h.get("bounced"):
            c.bounced += 1
        elif h.get("replied"):
            c.replied += 1
        elif verdict != "pass" or wrong:
            c.held[why or wrong[0]] += 1
            c.unsure |= why.endswith("unchecked") and s.type == "opted_in"
        else:
            c.no_card.update(no_card)
            days = {step.n: step.day for step, _ in ready}
            left = [step for step, _ in ready if step.n > max(sent, default=-1) and step.n not in h.get("skipped", ())]
            for step in left:
                c.steps[step.n]["total"] += 1
            zone = ZONE_OF.get(postcards.state_of(row), s.timezone) if s.recipient_time else s.timezone
            last = (sent[max(sent)], days.get(max(sent), 0)) if sent else None
            c.people.append(Person(to, row, zone, left, last, h))
    for total in c.steps.values():
        total["total"] += total["sent"]
    looks = [t for t in (designs.pick(c.saved, i) for i in used if i) if t]
    digest.update(json.dumps([sorted(looks, key=lambda t: t["id"]), c.saved["brand"] if looks or cards else None,
                              [c.brief.get(k) for k in creatives.SENDER_TOKENS]], default=str).encode())
    c.digest = digest.hexdigest()
    if doubled:
        c.problems.append("Two steps for the same people have the same number, so their order is not known")
    for t in looks:
        if wrong := leads.send_problems([], "", creatives.render(designs.words(t, c.saved["brand"]), {}, c.brief)[0], set()):
            c.problems.append(f"Design {t['name']}: {'; '.join(wrong)}")


async def _account_problems(user_id: str, c: Campaign, bounced: str) -> tuple[list[str], list[str]]:
    """(what stops the campaign, what the user should know) about the accounts it goes out through."""
    s, stops, notes = c.settings, [], []
    used = {x.lane for p in c.people for x in p.steps}
    try:
        connected = await delivery.accounts(user_id)
    except RuntimeError as e:
        return [str(e)], []
    except Exception as e:
        logger.warning(f"[schedule] could not read the connected accounts: {e}")
        return ["Could not check which mail services are connected. Try again in a moment."], []
    stops += [f"{delivery.NAMES[lane]} is not connected. Connect it in Settings, Connections." for lane in sorted(used - connected.keys())]
    if s.type == "opted_in" and not s.consent:
        stops.append("Confirm that these people agreed to get marketing emails from you")
    if s.service == "resend":
        if s.type == "prospects":
            stops.append("Resend does not allow email to people who have not opted in, and closes accounts for it. Send to prospects from your mailbox")
        if not s.service_from:
            stops.append("Say which address the emails come from")
        elif "resend" in connected and (verified := await delivery.domains(user_id)) is not None and s.service_from.rsplit("@", 1)[-1].lower() not in verified:
            stops.append(f"{s.service_from.rsplit('@', 1)[-1]} is not verified at Resend" + (f" (verified: {', '.join(verified)})" if verified else ". Add your domain there first"))
        if "gmail" not in connected:  # replies land in a mailbox the app cannot read
            line = "Replies cannot be seen: connect the Gmail account they go to"
            (notes if clicks.base() else stops).append(f"{line}, or people who answer or ask to be left alone keep getting emails")
    elif "gmail" in connected:
        notes += [w for w in await sender.warnings(user_id) if w != bounced]
    if "gmail" in connected and not (await prefs.get(user_id, "inbox"))["watch"]:
        notes.append("Reply watching is off (Settings, Team & Inbox). A reply still stops that person's next emails, but you are only told of it when the next one was due")
    if not clicks.base() and any("http" in x.m["body"] for p in c.people[:1] for x in p.steps):
        notes.append("Clicks are not counted: this app has no public address")
    return stops, notes


async def planned(user_id: str, c: Campaign) -> tuple[list[Send], int]:
    """What the campaign still sends and when, planned together with the user's other running campaigns; and how many those are."""
    s, plan_id, others = c.settings, c.plan_id, []
    for row in await list_schedules(user_id=user_id, status="active"):
        if row["plan_id"] != plan_id:
            try:
                others.append(await load(user_id, row["chat_id"], row["plan_id"], Settings(**row["settings"])))
            except FileNotFoundError:
                continue  # the sender pauses it and says so
    lanes = await lanes_of(user_id, {s.service: s.daily_cap})
    return await asyncio.to_thread(lambda: [x for x in timeline([c, *others], lanes, dt.now()) if x.campaign is c]), len(others)


async def forecast(user_id: str, chat_id: str, plan_id: str, s: Settings, running: bool = False) -> dict[str, Any]:
    """What the campaign does with these settings."""
    c = await load(user_id, chat_id, plan_id, s)
    bounced = await leads.bounce_stop(user_id)
    stops, notes = await _account_problems(user_id, c, bounced)
    sends, others = await planned(user_id, c)
    if not sends and not running:
        stops.insert(0, "Everyone has had every step already" if c.people else "There is nobody to send to")
    kinds = Counter(x.step.lane for x in sends)
    return {
        "digest": c.digest, "problems": c.problems + stops, "warnings": notes, "bounce_stop": bounced.split(": ")[0],
        "people": len({x.person.to for x in sends}), "emails": sum(n for lane, n in kinds.items() if lane != "lob"), "postcards": kinds["lob"],
        "postcard_price": postcards.LIST_PRICE, "starts": sends[0].at if sends else None, "ends": sends[-1].at if sends else None,
        "next": [{"at": x.at, "to": x.person.to, "name": leads._named(x.person.row) or creatives.field(x.person.row, "first_name"), "step": x.step.n,
                  "channel": x.step.m["channel"], "subject": x.step.m["subject"]} for x in sends[:5]],
        "held": [{"why": w, "people": n} for w, n in c.held.most_common()], "no_card": [{"why": w, "people": n} for w, n in c.no_card.most_common()],
        "steps": [c.steps[n] for n in sorted(c.steps)], "replied": c.replied, "bounced": c.bounced, "results": c.results, "others": others,
    }


# ---- What the user does with it ----------------------------------------------------


async def current(user_id: str, plan_id: str) -> tuple[dict[str, Any] | None, Settings]:
    """The campaign's schedule if it has one, and the settings to show: its own, else the defaults."""
    if row := await get_schedule(plan_id):
        return row, Settings(**row["settings"])
    sending = await prefs.get(user_id, "sending")
    return None, Settings(daily_cap=sending["daily_cap"] or 25, service_from=sending["service_from"])


_asked: dict[str, float] = {}


async def refresh(user_id: str, chat_id: str, plan_id: str) -> None:
    """Ask the sending service what became of this campaign's emails, at most once a minute, for the page that shows it."""
    if time.monotonic() - _asked.get(plan_id, -60) < 60:
        return
    try:
        record, _ = await artifacts.load_record(chat_id, plan_id)
        ctx = watcher.context(record, user_id)
        sent = [datetime.fromisoformat(at) for h in (await campaign._history(ctx, plan_id)).values() if h["mails"] for at in h["sent_at"].values()]
        if sent:
            _asked[plan_id] = time.monotonic()
            await campaign.record_events(ctx, plan_id, {e["id"]: e.get("last_event") or "" async for e in delivery.emails(user_id, min(sent) - timedelta(minutes=5))})
    except Exception as e:  # the page shows what is known
        logger.warning(f"[schedule] could not ask what became of {plan_id}'s emails: {e}")


async def approve(user_id: str, chat_id: str, plan_id: str, s: Settings, digest: str) -> dict[str, Any]:
    """Start the campaign on these settings. digest: the forecast the user approved. Raises ValueError with what stops it."""
    row = await get_schedule(plan_id)
    if row and row["status"] == "active":
        raise ValueError("This campaign is running. Pause it to change it.")
    plan = await forecast(user_id, chat_id, plan_id, s)
    if plan["problems"]:
        raise ValueError(". ".join(plan["problems"]))
    if plan["digest"] != digest:
        raise ValueError("The campaign changed while you were looking at it. Check it again, then approve.")
    s = s.model_copy(update={"start": max(s.start, datetime.now(ZoneInfo(s.timezone)).date())})
    record, payload = await artifacts.load_record(chat_id, plan_id)
    for step in payload["rows"]:
        if (step.get("channel") or "email") in KIND:
            step["status"] = "approved"
    meta = payload.setdefault("meta", {})
    meta["rev"] = int(meta.get("rev") or 0) + 1
    await artifacts.save_payload(record, payload)
    sending = await prefs.get(user_id, "sending")
    await prefs.put(user_id, "sending", {**sending, leads.CAPS[s.service]: min(s.daily_cap, 2000) if s.service == "gmail" else s.daily_cap,
                                         "service_from": s.service_from or sending["service_from"]})
    await save_schedule({"plan_id": plan_id, "chat_id": chat_id, "user_id": user_id, "settings": s.model_dump(mode="json"), "status": "active", "digest": digest,
                         "note": "", "fails": 0, "wait_until": "", "approved_at": dt.now_iso()})
    _next.pop(user_id, None)
    return plan


async def act(user_id: str, plan_id: str, action: Literal["pause", "resume", "stop"]) -> None:
    """Pause, resume or stop; raises ValueError when the campaign is not in a state for it."""
    row = await get_schedule(plan_id)
    if not row or row["user_id"] != user_id:
        raise ValueError("This campaign has no schedule")
    if action == "resume":
        c = await load(user_id, row["chat_id"], plan_id, Settings(**row["settings"]))
        if row["status"] != "paused" or c.digest != row["digest"]:
            raise ValueError("The campaign changed since you approved it. Check it, then approve it again.")
    elif row["status"] not in ("active", "paused"):
        raise ValueError(f"This campaign is {row['status']} already")
    await set_schedule(plan_id, status={"pause": "paused", "resume": "active", "stop": "stopped"}[action], note="", fails=0, wait_until="")
    _next.pop(user_id, None)


# ---- The sender ---------------------------------------------------------------------

_next: dict[str, datetime] = {}  # when each user's next message is due, so a tick with nothing to do reads no files
_busy: set[str] = set()


async def _pause(plan_id: str, why: str) -> None:
    if await set_schedule(plan_id, only_if="active", status="paused", note=why):
        logger.warning(f"[schedule] {plan_id} paused: {why}")


async def _failed(plan_id: str, why: str) -> None:
    """The mail service did not take it: try again in a while, and pause after a few tries in a row."""
    row = await get_schedule(plan_id)
    if not row or row["status"] != "active":
        return
    if row["fails"] + 1 >= MAX_FAILS:
        return await _pause(plan_id, f"{why} (tried {MAX_FAILS} times)")
    logger.warning(f"[schedule] {plan_id} waits: {why}")
    await set_schedule(plan_id, only_if="active", fails=row["fails"] + 1, note=why, wait_until=(dt.now() + RETRY).isoformat())


async def _reconcile(claims: list[dict[str, Any]]) -> set[str]:
    """Settle the sends the app never heard back about: log the ones that did go out, free the others. Returns the users with
    one still open: nothing more is sent for them until it is known."""
    waiting = set()
    for claim in claims:
        if dt.now() - datetime.fromisoformat(claim["claimed_at"]) < UNSURE:
            waiting.add(claim["user_id"])
            continue
        try:
            record, _ = await artifacts.load_record(claim["chat_id"], claim["plan_id"])
            ctx = watcher.context(record, claim["user_id"])
            known = claim["step"] in ((await campaign._history(ctx, claim["plan_id"])).get(claim["recipient"]) or {"sent_at": {}})["sent_at"]
            if not known and (found := await delivery.find(claim["user_id"], claim)):
                await campaign.record(ctx, claim["plan_id"], {"to": claim["recipient"], "step": claim["step"], "status": "sent", "at": claim["claimed_at"],
                                                              "service": claim["service"], "subject": claim["subject"], **found})
        except FileNotFoundError:
            pass  # the campaign is gone, nothing of it is sent again
        except Exception as e:
            logger.warning(f"[schedule] cannot tell yet whether {claim['plan_id']} step {claim['step']} went out: {e}")
            waiting.add(claim["user_id"])
            await set_schedule(claim["plan_id"], only_if="active", note=f"Waiting to find out whether the last message went out: {e}")
            continue
        await drop_claim(claim["plan_id"], claim["step"], claim["recipient"])
    return waiting


async def _clear(c: Campaign, p: Person) -> bool:
    """Before a follow-up: whether this person has neither answered nor become unreachable. What is found is recorded, as the
    reply watcher does."""
    try:
        if "gmail" in await delivery.accounts(c.ctx.user_id):
            async with campaign.reading[c.plan_id]:
                found = await campaign.fetch_replies(c.ctx, c.plan_id, only=p.to)
                if found["errors"]:
                    await _failed(c.plan_id, f"Could not check for replies: {found['errors'][0]['error']}")
                    return False
                if found["replies"] or found["bounces"]:
                    await watcher.settle(c.ctx, c.plan_id, found)
                    return False
            now = (await campaign._history(c.ctx, c.plan_id)).get(p.to) or {}
            if now.get("replied") or now.get("bounced"):  # the watcher recorded it while this one waited its turn
                return False
        if mails := p.history.get("mails"):
            events = {m["id"]: await delivery.event(c.ctx.user_id, m["id"]) for m in mails.values() if m["id"]}
            if await campaign.record_events(c.ctx, c.plan_id, events):
                return False
            if "failed" in events.values():
                await _pause(c.plan_id, f"Resend could not send the last email to {p.to}: see why in your Resend account")
                return False
        elif c.settings.service == "gmail" and "gmail" not in await delivery.accounts(c.ctx.user_id):
            raise RuntimeError("Gmail is not connected. Connect it in Settings, Connections.")
    except Exception as e:
        await _failed(c.plan_id, str(e))
        return False
    return True


async def _deliver(c: Campaign, p: Person, step: Step, key: str) -> tuple[str, str]:
    """Hand one message to its service and log it: (sent, skipped, refused, waits or failed, why). An exception means nobody knows."""
    m = step.m
    if step.lane == "lob":
        front, back = postcards.sides(m, c.saved["brand"], c.brief, c.assets, clicks.base())
        try:
            result = await delivery.send_postcard(c.ctx.user_id, postcards.address(p.row)[0], front, back, key, f"{c.title}, step {step.n}")
        except RuntimeError as e:  # not connected
            return "failed", str(e)
        if result["successful"]:
            await campaign.record(c.ctx, c.plan_id, {"to": p.to, "step": step.n, "status": "sent", "service": "lob", "mail_id": result["data"]["id"],
                                                     "subject": m["subject"], "expected": result["data"]["expected"]})
            return "sent", ""
        if result["refused"]:  # this address: the person's other steps still go
            await campaign.record(c.ctx, c.plan_id, {"to": p.to, "step": step.n, "status": "skipped", "service": "lob", "reason": result["error"]})
            return "skipped", result["error"]
        return "refused" if result.get("account") else "failed", result["error"]

    from src.agent_runtime.tools import sales

    reply_to = await sender.mailbox(c.ctx.user_id)
    c.ctx.via = {"service": step.lane, "key": key, "from": c.settings.service_from, "from_name": c.brief.get("sender_name") or "", "reply_to": reply_to}
    tool = next(t for t in sales.build(c.ctx) if t.name == "gmail_send_email")
    args = {"to": p.to, "subject": m["subject"], "body": m["body"], "plan_id": c.plan_id, "step": step.n, "attachments": m["attachments"]}
    if m["inline_image"]:
        args["inline_image"] = m["inline_image"]
    if step.lane == "gmail" and p.history.get("thread_id"):
        args["thread_id"] = p.history["thread_id"]
    result = await tool.handler(args)
    return result.get("kind", "refused"), "" if result.get("kind") == "sent" else result["content"][0]["text"][:400]


async def _send(send: Send) -> bool:
    """Send one message that is due, with everything checked again; False when the plan has to be read again before the next."""
    c, p, step = send.campaign, send.person, send.step
    row = await get_schedule(c.plan_id)
    if not row or row["status"] != "active" or row["digest"] != c.digest:  # paused a moment ago, or approved anew since it was read
        return False
    if p.last and not await _clear(c, p):
        return False
    claim = {"plan_id": c.plan_id, "step": step.n, "recipient": p.to, "chat_id": c.chat_id, "user_id": c.ctx.user_id, "service": step.lane, "subject": step.m["subject"]}
    if not await claim_send(claim):
        return False  # under way already
    if step.n in ((await campaign._history(c.ctx, c.plan_id)).get(p.to) or {"sent_at": {}})["sent_at"]:
        await drop_claim(c.plan_id, step.n, p.to)
        return False
    try:
        kind, why = await _deliver(c, p, step, delivery.send_key(claim))
    except Exception as e:  # it may have gone out: the claim stays, and _reconcile finds out
        logger.exception(f"[schedule] {c.plan_id} step {step.n}: no answer")
        await _failed(c.plan_id, f"{delivery.NAMES[step.lane]} did not answer: {e}")
        return False
    await drop_claim(c.plan_id, step.n, p.to)
    if kind == "failed":
        await _failed(c.plan_id, why)
    elif kind == "waits":  # the daily limit, counted a moment differently
        await set_schedule(c.plan_id, only_if="active", wait_until=(dt.now() + LOOK_AGAIN).isoformat())
    elif kind == "refused" and p.to not in await list_suppressed(c.ctx.user_id):  # one who opted out this minute is simply left out
        await _pause(c.plan_id, why.removeprefix("Not sent: "))
    elif kind in ("sent", "skipped") and (row["fails"] or row["note"]):
        await set_schedule(c.plan_id, only_if="active", fails=0, note="", wait_until="")
    if kind == "sent":
        # what the next step of this person needs, when it is due in this same round
        p.last, p.history = (dt.now(), step.day), (await campaign._history(c.ctx, c.plan_id)).get(p.to) or {}
    return kind in ("sent", "skipped")


async def send_due(user_id: str, budget: float = 50) -> int:
    """Send what is due for one user, for at most `budget` seconds; returns how many messages went out."""
    if user_id in _busy or ((due := _next.get(user_id)) and dt.now() < due):
        return 0
    _busy.add(user_id)
    started, sent = time.monotonic(), 0
    _next[user_id] = dt.now() + LOOK_AGAIN
    try:
        campaigns = []
        for row in await list_schedules(user_id=user_id, status="active"):
            if row["wait_until"] and (until := datetime.fromisoformat(row["wait_until"])) > dt.now():
                _next[user_id] = min(_next[user_id], until)
                continue
            try:
                c = await load(user_id, row["chat_id"], row["plan_id"], Settings(**row["settings"]))
            except FileNotFoundError:
                await _pause(row["plan_id"], "The campaign or its contact list was deleted")
                continue
            if c.digest != row["digest"]:
                await _pause(row["plan_id"], "The campaign changed after you approved it. Check it, then approve it again")
            elif any(p.steps for p in c.people):
                campaigns.append(c)
            elif not c.unsure:
                await set_schedule(row["plan_id"], only_if="active", status="done", note="", wait_until="")
        for send in timeline(campaigns, await lanes_of(user_id), dt.now()):
            wait = (send.at - dt.now()).total_seconds()
            if wait > 5 or time.monotonic() - started > budget:
                _next[user_id] = min(send.at, _next[user_id])
                break
            await asyncio.sleep(max(0, wait))
            if not await _send(send):
                _next.pop(user_id, None)
                break
            sent += 1
        else:
            if campaigns:
                _next.pop(user_id, None)  # everything went out: the next round marks it done
    finally:
        _busy.discard(user_id)
    return sent


async def tick() -> int:
    """One round for everyone with a running campaign; returns how many messages went out."""
    waiting = await _reconcile(await list_claims())
    users = sorted({row["user_id"] for row in await list_schedules(status="active")} - waiting)
    results = await asyncio.gather(*(send_due(u) for u in users), return_exceptions=True)
    for user_id, r in zip(users, results):
        if isinstance(r, BaseException):
            logger.opt(exception=r).error(f"[schedule] a round failed for {user_id}")
    return sum(r for r in results if isinstance(r, int))


async def run_forever() -> None:
    """Started with the app."""
    while True:
        try:
            await tick()
        except Exception as e:
            logger.warning(f"[schedule] round failed: {e}")
        await asyncio.sleep(TICK_SECONDS)
