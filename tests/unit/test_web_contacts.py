"""Missing emails from the companies' own websites (find_contacts_on_web). No live call: Keenable, the web search and DNS are faked."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.agent_runtime import leads, sender
from src.agent_runtime.tools import artifacts, web_contacts, websearch
from src.database import source_emails
from tests.unit.test_leads import ctx, temp_db  # noqa: F401 - fixtures


class Web:
    """A small web as Keenable's HTTP API answers it: pages by address, and what a search for a company's website finds."""

    def __init__(self):
        self.pages: dict[str, str] = {}
        self.stored: dict[str, str] | None = None  # the stored copies; None when they are the pages as they are now
        self.finds: dict[str, list[str]] = {}  # words of the query -> addresses found
        self.calls: list[tuple[str, dict]] = []
        self.fail = lambda n, args: None  # an answer to give in place of the usual one, by the number of the call

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.path, self.headers, args = request.url.path, request.headers, json.loads(request.content)
        self.calls.append((self.path.split("/")[2], args))
        if (failed := self.fail(len(self.calls), args)) is not None:
            return failed
        if "/fetch" in self.path:
            assert 1 <= len(args["urls"]) <= 10 and len(set(args["urls"])) == len(args["urls"])  # what the API accepts without a key
            there = self.pages if self.stored is None or "retrieval" not in args else self.stored
            return httpx.Response(200, json={"status": "partial", "results": [
                {"url": u, "status": "ok", "content": there[u]} if u in there else {"url": u, "status": "failed", "error": {"code": "target_unreachable"}} for u in args["urls"]]})
        if site := args.get("site"):
            urls = [u for u in self.pages if u.split("/")[2] == site]
        else:
            urls = next((urls for words, urls in self.finds.items() if words in args["query"]), [])
        return httpx.Response(200, json={"query": args["query"], "results": [{"url": u, "title": ""} for u in urls]})

    def reads(self) -> list[tuple[list[str], bool]]:
        return [(args["urls"], "retrieval" not in args) for kind, args in self.calls if kind == "fetch"]  # (addresses, read live)


@pytest.fixture
def web(monkeypatch):
    w, client = Web(), httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(w.answer), **kw))
    monkeypatch.setattr(web_contacts, "auth_headers", AsyncMock(return_value={"X-API-Key": "k"}))
    monkeypatch.setattr(web_contacts, "is_enabled", lambda s: True)
    monkeypatch.setattr(web_contacts, "in_mode", lambda s, m: True)
    w.ask = AsyncMock(return_value="NONE")
    monkeypatch.setattr(web_contacts.websearch, "search", w.ask)
    monkeypatch.setattr(sender, "accepts_mail", AsyncMock(return_value=True))
    return w


def look(rows):
    rows = [{"_id": i + 1, **r} for i, r in enumerate(rows)]
    found, problems = asyncio.run(web_contacts.look_up(rows))
    return [found.get(r["_id"]) for r in rows], problems


ANA = {"company": "Acme Plumbing LLC", "city": "Austin", "website": "https://www.acme.com/", "first_name": "Ana", "last_name": "Silva"}


def test_a_contact_gets_their_own_printed_address_and_everyone_else_the_general_inbox(web):
    web.pages = {"https://acme.com": "Write to jobs@acme.com or Info@acme.com", "https://acme.com/team": "[Ana](mailto:asilva@acme.com), bo@acme.com"}
    [ana, cy, nobody], problems = look([ANA, {**ANA, "first_name": "Cy", "last_name": "Lee"}, {**ANA, "first_name": "", "last_name": ""}])
    assert (ana["email"], ana["email_source"], ana["web_lookup"]) == ("asilva@acme.com", "website:https://acme.com/team", "own address")
    assert cy["email"] == nobody["email"] == "info@acme.com" and cy["web_lookup"] == "company inbox"  # bo@ is someone else's, jobs@ is not for this
    assert problems == [] and len(web.calls) == 2  # one search and one read for the three of them


@pytest.mark.parametrize("local, fits", [
    ("ana.silva", True), ("ana_silva", True), ("asilva", True), ("a.silva", True), ("amsilva", True), ("silva", True), ("silvaa", True), ("anas", True), ("ana", True),
    ("anna.silva", False), ("bsilva", False), ("mary.silva", False), ("info", False), ("anabel", False), ("", False),
])
def test_an_address_is_the_contacts_own_only_when_it_fits_their_name(local, fits):
    assert web_contacts._fits(local, "ana", "silva") is fits
    assert not web_contacts._fits(local, "", "")


@pytest.mark.parametrize("domain, company, carries", [
    ("zingermansdeli.com", "Zingerman's Delicatessen", True), ("zingermans.com", "Zingerman’s Delicatessen", True), ("tdi.org", "Texas Dental Institute", True),
    ("brightsmilesdallas.com", "Bright Smiles Dental", True), ("brightideas.com", "Bright Smiles Dental", False), ("webagency.com", "Acme Plumbing", False), ("acme.com", "", False),
])
def test_a_domain_carries_a_company_when_its_name_makes_up_most_of_it(domain, company, carries):
    assert web_contacts._carries(domain, company) is carries


def test_an_address_at_another_domain_counts_only_when_that_domain_carries_the_companys_name(web):
    web.pages = {"https://acme.com": "Site by hello@webagency.com. Mail: acme@gmail.com, logo@2x.png"}
    [row], _ = look([ANA])
    assert "email" not in row and row["web_lookup"] == "the website prints no address"
    web.pages = {"https://acme.com": "Mail us: office@acmeplumbing.com"}
    assert look([ANA])[0][0]["email"] == "office@acmeplumbing.com"


@pytest.mark.parametrize("printed, email", [("[Ana](mailto:%20asilva@acme.com)", "asilva@acme.com"), ("_info@acme.com_", "info@acme.com"), ("mailto:Info%40Acme.com?subject=Hi", "info@acme.com"),
                                            ("Austin, TX info@acme.comAcme Visit us", "info@acme.com")])
def test_an_address_is_taken_clean_out_of_links_and_markdown(web, printed, email):
    web.pages = {"https://acme.com": printed}
    assert look([ANA])[0][0]["email"] == email


def test_an_address_that_is_neither_theirs_nor_a_known_inbox_is_named_not_used(web):
    web.pages = {"https://acme.com": "bo@acme.com and frontdesk@acme.com"}
    [row], _ = look([ANA])
    assert row == {"web_lookup": "the website prints only other addresses: https://acme.com"}


def test_a_website_found_by_search_counts_only_when_it_proves_to_be_the_companys(web):
    row = {"company": "Acme Plumbing LLC", "city": "Austin", "state": "TX", "phone": "(512) 555-0100"}
    web.finds = {"Acme Plumbing": ["https://acmeplumbing.net/", "https://www.acmeplumbing.com/about", "https://directory.example/acme"]}
    web.pages = {"https://acmeplumbing.net": "Acme Plumbing of Boston. info@acmeplumbing.net", "https://acmeplumbing.com": "Call 512.555.0100. info@acmeplumbing.com"}
    [found], _ = look([row])
    assert (found["email"], found["website"]) == ("info@acmeplumbing.com", "acmeplumbing.com")  # the phone proves it; Boston's is another company
    assert not any("directory.example" in str(urls) for urls, _ in web.reads())  # its domain does not carry the name
    web.pages["https://acmeplumbing.com"] = "Acme Plumbing, serving Austin since 1990. info@acmeplumbing.com"
    assert look([row])[0][0]["email"] == "info@acmeplumbing.com"  # so do its name and city
    web.pages["https://acmeplumbing.com"] = "Acme Plumbing. info@acmeplumbing.com"
    assert look([row])[0][0] == {"web_lookup": "no website that is surely theirs"} and web.ask.await_count == 1  # nothing proves it: the web search is asked too


def test_a_website_both_searches_name_needs_only_the_companys_city_on_it(web):
    row, none = {"company": "Acme Craft Brewery", "city": "Austin"}, {"web_lookup": "no website that is surely theirs"}
    web.finds, web.pages = {"Acme Craft Brewery": ["https://acmebrewery.com"]}, {"https://acmebrewery.com": "Acme Beer, Austin. info@acmebrewery.com"}
    assert look([row])[0][0] == none  # it prints a shorter name, and one search alone may be wrong
    web.ask.return_value = "acmebrewery.com"
    assert look([row])[0][0]["email"] == "info@acmebrewery.com"
    web.pages = {"https://acmebrewery.com": "Acme Beer, Boston. info@acmebrewery.com"}
    assert look([row])[0][0] == none  # a namesake elsewhere


def test_a_website_keenable_misses_is_asked_of_the_web_search_on_haiku_and_proved_the_same_way(web):
    row = {"company": "Smith Family Dentistry", "city": "Austin", "state": "TX", "phone": "512-555-0100"}
    web.pages = {"https://drsmithdds.com": "Dr. Smith, (512) 555-0100, office@drsmithdds.com", "https://yelp.com": "(512) 555-0100 info@yelp.com"}
    web.ask.return_value = "https://www.drsmithdds.com (from https://www.yelp.com/biz/smith)\n\nSources:\n- Yelp - https://www.yelp.com/biz/smith"
    [found], _ = look([row])
    assert found["email"] == "office@drsmithdds.com" and found["website"] == "drsmithdds.com"
    assert web.ask.await_args.kwargs == {"model": "claude-haiku-5-5", "max_searches": 1} and "512-555-0100" in web.ask.await_args.args[0]
    web.ask.return_value = "https://www.yelp.com/biz/smith"  # a directory is never a company's own site
    assert look([row])[0][0] == {"web_lookup": "no website that is surely theirs"}


def test_a_found_website_is_written_where_the_row_has_no_address_of_one(web):
    web.finds, web.pages = {"Acme Plumbing": ["https://acmeplumbing.com"]}, {"https://acmeplumbing.com": "Acme Plumbing, Austin. info@acmeplumbing.com"}
    row = {"company": "Acme Plumbing", "city": "Austin"}
    [words, social], _ = look([{**row, "website": "shown once it is revealed"}, {**row, "website": "https://facebook.com/acme"}])
    assert words["website"] == "acmeplumbing.com" and "website" not in social and words["email"] == social["email"]


def test_a_masked_company_is_never_searched_for(web):
    rows = [{"masked_name": "Acm* Plu*****", "city": "Austin"}, {"city": "Austin"}, {"company": "A*** P****", "website": "facebook.com/acme"}]
    assert {r["web_lookup"] for r in look(rows)[0]} == {"no company name to look up (masked, or not given)"} and web.calls == []


def test_live_pages_are_read_only_when_the_stored_copies_print_no_address(web):
    web.pages = {"https://acme.com": "Welcome", "https://acme.com/contact": "info@acme.com"}
    web.stored = {"https://acme.com": "Old. hello@acme.com"}
    assert look([ANA])[0][0]["email"] == "hello@acme.com" and [live for _, live in web.reads()] == [False]
    web.stored = {"https://acme.com": "Welcome"}
    web.calls.clear()
    assert look([ANA])[0][0]["email_source"] == "website:https://acme.com/contact"
    assert web.reads()[1] == (["https://acme.com/contact", "https://acme.com/contact-us"], True)  # the page it had no copy of, and a usual one


def test_the_users_key_is_used_and_without_one_the_public_paths(web, monkeypatch):
    web.pages = {"https://acme.com": "info@acme.com"}
    look([ANA])
    assert web.path == "/v1/fetch" and web.headers["x-api-key"] == "k"
    monkeypatch.setattr(web_contacts, "auth_headers", AsyncMock(return_value={}))
    look([ANA])
    assert web.path == "/v1/fetch/public" and "x-api-key" not in web.headers and web.headers["x-keenable-title"]


def test_the_limit_per_second_and_a_hiccup_are_waited_out(web):
    web.pages = {"https://acme.com": "info@acme.com"}
    answers = {1: httpx.Response(429, headers={"retry-after": "0"}), 2: httpx.Response(503, headers={"retry-after": "0"})}
    web.fail = lambda n, args: answers.get(n)
    [row], problems = look([ANA])
    assert row["email"] == "info@acme.com" and problems == [] and len(web.calls) == 4


@pytest.mark.parametrize("answer", [
    httpx.Response(429, headers={"retry-after": "900"}, json={"code": "public_rate_limit_hourly"}), httpx.Response(402, json={"code": "insufficient_credits"}), httpx.Response(401, json={"code": "invalid_api_key"}),
])
def test_a_limit_that_does_not_pass_is_a_problem_and_leaves_the_rows_for_another_call(web, answer):
    web.fail = lambda n, args: answer
    found, problems = look([{**ANA, "website": f"https://acme{n}.com"} for n in range(20)])
    assert found == [None] * 20 and problems == [f"Keenable: HTTP {answer.status_code} {answer.text}"]
    assert len(web.calls) <= web_contacts.AT_ONCE  # it stops asking


@pytest.mark.parametrize("code, status", [("invalid_parameter", 400), ("private_url_not_allowed", 403), ("public_domain_requires_api_key", 429)])
def test_one_site_keenable_refuses_does_not_stop_the_list(web, code, status):
    web.pages = {"https://acme.com": "info@acme.com"}
    web.fail = lambda n, args: httpx.Response(status, json={"code": code}) if "odd.internal" in str(args) else None
    [odd, acme], problems = look([{"company": "Odd", "website": "odd.internal"}, ANA])
    assert odd == {"web_lookup": "the website could not be read"} and acme["email"] == "info@acme.com" and problems == []


def test_a_site_too_slow_to_read_does_not_stop_the_list_but_a_search_without_an_answer_does(web):
    def slow(n, args):
        if "slow.com" in str(args.get("urls")):
            raise httpx.ReadTimeout("slow")

    web.pages, web.fail = {"https://acme.com": "info@acme.com"}, slow
    [slow_one, acme], problems = look([{"company": "Slow", "website": "slow.com"}, ANA])
    assert slow_one == {"web_lookup": "the website could not be read"} and acme["email"] == "info@acme.com" and problems == []

    def down(n, args):
        raise httpx.ConnectError("no route")

    web.fail = down
    assert look([ANA]) == ([None], ["Keenable: could not be reached (ConnectError)"])


def test_a_web_search_that_fails_leaves_only_the_rows_that_needed_it(web):
    web.ask.side_effect = websearch.SearchError("WebSearch is rate limited; try again shortly.")
    web.pages = {"https://acme.com": "info@acme.com"}
    found, problems = look([{"company": "Nowhere Inc", "city": "Austin"}, ANA, {"company": "Nothing Co", "city": "Austin"}])
    assert found[0] is found[2] is None and found[1]["email"] == "info@acme.com"
    assert problems == ["Web search: WebSearch is rate limited; try again shortly."]


# ---- the tool: a saved list in, the same list with its emails out -------------
def run(ctx, artifact_id="", **args):
    [tool] = web_contacts.build(ctx)
    return asyncio.run(tool.handler({"artifact_id": artifact_id, **args}))


def saved(record):
    return json.load(open(record))


def test_an_enriched_list_is_filled_in_place_and_the_lead_gate_marks_it(ctx, web, tmp_path):
    web.pages = {"https://acme.com": "Ana: ana.silva@acme.com", "https://solo.com": "hello@solo.com", "https://quiet.com": "Welcome"}
    rows = [{**ANA}, {"company": "Solo", "website": "solo.com"}, {"company": "Has One", "email": "cy@one.com", "email_status": "verified", "first_name": "Cy", "last_name": "Lee"},
            {"company": "Quiet", "website": "quiet.com", "first_name": "Bo", "last_name": "Park"}]
    record = asyncio.run(artifacts.write(ctx, "enriched_contacts", "Contacts", rows, ["company", "website"]))
    out = json.loads(run(ctx, record["id"])["content"][0]["text"])
    assert out == {"artifact_id": record["id"], "found": 2, "leads_in_list": 3, "how": {"own address": 1, "company inbox": 1, "the website prints no address": 1}, "left": 0, "problems": []}
    payload = saved(record["path"])
    assert [(r.get("email"), r.get("email_status"), r["gate"]) for r in payload["rows"]] == [
        ("ana.silva@acme.com", "domain_ok", "pass"), ("hello@solo.com", "domain_ok", "pass"), ("cy@one.com", "verified", "pass"), (None, None, "fail")]
    assert {"email", "email_source", "web_lookup", "gate"} <= set(payload["columns"]) and "keenable" in payload["meta"]["data_sources"]
    assert asyncio.run(source_emails("chat-1")) == {"ana.silva@acme.com", "hello@solo.com"}
    before = len(web.calls)
    again = json.loads(run(ctx, record["id"])["content"][0]["text"])
    assert again["found"] == 0 and len(web.calls) == before  # a row that was looked up is not looked up again


def test_any_other_list_comes_back_as_a_new_enriched_list_and_stays_as_it_was(ctx, web):
    web.pages = {"https://acme.com": "info@acme.com"}
    record = asyncio.run(artifacts.write(ctx, "lead_list", "Plumbers", [{"name": "Acme Plumbing", "website": "acme.com"}]))
    out = json.loads(run(ctx, record["id"])["content"][0]["text"])
    assert out["artifact_id"].startswith("enriched_contacts-") and out["found"] == 1
    assert "email" not in saved(record["path"])["rows"][0]


@pytest.mark.parametrize("encoding", ["utf-8-sig", "cp1252"])  # as Excel saves a CSV: with a mark in front, or in Windows' own letters
def test_a_csv_the_user_attached_is_read_by_code_and_saved_as_one_list(ctx, web, tmp_path, encoding):
    ctx.chat_dir = ctx.working_directory = ctx.file_location = str(tmp_path)
    web.finds, web.pages = {"Acme Plumbing": ["https://acmeplumbing.com"]}, {"https://acmeplumbing.com": "Acme Plumbing, Austin. info@acmeplumbing.com"}
    (tmp_path / "mine.csv").write_bytes("Company Name,City,Phone Number,Owner\r\nAcme Plumbing,Austin,,Renée\r\nHas One,Dallas,,\r\n".encode(encoding))
    out = json.loads(run(ctx, file="mine.csv")["content"][0]["text"])
    [listed] = asyncio.run(artifacts.db_list_artifacts("chat-1"))  # one list, not the file's and another with the emails
    payload = saved(listed["path"])
    assert (out["found"], out["left"], listed["id"], listed["title"]) == (1, 0, out["artifact_id"], "mine.csv")
    assert payload["rows"][0]["company_name"] == "Acme Plumbing" and payload["rows"][0]["owner"] == "Renée" and payload["rows"][0]["email"] == "info@acmeplumbing.com"
    assert ctx.emit.await_count == 1  # shown once, with its emails


@pytest.mark.parametrize("name, text, said", [
    ("people.csv", "Name of person,Town\nAna,Austin\n", "no column company"), ("/etc/hosts", None, "outside the directories"), ("gone.csv", None, "No such file"),
])
def test_a_file_it_cannot_use_is_an_error_that_says_why(ctx, web, tmp_path, name, text, said):
    ctx.chat_dir = ctx.working_directory = ctx.file_location = str(tmp_path)
    if text:
        (tmp_path / name).write_text(text)
    out = run(ctx, file=name)
    assert out["is_error"] is True and said in out["content"][0]["text"] and web.calls == []


def test_an_edit_the_user_makes_during_the_look_up_is_kept(ctx, web, monkeypatch):
    web.pages = {"https://acme.com": "info@acme.com"}
    record = asyncio.run(artifacts.write(ctx, "enriched_contacts", "Contacts", [dict(ANA), {**ANA, "first_name": "Bo", "last_name": "Park"}]))
    real = web_contacts.look_up

    async def edited_meanwhile(rows):
        out = await real(rows)
        payload = saved(record["path"])
        await artifacts.save_payload(record, {**payload, "rows": [{**payload["rows"][0], "note": "call first"}]})  # a note, and a row removed
        return out

    monkeypatch.setattr(web_contacts, "look_up", edited_meanwhile)
    run(ctx, record["id"])
    [row] = saved(record["path"])["rows"]
    assert row["note"] == "call first" and row["email"] == "info@acme.com"


def test_a_long_list_takes_more_than_one_call(ctx, web, monkeypatch):
    monkeypatch.setattr(web_contacts, "MAX_COMPANIES", 2)
    web.pages = {f"https://a{n}.com": f"info@a{n}.com" for n in range(3)}
    record = asyncio.run(artifacts.write(ctx, "enriched_contacts", "Contacts", [{"company": f"A{n}", "website": f"a{n}.com"} for n in range(3)]))
    assert [(o["found"], o["left"]) for o in (json.loads(run(ctx, record["id"])["content"][0]["text"]) for _ in range(2))] == [(2, 1), (1, 0)]


def test_a_list_that_does_not_exist_is_an_error(ctx, web):
    assert run(ctx, "lead_list-nope")["is_error"] is True


def test_only_the_contact_enricher_has_it_and_only_while_keenable_is_on(monkeypatch):
    on = {"enabled": True, "task": True}
    monkeypatch.setattr(web_contacts, "is_enabled", lambda s: on["enabled"])
    monkeypatch.setattr(web_contacts, "in_mode", lambda s, m: on[m])
    names = lambda persona: [t.name for t in web_contacts.build(SimpleNamespace(persona=persona))]
    assert names("contact_enricher") == ["find_contacts_on_web"] and names("lead_finder") == names("assistant") == []
    for switch in on:
        on[switch] = False
        assert names("contact_enricher") == []
        on[switch] = True


def test_every_inbox_it_writes_to_is_a_shared_one_for_the_lead_gate():
    assert all(leads.is_shared(f"{box}@acme.com") for box in web_contacts.INBOXES)
