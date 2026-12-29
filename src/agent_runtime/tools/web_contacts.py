"""Email addresses from the companies' own websites, with no Data Axle credits: for the contacts Data Axle has no email for, and
for lists nobody wants to spend credits on. Keenable finds and reads the pages; a website it does not find is asked of
Anthropic's web search.

One call works through a whole saved list in code, so no agent reads pages row by row. The rules:
- an address counts only when a page of the company's own site prints it, at the site's domain or at one that carries the
  company's name. None is ever made up from a name pattern;
- it is the contact's own only when it fits their name. Otherwise the row gets the company's general inbox, and the lead gate
  decides whether that may be written to (leads.last_resorts);
- a website found by a search is the company's only when it prints the company's phone number, or its name and city (its city
  alone when both searches name it);
- what a page says never reaches the agent: only the address, where it is printed, and how the look-up went.
"""

import asyncio
import csv
import io
import os
import re
import unicodedata
from typing import Any
from urllib.parse import unquote

import httpx

from src.agent_runtime import creatives, leads
from src.agent_runtime.site import _domain
from src.agent_runtime.tools import artifacts, websearch
from src.agent_runtime.tools.artifacts import _error, _text
from src.agent_runtime.tools.context import ToolContext
from src.agent_runtime.tools.files import _resolve
from src.database import note_source_emails
from src.mcp_client.client import auth_headers
from src.mcp_client.config import in_mode, is_enabled

SERVER = "keenable"  # its switch and its key are the ones in Settings, Connections
# Its HTTP API, not its MCP server: the app's one MCP connection runs a call at a time, so a whole list would hold it for minutes
API = "https://api.keenable.ai/v1"
PERSONAS = ("contact_enricher",)
MODEL = "claude-haiku-5-5"  # reads the web search results: one short question a company
MAX_COMPANIES = 50  # per call; a longer list takes another call
AT_ONCE = 5
PAGES = 3  # pages read of a site, besides its home page
TIMEOUT_S = 45  # a page read live takes about 10 s
ONE_SITE = ("invalid_parameter", "private_url_not_allowed", "public_domain_requires_api_key")  # Keenable's errors about the site asked for, not about us
SITE_FIELDS = ("website", "webAddress", "web_address", "company_website", "domain", "company_domain")
# general inboxes to write to, best first; the other role inboxes (jobs, billing, press) are not for this
INBOXES = ("info", "contact", "hello", "office", "enquiries", "inquiries", "enquiry", "general", "mail", "team", "reception", "hi", "business", "sales", "admin")
# shortcut: the common directories, social and site-builder hosts; a company's page there is not its own site. Add more as they turn up
NOT_OWN = (
    "facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com", "youtube.com", "tiktok.com", "pinterest.com", "nextdoor.com", "yelp.com",
    "yellowpages.com", "superpages.com", "bbb.org", "mapquest.com", "google.com", "apple.com", "bing.com", "manta.com", "chamberofcommerce.com",
    "tripadvisor.com", "foursquare.com", "indeed.com", "glassdoor.com", "zoominfo.com", "dnb.com", "crunchbase.com", "bloomberg.com", "opencorporates.com",
    "bizapedia.com", "buzzfile.com", "healthgrades.com", "zocdoc.com", "webmd.com", "avvo.com", "justia.com", "angi.com", "homeadvisor.com", "thumbtack.com",
    "houzz.com", "wikipedia.org", "wixsite.com", "weebly.com", "squarespace.com", "wordpress.com", "business.site", "godaddysites.com",
)
SMALL_WORDS = {"the", "and", "of", "in", "at", "for", "a"}
NAME_EXTRAS = {"mr", "mrs", "ms", "dr", "jr", "sr", "ii", "iii", "iv", "dds", "dmd", "md", "phd", "esq", "cpa", "dc", "od", "dvm", "rn"}
ADDRESS = re.compile(r"(?:https?://)?[a-z0-9-]+(?:\.[a-z0-9-]+)+", re.I)
HOST = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+")


class Stopped(Exception):
    """(service, why): Keenable or the web search gives no answers for now (a limit, no credits, no key)."""


