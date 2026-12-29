"""Email templates (Settings, Email templates): the user's brand, and the designs an email's text is put into.

Agents and users only write the text; which design a step uses is its `template_id`, and the HTML is made here when the
email is previewed or sent. The text may hold a little markup, turned into plain words when a step has no design:
[words](https://link), **bold**, lines starting with "- ", and a paragraph that is only a link becomes a button.
"""

import html
import os
import re
import secrets
from html.parser import HTMLParser
from io import BytesIO
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from src.agent_runtime import creatives
from src.configs.settings import settings

Color = Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")]
Link = Annotated[str, Field(max_length=2000, pattern=r"^(https?://\S+)?$")]
Image = Annotated[str, Field(max_length=2000, pattern=r"^(https://\S+|/e/[A-Za-z0-9_-]+\.(png|jpg|gif))?$")]  # a public link, or an upload

MAX_IMAGE = 2 * 1024 * 1024
CLIP_KB = 100  # Gmail cuts a longer email off, the opt-out line with it
TYPES = {"PNG": "png", "JPEG": "jpg", "GIF": "gif"}  # what every mail app shows; a WebP is turned into a PNG


class Brand(BaseModel):
    company: str = Field(default="", max_length=120)
    website: Link = ""  # where the logo links to
    logo: Image = ""
    logo_width: int = Field(140, ge=40, le=400)
    primary: Color = "#1668E3"
    text: Color = "#1F2328"
    background: Color = "#F4F5F7"
    font: Literal["Arial", "Helvetica", "Verdana", "Tahoma", "Trebuchet MS", "Georgia", "Times New Roman"] = "Arial"  # on every device


class Block(BaseModel):
    type: Literal["content", "logo", "heading", "text", "image", "button", "divider"]  # content: the email's own text goes here
    text: str = Field(default="", max_length=4000)  # an image's description, a button's words
    url: Link = ""
    image: Image = ""
    align: Literal["left", "center", "right"] = "left"


class Template(BaseModel):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,40}$")
    name: str = Field(min_length=1, max_length=80)
    style: Literal["personal", "branded", "html"] = "branded"  # personal: looks typed; html: the user's own
    blocks: list[Block] = Field(default_factory=list, max_length=30)
    html: str = Field(default="", max_length=200_000)  # style html: must hold {{content}}, may hold {{footer}} and the copy tokens


class Designs(BaseModel):
    brand: Brand = Field(default_factory=Brand)
    templates: list[Template] = Field(default_factory=list, max_length=50)


