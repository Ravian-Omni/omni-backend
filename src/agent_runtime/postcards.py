"""A campaign step printed and posted: a 4x6 postcard through Lob (delivery.py). A step with channel "direct_mail" uses the
fields an email has: `subject` is the headline on the front, `inline_image` its picture, `body` the message on the back.

US addresses only. Sizes are Lob's: 6.25 x 4.25 inches with the edge that is cut off, and a corner of the back left free of
ink for the address (help.lob.com, postcard design specs).
"""

import html
import re
from typing import Any

from src.agent_runtime import creatives

MAX_WORDS = 80  # what the back holds beside the address at a size people can read
LIST_PRICE = 0.909  # dollars a card, Lob's lowest list price (lob.com/pricing, read 2026-12-29); the user's own plan decides
STREET = ("address_line1", "street_address", "street", "address1", "mailing_address", "address")
SUITE = ("address_line2", "suite", "unit", "address2")
ZIP = ("zip", "zip_code", "zipcode", "postal_code", "postalCode")
STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "district of columbia": "DC", "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
    "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ",
    "new mexico": "NM", "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR",
    "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
    "vermont": "VT", "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
}


def state_of(row: dict[str, Any]) -> str:
    """The row's US state as its two letters, or ""."""
    value = (creatives.field(row, "state") or str(row.get("stateProvince") or "")).strip()
    return STATES.get(value.lower(), value.upper() if value.upper() in STATES.values() else "")


def _first(row: dict[str, Any], keys: tuple[str, ...]) -> str:
    return next((str(row[k]).strip() for k in keys if row.get(k) not in (None, "")), "")


def address(row: dict[str, Any]) -> tuple[dict[str, str], list[str]]:
    """Where a contact's card goes, as Lob wants it, and what is missing."""
    city, street, code = creatives.field(row, "city"), _first(row, STREET), _first(row, ZIP)
    if city:  # some lists keep the whole address in one column
        street = re.split(rf",\s*{re.escape(city)}\b", street, flags=re.I)[0].strip()
    if re.fullmatch(r"\d{4}", code):  # a spreadsheet drops the first zero of an eastern ZIP code
        code = f"0{code}"
    person = creatives.field(row, "full_name") or f"{creatives.field(row, 'first_name')} {creatives.field(row, 'last_name')}".strip()
    to = {"name": person[:40], "company": creatives._tidy("company", creatives.field(row, "company"))[:40], "address_line1": street[:64],
          "address_line2": _first(row, SUITE)[:64], "address_city": city, "address_state": state_of(row), "address_zip": code, "address_country": "US"}
    if any("*" in v for v in to.values()):
        return to, ["postcard: the address is masked by the source"]
    missing = [name for name, ok in (("street", street), ("city", city), ("US state", to["address_state"]),
                                     ("ZIP code", re.fullmatch(r"\d{5}(-?\d{4})?", code)), ("name or company", person or to["company"])) if not ok]
    return {k: v for k, v in to.items() if v}, [f"postcard: no {', '.join(missing)}"] if missing else []


def problems(step: dict[str, Any], subject: str, body: str, row: dict[str, Any], assets: dict[str, dict] | None) -> list[str]:
    """What keeps this contact's card from being printed."""
    found = address(row)[1]
    if not subject.strip() or not body.strip():
        found.append("postcard: it needs a headline and a message")
    if (n := len(body.split())) > MAX_WORDS:
        found.append(f"postcard: the message has {n} words, the back holds {MAX_WORDS}")
    picture = (assets or {}).get(step.get("inline_image") or "")
    if assets is not None and step.get("inline_image") and not (picture and picture["url"].startswith("https://")):
        found.append("postcard: the picture needs a public https link, the printer loads it from there")
    return found


def _page(css: str, inner: str, brand: dict[str, Any]) -> str:
    return (f'<html><head><meta charset="utf-8"><style>*{{box-sizing:border-box}}body{{margin:0;width:6.25in;height:4.25in;overflow:hidden;'
            f'font-family:{brand["font"]},Arial,sans-serif;color:{brand["text"]}}}{css}</style></head><body>{inner}</body></html>')


def sides(m: dict[str, Any], brand: dict[str, Any], brief: dict[str, Any], assets: dict[str, dict], base: str = "") -> tuple[str, str]:
    """The front and the back as HTML pages, for the preview and for the printer. base: where an uploaded logo is served from."""
    from src.agent_runtime.designs import _on, plain

    logo = f"{base.rstrip('/')}{brand['logo']}" if brand["logo"].startswith("/e/") and base else "" if brand["logo"].startswith("/e/") else brand["logo"]
    mark = f'<img src="{html.escape(logo)}" style="max-height:.5in;max-width:1.8in">' if logo else html.escape(brand["company"] or brief.get("sender_company") or "")
    picture = (assets.get(m["inline_image"]) or {}).get("url") or ""
    color, on = brand["primary"], _on(brand["primary"])
    head = f'<div class="h">{html.escape(m["subject"])}</div>'
    if picture:
        front = _page(f"img.p{{width:6.25in;height:4.25in;object-fit:cover;display:block}}.h{{position:absolute;left:0;bottom:0;width:6.25in;"
                      f"padding:.2in .4in .35in;background:{color};color:{on};font-size:21pt;font-weight:700;line-height:1.15}}",
                      f'<img class="p" src="{html.escape(picture)}">{head}', brand)
    else:
        front = _page(f"body{{background:{color};color:{on};padding:.45in}}.h{{position:absolute;left:.45in;right:.45in;bottom:.55in;font-size:30pt;"
                      "font-weight:700;line-height:1.12}.m{font-size:13pt;font-weight:600}", f'<div class="m">{mark}</div>{head}', brand)
    sign = "<br>".join(html.escape(str(v)) for v in (brief.get("sender_name"), ", ".join(str(brief[k]) for k in ("sender_title", "sender_company") if brief.get(k)),
                                                     re.sub(r"^https?://(www\.)?|/$", "", brand["website"])) if v)
    # two floats keep the text out of the corner the address and the stamp are printed in
    back = _page(".s{float:right;width:0;height:1.4in}.a{float:right;clear:right;width:3.75in;height:2.85in}body{padding:.35in 0 0 .35in}"
                 ".t{font-size:10pt;line-height:1.4;padding-right:.35in}.t p{margin:0 0 .1in}",
                 '<div class="s"></div><div class="a"></div><div class="t">'
                 + "".join(f"<p>{html.escape(p.strip()).replace(chr(10), '<br>')}</p>" for p in re.split(r"\n\s*\n", plain(m["body"]).strip()))
                 + f"<p><b>{sign}</b></p></div>", brand)
    return front, back