def offered(persona: str) -> bool:
    return persona in PERSONAS and is_enabled(SERVER) and in_mode(SERVER, "task")


# ---- what a row says ---------------------------------------------------------
def _first(row: dict[str, Any], *keys: str) -> str:
    return next((str(row[k]).strip() for k in keys if row.get(k)), "")


def _words(text: str) -> list[str]:
    plain = unicodedata.normalize("NFKD", text.replace("'", "")).encode("ascii", "ignore").decode().lower()
    return [w for w in re.findall(r"[a-z0-9]+", plain) if w not in SMALL_WORDS]


def _company(row: dict[str, Any]) -> str:
    """The company's name without its legal suffix; "" when the row has none or the source masks it."""
    name = creatives.field(row, "company") or _first(row, "name")
    return "" if "*" in name else creatives.LEGAL_SUFFIX.sub("", name).strip()


def _site(row: dict[str, Any]) -> str:
    """The domain of the company's own website, when the row has it."""
    return next((d for k in SITE_FIELDS if HOST.fullmatch(d := _domain(_first(row, k))) and not _listing(d)), "")


def _person(row: dict[str, Any]) -> tuple[str, str]:
    """The contact's first and last name, or ("", "") when the row names nobody in full or the source masks them."""
    last = creatives.field(row, "last_name")
    full = f"{creatives.field(row, 'first_name')} {last}" if last else _first(row, "full_name", "contact_name", "buyer_name", "masked_contact_name")
    words = [w for w in _words(full) if w not in NAME_EXTRAS]
    return (words[0], words[-1]) if len(words) > 1 and "*" not in full else ("", "")


def _phone(row: dict[str, Any]) -> str:
    return _first(row, "phone", "phone_number", "business_phone", "company_phone")


def _place(row: dict[str, Any]) -> tuple[str, str]:
    return _first(row, "city", "company_city", "hq_city"), _first(row, "state", "company_state", "hq_state")


# ---- what counts as theirs ---------------------------------------------------
def _listing(domain: str) -> bool:
    return any(domain == d or domain.endswith(f".{d}") for d in NOT_OWN)


def _carries(domain: str, company: str) -> bool:
    """Whether a domain carries the company's name: the name's words make up most of it, or it is their initials."""
    label, words = re.sub(r"[^a-z0-9]", "", domain.rsplit(".", 1)[0]), _words(company)
    if len(label) > 2 and label == "".join(w[0] for w in words):
        return True
    left = label
    for word in sorted((w for w in words if len(w) > 2), key=len, reverse=True):
        left = left.replace(word, "", 1)
    return bool(label) and len(left) <= 0.4 * len(label)


def _proves(text: str, row: dict[str, Any], agreed: bool = False) -> bool:
    """Whether a site is this company's: it prints the company's phone number, or its name and city. When both searches name
    the site (agreed), the city is enough: many sites print a shorter name than the list has."""
    phone = re.sub(r"\D", "", _phone(row))[-10:]
    if len(phone) == 10 and phone in re.sub(r"\D", "", text):
        return True
    said = f" {' '.join(_words(text))} "
    name, city = _words(_company(row)), _words(_place(row)[0])
    return bool(name and city) and (agreed or f" {' '.join(name)} " in said) and f" {' '.join(city)} " in said


def _fits(local: str, first: str, last: str) -> bool:
    """Whether the part before the @ is this person's, in the usual ways to write a name (ana.silva, asilva, silvaa, ana)."""
    if not last:
        return False
    local = re.sub(r"[^a-z]", "", local.lower())
    return local in {first, last, first + last, last + first, last + first[0], first + last[0]} or bool(re.fullmatch(f"{first[0]}[a-z]?{last}", local))


def _addresses(pages: dict[str, str], site: str, company: str) -> dict[str, str]:
    """The company's own addresses that its site prints, each with the page it is on."""
    out: dict[str, str] = {}
    for url, text in pages.items():
        for email in leads.EMAIL.findall(unquote(text)):  # a link may read mailto:%20info@acme.com, and italics _info@acme.com_
            email = re.sub(r"(@.+\.[a-z]{2,})[A-Z][^.]*$", r"\1", email).lower().lstrip("._%+-")  # the next word may stick to it: info@acme.comAustin
            domain = email.rsplit("@", 1)[1]
            if domain == site or (_carries(domain, company) and domain not in leads.FREE_MAIL and not _listing(domain)):
                out.setdefault(email, url)
    return out