CONTENT, FOOTER = (re.compile(r"\{\{\s*%s\s*\}\}" % slot) for slot in ("content", "footer"))
UNSAFE = re.compile(r"<\s*(?:script|iframe|object|embed|form)\b|\son[a-z]+\s*=\s*[\"']", re.I)
MARK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)|\*\*([^*\n]+)\*\*|(https?://[^\s<>\"')\]]*[^\s<>\"')\].,;:!?])")
ONLY_LINK = re.compile(r"\s*\[([^\]\n]+)\]\((https?://[^\s)]+)\)\s*")


def plain(text: str) -> str:
    """The text with its markup turned into plain words: "Book a call: https://..."."""
    return MARK.sub(lambda m: f"{m[1]}: {m[2]}" if m[1] else m[3] or m[0], text)


def pick(designs: dict[str, Any], template_id: str) -> dict[str, Any] | None:
    return next((t for t in designs["templates"] if t["id"] == template_id), None)


class _Words(HTMLParser):
    """What a reader sees or can click in the user's own HTML: its text and where its links go."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[str] = []
        self.skip = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.skip = tag in ("style", "title")
        if tag in ("a", "area"):
            self.found.append(dict(attrs).get("href") or "")

    def handle_endtag(self, tag: str) -> None:
        self.skip = False

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.found.append(data)


def words(template: dict[str, Any], brand: dict[str, Any]) -> str:
    """The template's own text and links, for the checks an email's copy goes through."""
    if template["style"] == "html":
        parser = _Words()
        parser.feed(FOOTER.sub("", CONTENT.sub("", template["html"])))
        return "\n".join(w.strip() for w in parser.found if w.strip())
    parts = [p for b in template["blocks"] if b["type"] in ("heading", "text", "button", "image") for p in (b["text"], b["url"])]
    logo = [brand["website"]] if any(b["type"] == "logo" for b in template["blocks"]) else []
    return "\n".join(p for p in parts + logo if p)


def problems(template: dict[str, Any], brand: dict[str, Any]) -> list[str]:
    """What must be fixed before an email can go out in this template."""
    found = []
    if template["style"] == "html":
        n = len(CONTENT.findall(template["html"]))
        images: list[str] = []
        if UNSAFE.search(template["html"]):
            found.append("it has a script, form or frame, which mail apps remove or block")
        if len(template["html"]) > CLIP_KB * 1024:
            found.append(f"it is over {CLIP_KB} KB, where Gmail cuts an email off, the opt-out line with it")
    else:
        blocks = template["blocks"]
        n = sum(b["type"] == "content" for b in blocks)
        images = [b["image"] for b in blocks if b["type"] == "image"] + [brand["logo"] for b in blocks if b["type"] == "logo"]
        if any(b["type"] == "logo" for b in blocks) and not brand["logo"]:
            found.append("the brand has no logo yet")
        if any(b["type"] == "image" and not b["image"] for b in blocks):
            found.append("an image block has no image")
        if any(b["type"] == "button" and not (b["text"].strip() and b["url"]) for b in blocks):
            found.append("a button needs its words and its link")
    if n != 1:
        found.append("it has no place for the email's text" if not n else "it has more than one place for the email's text")
    if any(i.startswith("/e/") and not os.path.exists(os.path.join(images_dir(), i.removeprefix("/e/"))) for i in images):
        found.append("an uploaded image is gone: upload it again")
    return [f"design: {p}" for p in found]


def check(saved: dict[str, Any], template_id: str, row: dict[str, Any], brief: dict[str, Any]) -> tuple[str, list[str]]:
    """A step's design by name, and what keeps this recipient's email from going out in it."""
    template = pick(saved, template_id)
    if not template:
        return "", ["design: it was deleted in Settings, pick another"]
    source = FOOTER.sub("", CONTENT.sub("", template["html"])) if template["style"] == "html" else words(template, saved["brand"])
    return template["name"], problems(template, saved["brand"]) + creatives.render(source, row, brief)[1]


def _inline(text: str, color: str) -> str:
    """One line or paragraph as HTML: escaped, with its links and bold."""
    out, at = [], 0
    for m in MARK.finditer(text):
        out.append(html.escape(text[at:m.start()]))
        url = m[2] or m[4]
        shown = m[1] or m[3] or re.sub(r"^https?://(www\.)?", "", url)
        out.append(f'<a href="{html.escape(url)}" style="color:{color}">{html.escape(shown)}</a>' if url else f"<b>{html.escape(shown)}</b>")
        at = m.end()
    return "".join([*out, html.escape(text[at:])]).replace("\n", "<br>")


def _parts(text: str, color: str) -> list[dict[str, Any]]:
    """The copy as paragraphs, lists and buttons."""
    parts = []
    for p in re.split(r"\n\s*\n", text.strip()):
        lines = [line.strip() for line in p.splitlines() if line.strip()]
        if m := ONLY_LINK.fullmatch(p):
            parts.append({"type": "button", "text": m[1], "url": m[2]})
        elif lines and all(line.startswith(("- ", "• ")) for line in lines):
            items = "".join(f"<li>{_inline(line[2:], color)}</li>" for line in lines)
            parts.append({"type": "html", "html": f'<ul style="margin:0;padding-left:20px">{items}</ul>'})
        elif lines:
            parts.append({"type": "html", "html": _inline(p.strip(), color)})
    return parts


def _split(body: str, brief: dict[str, Any]) -> tuple[str, str, str]:
    """A finished body as (copy, signature, legal lines): creatives.message put its footer at the end, unless the copy signs off itself."""
    foot = creatives.footer(brief)
    if not foot or not body.rstrip().endswith(foot):
        return body, "", ""
    sign = ", ".join(str(brief[k]) for k in ("sender_title", "sender_company") if brief.get(k))
    signature = "\n".join(v for v in (brief.get("sender_name"), sign) if v)
    return body.rstrip().removesuffix(foot).rstrip(), signature, "\n".join(str(brief[k]) for k in ("postal_address", "opt_out") if brief.get(k))


def _simple(parts: list[dict[str, Any]], brand: dict[str, Any]) -> str:
    """The parts as an email a person could have typed (also what goes into the user's own HTML)."""
    out = []
    for p in parts:
        align = f";text-align:{p['align']}" if p.get("align", "left") != "left" else ""
        if p["type"] == "html":
            out.append(f'<div style="margin:0 0 14px{align}{p.get("css", "")}">{p["html"]}</div>')
        elif p["type"] == "button":
            out.append(f'<div style="margin:0 0 14px{align}"><a href="{html.escape(p["url"])}" style="display:inline-block;padding:10px 18px;'
                       f'border-radius:6px;background:{brand["primary"]};color:{_on(brand["primary"])};text-decoration:none">{html.escape(p["text"])}</a></div>')
        elif p["type"] == "image":
            img = (f'<img src="{html.escape(p["image"])}" alt="{html.escape(p["text"])}"' + (f' width="{p["width"]}"' if p.get("width") else "")
                   + ' style="max-width:100%;height:auto;border:0">')
            out.append(f'<div style="margin:0 0 14px{align}">' + (f'<a href="{html.escape(p["url"])}">{img}</a>' if p["url"] else img) + "</div>")
        else:
            out.append('<hr style="border:0;border-top:1px solid #E3E5E8;margin:0 0 14px">')
    return "".join(out)


def _on(color: str) -> str:
    """Black or white, whichever reads on the colour."""
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    return "#111111" if r * 299 + g * 587 + b * 114 > 160_000 else "#FFFFFF"


def _mjml(parts: list[dict[str, Any]], legal: str, snippet: str, brand: dict[str, Any]) -> str:
    out = []
    for p in parts:
        align = f'align="{p.get("align", "left")}"'
        if p["type"] == "html":
            out.append(f'<mj-text {align} {p.get("mj", "")}>{p["html"]}</mj-text>')
        elif p["type"] == "button":
            out.append(f'<mj-button {align} href="{html.escape(p["url"])}">{html.escape(p["text"])}</mj-button>')
        elif p["type"] == "image":
            size = f'width="{p["width"]}px"' if p.get("width") else ""
            href = f'href="{html.escape(p["url"])}"' if p["url"] else ""
            out.append(f'<mj-image {align} {size} {href} src="{html.escape(p["image"])}" alt="{html.escape(p["text"])}" />')
        else:
            out.append('<mj-divider border-width="1px" border-color="#E3E5E8" />')
    return (
        f'<mjml><mj-head><mj-preview>{html.escape(snippet)}</mj-preview><mj-attributes><mj-all font-family="{brand["font"]}, sans-serif" />'
        f'<mj-text font-size="15px" line-height="1.6" color="{brand["text"]}" padding="0 32px 16px" />'
        f'<mj-button background-color="{brand["primary"]}" color="{_on(brand["primary"])}" font-size="15px" border-radius="6px" padding="4px 32px 20px" />'
        '<mj-image padding="0 32px 20px" /><mj-divider padding="4px 32px 20px" /></mj-attributes></mj-head>'
        f'<mj-body background-color="{brand["background"]}"><mj-section padding="12px" /><mj-section background-color="#FFFFFF" padding="32px 0 16px">'
        f'<mj-column>{"".join(out)}</mj-column></mj-section>'
        f'<mj-section padding="16px 0 28px"><mj-column><mj-text font-size="12px" color="#6B7280" align="center">{_inline(legal, "#6B7280")}</mj-text>'
        "</mj-column></mj-section></mj-body></mjml>")


def render(template: dict[str, Any], brand: dict[str, Any], body: str, row: dict[str, Any], brief: dict[str, Any], base: str,
           image: dict[str, str] | None = None) -> str:
    """The email as HTML: a finished body (creatives.message) in the template, for one recipient. image: {url, alt} of the step's
    own picture, shown after its first paragraph. base: the address uploaded images are served from; "" when nobody else can
    reach DAXAGENT: the email then carries them inside itself (delivery.embedded)."""
    fill = lambda text: creatives.render(text, row, brief)[0]  # noqa: E731
    src = lambda url: (f"{base.rstrip('/')}{url}" if base else f"cid:{url.removeprefix('/e/')}") if url.startswith("/e/") else url  # noqa: E731
    color = brand["primary"]
    copy, signature, legal = _split(body, brief)
    content = _parts(copy, color)
    if image:
        content.insert(1, {"type": "image", "image": image["url"], "text": image["alt"], "url": ""})
    if signature:
        name, _, rest = signature.partition("\n")
        content.append({"type": "html", "html": f"<b>{html.escape(name)}</b>" + (f"<br>{html.escape(rest)}" if rest else "")})
    small = {"type": "html", "html": _inline(legal, "#6B7280"), "css": ";font-size:12px;color:#6B7280"}

    if template["style"] == "html":
        # tokens first, escaped, so nothing in the copy or a contact's name is read as a token or as HTML
        page = creatives.TOKEN.sub(lambda m: m[0] if m[1] in ("content", "footer") else html.escape(fill(m[0])), template["html"])
        foot = _simple([small], brand) if legal else ""
        if FOOTER.search(page):
            page = FOOTER.sub(lambda _: foot, page)
        else:  # the address and opt-out line are never left out
            end = page.lower().rfind("</body>")
            page = page[:end] + foot + page[end:] if end >= 0 else page + foot
        return CONTENT.sub(lambda _: _simple(content, brand), page)

    parts: list[dict[str, Any]] = []
    for b in template["blocks"]:
        if b["type"] == "content":
            parts += content
        elif b["type"] == "logo":
            if brand["logo"]:
                parts.append({"type": "image", "image": src(brand["logo"]), "text": brand["company"] or "Logo", "url": brand["website"],
                              "width": brand["logo_width"], "align": b["align"]})
        elif b["type"] == "image":
            if b["image"]:
                parts.append({**b, "image": src(b["image"]), "text": fill(b["text"])})
        elif b["type"] == "button":
            parts.append({**b, "text": fill(b["text"]) or "Button", "url": b["url"] or "#"})
        elif b["type"] == "heading":
            parts.append({"type": "html", "html": f"<b>{html.escape(fill(b['text']))}</b>", "align": b["align"],
                          "css": ";font-size:22px;line-height:1.3", "mj": 'font-size="24px" line-height="1.3"'})
        elif b["type"] == "text":
            parts += [{**p, "align": b["align"]} for p in _parts(fill(b["text"]), color)]
        else:
            parts.append({"type": "divider"})
    if template["style"] == "personal":
        return (f'<div style="font-family:{brand["font"]},sans-serif;font-size:14px;line-height:1.5;color:{brand["text"]}">'
                f"{_simple([*parts, small] if legal else parts, brand)}</div>")
    from mjml import mjml2html

    return mjml2html(_mjml(parts, legal, " ".join(plain(copy).split())[:110], brand))


def shown(m: dict[str, Any], saved: dict[str, Any], row: dict[str, Any], brief: dict[str, Any], base: str, assets: dict[str, dict]) -> tuple[str, bool]:
    """A message from creatives.message as it goes out: (body, is it HTML)."""
    from src.agent_runtime.assets import html_body

    c = assets.get(m["inline_image"])
    if template := pick(saved, m["template_id"]):
        return render(template, saved["brand"], m["body"], row, brief, base, {"url": c["url"], "alt": c["name"]} if c and c["url"] else None), True
    return (html_body(m["body"], c["url"], c["name"]), True) if c and c["url"] else (m["body"], False)


def typed(body: str) -> str:
    """How a mail app shows an email with no design."""
    return f'<div style="font-family:Arial,sans-serif;font-size:14px;line-height:1.5;white-space:pre-wrap">{html.escape(body)}</div>'


def images_dir() -> str:
    return os.path.join(settings.ROOT_DIR, "email_images")


def save_image(data: bytes) -> str:
    """Keep an uploaded logo or picture and return its address (/e/<name>), open to anyone who has it: recipients' mail apps
    load it. Raises ValueError for what mail apps do not show."""
    from PIL import Image as Pil

    try:
        with Pil.open(BytesIO(data)) as img:
            kind = img.format
            if kind == "WEBP":
                out = BytesIO()
                img.save(out, "PNG")
                data, kind = out.getvalue(), "PNG"
            else:
                img.verify()
    except Exception as e:  # Pillow raises many kinds for a file that is not an image
        raise ValueError("Use a PNG, JPEG, GIF or WebP image (mail apps do not show SVG)") from e
    if kind not in TYPES:
        raise ValueError("Use a PNG, JPEG, GIF or WebP image (mail apps do not show SVG)")
    if len(data) > MAX_IMAGE:
        raise ValueError("The image is over 2 MB: use a smaller one, emails must load fast")
    os.makedirs(images_dir(), exist_ok=True)
    name = f"{secrets.token_urlsafe(16)}.{TYPES[kind]}"
    with open(os.path.join(images_dir(), name), "wb") as f:
        f.write(data)
    return f"/e/{name}"