def _result(row: dict[str, Any], site: str, pages: dict[str, str]) -> dict[str, str]:
    """What the look-up writes on a row."""
    emails = _addresses(pages, site, _company(row))
    website = {} if not site or HOST.fullmatch(_domain(_first(row, "website"))) else {"website": site}
    own = [e for e in emails if _fits(e.split("@")[0], *_person(row))]
    inbox = sorted((e for e in emails if e.split("@")[0] in INBOXES), key=lambda e: INBOXES.index(e.split("@")[0]))
    if not (own or inbox):
        why = ("no website that is surely theirs" if not site else "the website could not be read" if not pages else
               f"the website prints only other addresses: {next(iter(emails.values()))}" if emails else "the website prints no address")
        return {**website, "web_lookup": why}
    email = (own or inbox)[0]
    return {**website, **{k: "" for k in leads.STATUS_KEYS if row.get(k)}, "email": email, "email_status": "",  # DAXAGENT's own check fills it
            "email_source": f"website:{emails[email]}", "web_lookup": "own address" if own else "company inbox"}


# ---- the web -----------------------------------------------------------------
class _LookUp:
    """One call's work on the web: the connection to Keenable, and what has stopped answering."""

    def __init__(self, client: httpx.AsyncClient, key: dict[str, str]):
        self.client, self.headers, self.public = client, key or {"X-Keenable-Title": "Contact look-up"}, "" if key else "/public"
        self.stopped: dict[str, str] = {}  # service -> why
        self.turn = asyncio.Semaphore(AT_ONCE)

    async def keenable(self, path: str, body: dict[str, Any]) -> list[dict[str, Any]]:
        """The results of a search or a fetch. Raises Stopped when Keenable gives none for now."""
        for _ in range(5):
            try:
                r = await self.client.post(f"{API}{path}{self.public}", json=body, headers=self.headers)
            except httpx.TimeoutException as e:
                if path == "/fetch":
                    return []  # one slow site does not stop the list
                raise Stopped("Keenable", "no answer in time") from e
            except httpx.HTTPError as e:
                raise Stopped("Keenable", f"could not be reached ({type(e).__name__})") from e
            if r.status_code == 200:
                return r.json()["results"]
            if any(code in r.text for code in ONE_SITE):
                return []
            wait = float(r.headers.get("retry-after") or 1)
            if (r.status_code != 429 and r.status_code < 500) or wait > 5:
                break
            await asyncio.sleep(wait)  # the limit per second, or a hiccup; an hourly limit asks for a longer wait
        raise Stopped("Keenable", f"HTTP {r.status_code} {r.text[:200]}")

    async def read(self, site: str, company: str, people: str) -> dict[str, str]:
        """What a site prints, by page: its home page and the pages about contact and team that a search finds on it, from
        Keenable's stored copies (half a second); only when those print no address of the company, the live pages."""
        home, pages = f"https://{site}", {}

        def keep(results: list[dict[str, Any]]) -> None:
            for r in results:
                pages[r["url"]] = "\n".join([pages.get(r["url"], ""), *(str(r.get(k) or "") for k in ("title", "snippet", "content"))])

        hits = await self.keenable("/search", {
            "query": f"contact us email address {people}".strip(), "site": site,
            "objective": "The pages of this company that print an email address: contact, about, team or staff."})
        keep(hits)
        urls = list(dict.fromkeys([home, *(h["url"] for h in hits)]))[:PAGES + 1]
        stored = await self.keenable("/fetch", {"urls": urls, "retrieval": {"max_age_hours": -1}})
        keep([r for r in stored if r.get("status") == "ok"])
        if not _addresses(pages, site, company):
            unread = [u for u, r in zip(urls, stored) if r.get("status") != "ok"] if stored else urls
            live = await self.keenable("/fetch", {"urls": list(dict.fromkeys([*unread, f"{home}/contact", f"{home}/contact-us"]))[:PAGES + 1]})
            keep([r for r in live if r.get("status") == "ok"])
        return pages

    async def search(self, row: dict[str, Any]) -> list[str]:
        """The sites Keenable finds for the company whose domain carries its name, best first."""
        name, where = _company(row), ", ".join(p for p in _place(row) if p)
        hits = await self.keenable("/search", {
            "query": f"official website of {name}, {where}", "exclude_domains": list(NOT_OWN),
            "objective": f"I need the own website of the company {name} in {where}. Directories, review sites, maps and social pages do not count."})
        return [s for s in dict.fromkeys(_domain(h["url"]) for h in hits) if _carries(s, name)][:2]

    async def ask(self, row: dict[str, Any]) -> list[str]:
        """The site Anthropic's web search names for the company."""
        if "Web search" in self.stopped:
            raise Stopped("Web search", self.stopped["Web search"])
        phone = _phone(row)
        question = (f"What is the own website of the company {_company(row)} in {', '.join(p for p in _place(row) if p)}{f' (phone {phone})' if phone else ''}? "
                    "Reply with the website's address alone. A directory, review, map or social page is not its own website: when it has none, reply NONE.")
        try:
            answer = await websearch.search(question, model=MODEL, max_searches=1)
        except websearch.SearchError as e:
            raise Stopped("Web search", str(e)) from e
        named = (_domain(a) for a in ADDRESS.findall(answer.split("\n\nSources:")[0]))
        return [s for s in named if HOST.fullmatch(s) and not _listing(s)][:1]

    async def own_site(self, row: dict[str, Any], people: str) -> tuple[str, dict[str, str]]:
        """The company's own website and what it prints; ("", {}) when no site proves to be theirs."""
        site, name = _site(row), _company(row)
        if site and ((pages := await self.read(site, name, people)) or not name):
            return site, pages
        read: dict[str, dict[str, str]] = {site: {}}
        for source in (self.search, self.ask):
            for candidate in await source(row):
                agreed = candidate in read  # the web search names a site Keenable found too
                pages = read[candidate] = read[candidate] if agreed else await self.read(candidate, name, people)
                if _proves(" ".join(pages.values()), row, agreed):
                    return candidate, pages
        return site, {}

    async def company(self, rows: list[dict[str, Any]]) -> dict[Any, dict[str, str]]:
        """What to write on the rows of one company, by their _id; nothing when a service stopped before it was done."""
        async with self.turn:
            if "Keenable" in self.stopped:
                return {}
            try:
                site, pages = await self.own_site(rows[0], " ".join(" ".join(_person(r)) for r in rows[:3]).strip())
            except Stopped as e:
                self.stopped.setdefault(*e.args)
                return {}
        return {r["_id"]: _result(r, site, pages) for r in rows}


async def look_up(rows: list[dict[str, Any]]) -> tuple[dict[Any, dict[str, str]], list[str]]:
    """What to write on each row, by its _id, and what kept us from going on. A row with nothing to write is left for another call."""
    found: dict[Any, dict[str, str]] = {}
    companies: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        name, site = _company(row), _site(row)
        if name or site:
            companies.setdefault((site, "") if site else (name.lower(), _place(row)[0].lower()), []).append(row)
        else:
            found[row["_id"]] = {"web_lookup": "no company name to look up (masked, or not given)"}
    async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
        web = _LookUp(client, await auth_headers(SERVER))
        for done in await asyncio.gather(*(web.company(c) for c in list(companies.values())[:MAX_COMPANIES])):
            found.update(done)
    return found, [f"{service}: {why}" for service, why in web.stopped.items()]


def _csv_rows(path: str) -> list[dict[str, Any]]:
    """The rows of a CSV file, its headers in our spelling (Company Name: company_name)."""
    with open(path, "rb") as f:
        data = f.read()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", "replace")  # as Excel on Windows saves it
    return [{re.sub(r"\W+", "_", k.lower()).strip("_"): v.strip() for k, v in row.items() if k and v}
            for row in csv.DictReader(io.StringIO(text, newline=""))]


def build(ctx: ToolContext):
    if not offered(ctx.persona):
        return []
    from claude_agent_sdk import tool

    @tool(
        "find_contacts_on_web",
        "Find the missing email addresses of a saved list on the companies' own websites, through Keenable and web search. It "
        "costs no Data Axle credits and needs no approval. Give it a saved list's id (enriched_contacts, lead_list, buyer_map or "
        "any list whose rows have a website, or a company name with its city or phone), or the path of such a list as a CSV file "
        "the user attached, which it reads itself: do not type its rows out. It works through every row without an email itself, up to "
        f"{MAX_COMPANIES} companies a call and a few seconds each, and saves what it finds, in the same list for enriched_contacts "
        "and as a new enriched_contacts list for any other; `artifact_id` in its answer is the list to go on with. A contact gets their own address when the site prints one that fits "
        "their name, else the company's general inbox; nothing is guessed. `web_lookup` on each row says how it went and "
        "`how` counts them: give the user these counts. DAXAGENT marks which rows are leads. A company whose name Data Axle masks cannot be looked up: it has to be revealed "
        "first. Call it once per list, and again only while `left` is above 0 and there are no `problems`.",
        {"type": "object", "properties": {"artifact_id": {"type": "string", "description": "The saved list's id"},
                                          "file": {"type": "string", "description": "Instead of artifact_id: the path of a CSV file (save an Excel file as CSV first)"}}},
    )
    async def find_contacts_on_web(args: dict) -> dict:
        def missing(rows: list[dict]) -> list[dict]:
            for i, r in enumerate(rows):
                r.setdefault("_id", i + 1)
            return [r for r in rows if not r.get("web_lookup") and (not (email := leads.email_of(r)) or "*" in email)]

        try:
            list_id = str(args.get("artifact_id") or "")
            if args.get("file"):
                rows, name = _csv_rows(_resolve(ctx, args["file"])), os.path.basename(args["file"])
                if not any(_company(r) or _site(r) for r in rows):
                    return _error(f"{name} has no column company, company_name, business_name or website that is filled; its columns: {', '.join(rows[0]) if rows else 'none'}")
                list_id = (await artifacts.write(ctx, "enriched_contacts", name, rows, source=f"{name}, emails from the companies' websites", announce=False))["id"]
            payload, _ = await artifacts.find(ctx, list_id)
            found, problems = await look_up(missing(payload["rows"]))
            payload, origin = await artifacts.find(ctx, payload["id"])  # again: the user may have edited the list meanwhile
        except (FileNotFoundError, ValueError, csv.Error) as e:  # no such list or file, one outside the chat's folders, or not a CSV
            return _error(str(e))
        left = len([r for r in missing(payload["rows"]) if r["_id"] not in found])
        if not any(u.get("web_lookup") for u in found.values()):
            return _text({"artifact_id": payload["id"], "found": 0, "left": left, "problems": problems or ["every row already has an email or was looked up"]})
        await note_source_emails(ctx.chat_id, SERVER, {u["email"] for u in found.values() if u.get("email")})  # so they get the in-house check
        ctx.data_sources.update([SERVER, *(payload.get("meta") or {}).get("data_sources", [])])
        rows = [{**r, **found.get(r["_id"], {})} for r in payload["rows"]]
        columns = list(dict.fromkeys([*payload["columns"], *(k for u in found.values() for k in u)]))
        if payload["kind"] == "enriched_contacts":
            record = await artifacts.rewrite(ctx, {**payload, "columns": columns}, origin, rows)
        else:
            record = await artifacts.write(ctx, "enriched_contacts", payload["title"], rows, columns, f"{payload['id']}, emails from the companies' websites")
        how = [u["web_lookup"].split(":")[0] for u in found.values()]
        return _text({"artifact_id": record["id"], "found": sum("email" in u for u in found.values()), "leads_in_list": sum(r.get("gate") == "pass" for r in rows),
                      "how": {h: how.count(h) for h in dict.fromkeys(how)}, "left": left, "problems": problems})

    return [find_contacts_on_web]
