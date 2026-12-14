#!/usr/bin/env python3
"""Build the PappaPod Giornale (/giornale/) from the Substack RSS feed.

Substack is only the backend: this script reads the feed, cleans each post's
HTML and writes static pages styled like the rest of pappapod.com.

    python3 tools/build_giornale.py                  # real feed
    python3 tools/build_giornale.py --feed file.xml  # local fixture
    python3 tools/build_giornale.py --out /tmp/site  # write elsewhere

Python 3 stdlib only. Output is deterministic, so an unchanged feed leaves
the pages untouched and the GitHub Action commits nothing.
"""

import argparse
import email.utils
import html
import json
import os
import re
import shutil
import sys
import time
import urllib.parse
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

FEED_URL = "https://pappapod.substack.com/feed"
PUB_HOST = "pappapod.substack.com"
SUBSCRIBE_ACTION = "https://pappapod.substack.com/api/v1/free?nojs=true"
SITE = "https://pappapod.com"
TAGLINE = "Le interviste di PappaPod, da leggere. Lo show, ma scritto."
# Substack's RSS lists only the most recent posts. With fewer items than this
# the feed is complete, so posts missing from it were deleted on Substack.
FEED_PAGE_SIZE = 20

NS = {
    "content": "http://purl.org/rss/1.0/modules/content/",
    "dc": "http://purl.org/dc/elements/1.1/",
}
MESI = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio",
        "agosto", "settembre", "ottobre", "novembre", "dicembre"]

# ---------------------------------------------------------------- feed

def fetch_feed(url, soft_fail=False):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; pappapod-giornale/1.0; +https://pappapod.com/giornale/)",
        "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.5",
    })
    last = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 403:  # Cloudflare blocks datacenter IPs (e.g. GitHub runners); retrying won't help
                break
            time.sleep(5 * (attempt + 1))
        except Exception as e:  # network hiccup
            last = e
            time.sleep(5 * (attempt + 1))
    if soft_fail:
        print(f"::warning::Feed Substack non raggiungibile ({last}); pagine lasciate come sono.")
        raise SystemExit(0)
    raise SystemExit(f"Feed non raggiungibile: {last}")


def slug_from_link(link):
    path = urllib.parse.urlparse(link).path.rstrip("/")
    slug = path.rsplit("/", 1)[-1].lower()
    slug = re.sub(r"[^a-z0-9-]+", "-", slug).strip("-")
    return slug or None


def parse_feed(data):
    root = ET.fromstring(data)
    posts = []
    for item in root.iter("item"):
        link = (item.findtext("link") or "").strip()
        slug = slug_from_link(link)
        if not slug:
            continue
        pub = item.findtext("pubDate")
        ts = email.utils.parsedate_to_datetime(pub).timestamp() if pub else 0
        enc = item.find("enclosure")
        image = enc.get("url") if enc is not None and (enc.get("type") or "").startswith("image") else ""
        posts.append({
            "slug": slug,
            "title": (item.findtext("title") or "").strip(),
            "subtitle": (item.findtext("description") or "").strip(),
            "author": (item.findtext("dc:creator", namespaces=NS) or "").strip(),
            "date": int(ts),
            "image": image,
            "html": item.findtext("content:encoded", namespaces=NS) or "",
        })
    return posts

# ---------------------------------------------------------------- HTML cleaning

VOID = {"img", "br", "hr", "source", "input", "meta", "link", "wbr", "col", "area", "embed", "param", "track"}
KEEP = {"p", "h2", "h3", "h4", "strong", "em", "u", "s", "a", "blockquote", "ul", "ol", "li",
        "figure", "figcaption", "img", "br", "hr", "pre", "code", "sup", "sub", "iframe", "div"}
RENAME = {"b": "strong", "i": "em", "h1": "h2", "h5": "h4", "h6": "h4", "strike": "s", "del": "s"}
DROP = {"script", "style", "form", "button", "svg", "input", "source", "noscript", "select",
        "textarea", "object", "embed", "video", "audio", "template", "head", "title", "meta", "link"}
DROP_CLASS = re.compile(r"subscri|button-wrapper|image-link-expand|share|post-ufi|paywall|restack|like-button|digest-post-embed|tweet-footer")
EMBED_HOSTS = {"www.youtube.com", "www.youtube-nocookie.com", "youtube.com", "player.vimeo.com",
               "open.spotify.com", "embed.podcasts.apple.com", "w.soundcloud.com"}


class Node:
    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag, attrs=None):
        self.tag, self.attrs, self.children = tag, dict(attrs or {}), []


class TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#root")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = Node(tag, [(k, v or "") for k, v in attrs])
        self.stack[-1].children.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1].children.append(Node(tag, [(k, v or "") for k, v in attrs]))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def text_of(node):
    if isinstance(node, str):
        return node
    return "".join(text_of(c) for c in node.children)


def has_media(node):
    if isinstance(node, str):
        return False
    return node.tag in ("img", "iframe") or any(has_media(c) for c in node.children)


def safe_url(url):
    url = (url or "").strip()
    scheme = urllib.parse.urlparse(url).scheme.lower()
    return url if scheme in ("http", "https", "mailto", "") and not url.lower().startswith("javascript") else ""


def rewrite_href(href, known_slugs):
    u = urllib.parse.urlparse(href)
    if u.netloc.lower() in (PUB_HOST, "www." + PUB_HOST):
        m = re.match(r"^/p/([^/?#]+)", u.path)
        if m:
            slug = slug_from_link("/p/" + m.group(1))
            return f"/giornale/{slug}/" + (f"#{u.fragment}" if u.fragment else "")
        if u.path in ("", "/", "/archive"):
            return "/giornale/"
    return href


def is_subscribe_link(href):
    h = href.lower()
    return ("substack.com" in h and ("/subscribe" in h or "action=share" in h)) or "/subscribe?" in h


def clean(node, known_slugs):
    """Return a list of cleaned nodes/strings for this node."""
    if isinstance(node, str):
        return [node]
    tag = RENAME.get(node.tag, node.tag)
    cls = node.attrs.get("class", "")
    if tag in DROP or (cls and DROP_CLASS.search(cls)):
        return []
    kids = []
    for c in node.children:
        kids.extend(clean(c, known_slugs))

    if tag == "a":
        href = safe_url(node.attrs.get("href"))
        if href and is_subscribe_link(href):
            return []
        if "image-link" in cls or not href:
            return kids  # unwrap: images link to the CDN original, not useful
        out = Node("a", {"href": rewrite_href(href, known_slugs)})
        if "footnote" in cls:
            out.attrs["class"] = "fn"
        nid = node.attrs.get("id", "")
        if nid.startswith("footnote"):
            out.attrs["id"] = nid
        out.children = kids
        return [out]

    if tag == "img":
        src = safe_url(node.attrs.get("src"))
        if not src or not src.startswith("http"):
            return []
        out = Node("img", {"src": src, "alt": node.attrs.get("alt", ""), "loading": "lazy", "decoding": "async"})
        for k in ("width", "height"):
            v = node.attrs.get(k, "")
            if v.isdigit():
                out.attrs[k] = v
        return [out]

    if tag == "iframe":
        src = safe_url(node.attrs.get("src"))
        if urllib.parse.urlparse(src).netloc.lower() not in EMBED_HOSTS:
            return []
        out = Node("iframe", {"src": src, "loading": "lazy", "allowfullscreen": "",
                              "allow": "autoplay; encrypted-media; picture-in-picture",
                              "title": node.attrs.get("title", "Embed")})
        wrap = Node("div", {"class": "embed" + (" audio" if "spotify" in src or "podcasts.apple" in src else "")})
        wrap.children = [out]
        return [wrap]

    if tag == "div":
        if cls.split() and cls.split()[0] == "footnote":
            out = Node("div", {"class": "footnote"})
            out.children = kids
            return [out]
        return kids  # Substack wraps everything in divs; flatten them

    if tag not in KEEP:
        return kids  # span, picture, section, etc.

    out = Node(tag)
    if tag == "ol" and node.attrs.get("start", "").isdigit():
        out.attrs["start"] = node.attrs["start"]
    out.children = kids
    if tag in ("p", "li", "h2", "h3", "h4", "blockquote", "figcaption", "strong", "em") \
            and not text_of(out).strip() and not has_media(out):
        return []
    return [out]


def mark_questions(nodes):
    """A paragraph made only of bold text is a question: <p class="q">."""
    for n in nodes:
        if isinstance(n, str) or n.tag != "p":
            continue
        meaningful = [c for c in n.children if not (isinstance(c, str) and not c.strip())
                      and not (isinstance(c, Node) and c.tag == "br")]
        if meaningful and all(isinstance(c, Node) and c.tag == "strong" for c in meaningful):
            n.attrs["class"] = "q"
            n.children = [x for c in meaningful for x in c.children]


def serialize(nodes):
    out = []
    for n in nodes:
        if isinstance(n, str):
            out.append(html.escape(n, quote=False))
            continue
        attrs = "".join(f' {k}="{html.escape(v)}"' if v != "" or k == "alt" else f" {k}"
                        for k, v in n.attrs.items())
        if n.tag in VOID:
            out.append(f"<{n.tag}{attrs}>")
        else:
            inner = serialize(n.children)
            out.append(f"<{n.tag}{attrs}>{inner}</{n.tag}>")
            if n.tag in ("p", "h2", "h3", "h4", "figure", "blockquote", "ul", "ol", "div", "hr"):
                out.append("\n")
    return "".join(out)


def clean_html(raw, known_slugs):
    tb = TreeBuilder()
    tb.feed(raw)
    tb.close()
    nodes = []
    for c in tb.root.children:
        nodes.extend(clean(c, known_slugs))
    # top-level stray text becomes a paragraph
    nodes = [n for n in nodes if not (isinstance(n, str) and not n.strip())]
    mark_questions(nodes)
    return serialize(nodes).strip()


def cdn_origin(url):
    """Substack CDN URLs wrap the original S3 URL; return that for comparisons."""
    m = re.search(r"(https?%3A%2F%2F[^\s\"']+)$", url or "")
    return urllib.parse.unquote(m.group(1)) if m else (url or "")

# ---------------------------------------------------------------- templates

CSS = r"""
@font-face{font-family:"TT";src:url(/fonts/tiktoksans-bold.woff2) format("woff2");font-weight:700;font-display:swap}
:root{--bg:#2F7AA3;--ink:#FCF19C;--hi:#fff;--deep:#245f80;--line:rgba(252,241,156,.35);
--sans:"TT",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
--serif:"Iowan Old Style","Charter","Source Serif Pro",Georgia,"Times New Roman",serif;
--pad:clamp(22px,5vw,56px)}
*{box-sizing:border-box;margin:0}
html{-webkit-text-size-adjust:100%}
body{background:var(--bg);color:var(--ink);font:18px/1.6 var(--serif);-webkit-font-smoothing:antialiased;
padding:0 max(var(--pad),env(safe-area-inset-right)) env(safe-area-inset-bottom) max(var(--pad),env(safe-area-inset-left))}
a{color:inherit}
img{max-width:100%;height:auto;display:block}
.wrap{max-width:1120px;margin:0 auto}
.top{display:flex;justify-content:space-between;align-items:center;gap:16px;padding:22px 0;border-bottom:2px solid var(--ink);
font:700 14px/1 var(--sans);letter-spacing:.06em;text-transform:uppercase}
.top a{text-decoration:none}
.top .home{display:flex;align-items:center;gap:10px}
.top .home img{width:32px;height:32px;border-radius:7px}
.top .cta{border:2px solid var(--ink);border-radius:999px;padding:9px 14px}
.top .cta:hover{background:var(--ink);color:var(--bg)}
.mast{padding:clamp(36px,7vw,84px) 0 clamp(28px,5vw,56px);border-bottom:2px solid var(--ink)}
.mast h1{font:700 clamp(68px,17vw,212px)/.82 var(--sans);letter-spacing:-.045em;margin-left:-.04em}
.mast p{font:italic clamp(19px,2.4vw,26px)/1.35 var(--serif);max-width:30ch;margin-top:clamp(18px,3vw,30px)}
.kicker{font:700 13px/1.3 var(--sans);letter-spacing:.12em;text-transform:uppercase}
/* issue list */
.issues{list-style:none;padding:0}
.issue{border-bottom:1px solid var(--line)}
.issue a{display:grid;grid-template-columns:1fr;gap:18px;padding:clamp(28px,4vw,44px) 0;text-decoration:none}
.issue h2{font:700 clamp(30px,5.2vw,56px)/1.02 var(--sans);letter-spacing:-.02em;color:var(--hi);margin:10px 0 12px;text-wrap:balance}
.issue p.dek{font-size:clamp(18px,2vw,21px);line-height:1.45;max-width:46ch}
.issue img{width:100%;aspect-ratio:4/3;object-fit:cover;border-radius:4px}
.issue a:hover h2{text-decoration:underline;text-decoration-thickness:3px;text-underline-offset:6px}
@media(min-width:760px){.issue a{grid-template-columns:1fr minmax(220px,38%);gap:48px;align-items:center}
.issue.first a{grid-template-columns:1fr 1fr}.issue.first h2{font-size:clamp(44px,6.4vw,80px)}.issue img{order:2}}
.empty{padding:clamp(40px,8vw,96px) 0;display:grid;gap:36px;border-bottom:1px solid var(--line)}
.empty h2{font:700 clamp(40px,7vw,84px)/.98 var(--sans);margin-top:12px;letter-spacing:-.03em;color:var(--hi);max-width:12ch}
.empty p:not(.kicker){font-size:clamp(19px,2.2vw,23px);max-width:34ch}
.empty img{width:min(72%,380px);border-radius:10px;transform:rotate(-2deg);box-shadow:0 18px 40px rgba(0,0,0,.25)}
@media(min-width:760px){.empty{grid-template-columns:1.3fr 1fr;align-items:center}.empty img{justify-self:end}}
/* article */
.hed{padding:clamp(36px,7vw,88px) 0 clamp(24px,4vw,40px);max-width:980px}
.hed h1{font:700 clamp(42px,8.4vw,112px)/.95 var(--sans);letter-spacing:-.035em;color:var(--hi);margin:16px 0 22px;text-wrap:balance}
.hed .dek{font:italic clamp(21px,2.8vw,30px)/1.35 var(--serif);max-width:32ch}
.hed .by{font:700 14px/1.3 var(--sans);letter-spacing:.08em;text-transform:uppercase;margin-top:26px}
.hero{margin:0 0 clamp(36px,6vw,72px)}
.hero img{width:100%;max-height:78vh;object-fit:cover;border-radius:4px}
.body{max-width:680px;margin:0 auto;font-size:clamp(18px,1.9vw,20px);line-height:1.62}
.body>*+*{margin-top:1.05em}
.body>p:first-child{font-size:1.18em;line-height:1.5}
.body .q{font:700 1.06em/1.32 var(--sans);color:var(--hi);margin-top:2.1em;letter-spacing:-.005em}
.body .q+p{margin-top:.7em}
.body h2,.body h3,.body h4{font-family:var(--sans);font-weight:700;color:var(--hi);line-height:1.1;margin-top:2em;letter-spacing:-.015em}
.body h2{font-size:clamp(30px,4vw,40px)}.body h3{font-size:clamp(24px,3vw,30px)}.body h4{font-size:21px}
.body blockquote{font:700 clamp(28px,4.2vw,42px)/1.12 var(--sans);letter-spacing:-.02em;color:var(--ink);
border-top:2px solid var(--ink);border-bottom:2px solid var(--ink);padding:.7em 0;margin:1.6em 0}
.body blockquote p+p{margin-top:.5em}
.body figure{margin:2em 0}
.body figure img,.body>img{border-radius:4px;margin:0 auto}
@media(min-width:900px){.body figure{margin-left:-90px;margin-right:-90px}}
.body figcaption{font:700 13px/1.4 var(--sans);letter-spacing:.04em;margin-top:10px;opacity:.85}
.body a{text-decoration-thickness:1px;text-underline-offset:3px}
.body a:hover{color:var(--hi)}
.body ul,.body ol{padding-left:1.3em}.body li+li{margin-top:.4em}
.body hr{border:0;height:auto;text-align:center;margin:2.4em 0}
.body hr::after{content:"✳ ✳ ✳";font:700 16px var(--sans);letter-spacing:.6em}
.body pre{white-space:pre-wrap;font-size:15px}
.body .embed{position:relative;aspect-ratio:16/9}.body .embed.audio{aspect-ratio:auto;height:232px}
.body .embed iframe{position:absolute;inset:0;width:100%;height:100%;border:0;border-radius:6px}
.body .footnote{font-size:15px;display:flex;gap:.6em;border-top:1px solid var(--line);padding-top:.8em}
.body .footnote p{margin:0}
.body a.fn{font:700 .7em var(--sans);vertical-align:super;text-decoration:none}
.end{text-align:center;font:700 22px var(--sans);margin:2.2em 0 0}
/* subscribe */
.sub{margin:clamp(48px,8vw,96px) 0;padding:clamp(28px,5vw,56px);background:var(--ink);color:var(--bg);border-radius:18px}
.sub h2{font:700 clamp(32px,5vw,56px)/1 var(--sans);letter-spacing:-.025em;max-width:14ch}
.sub p{font-size:clamp(17px,2vw,20px);margin:14px 0 24px;max-width:40ch}
.sub form{display:flex;flex-wrap:wrap;gap:10px;max-width:560px}
.sub input{flex:1 1 220px;min-width:0;height:56px;padding:0 18px;border:2px solid var(--bg);border-radius:12px;background:#fffdf0;
color:#123;font:17px var(--serif)}
.sub input:focus{outline:3px solid var(--bg);outline-offset:2px}
.sub button{flex:0 0 auto;height:56px;padding:0 26px;border:0;border-radius:12px;background:var(--bg);color:var(--ink);
font:700 17px var(--sans);cursor:pointer}
.sub button:hover{background:var(--deep)}
.sub small{display:block;margin-top:14px;font:700 12px/1.4 var(--sans);letter-spacing:.06em;text-transform:uppercase;opacity:.75}
@media(max-width:480px){.sub button{flex:1 1 100%}}
.more>h2{font:700 13px/1 var(--sans);letter-spacing:.12em;text-transform:uppercase;padding-bottom:14px;border-bottom:2px solid var(--ink)}
footer{border-top:2px solid var(--ink);padding:26px 0 40px;display:flex;flex-wrap:wrap;justify-content:space-between;gap:12px;
font:700 13px/1.4 var(--sans);letter-spacing:.06em;text-transform:uppercase}
footer a{text-decoration:none}footer a:hover{text-decoration:underline}
.sr{position:absolute;left:-9999px}
"""


def e(s):
    return html.escape(s or "", quote=True)


def fmt_date(ts):
    t = time.gmtime(ts)
    return f"{t.tm_mday} {MESI[t.tm_mon - 1]} {t.tm_year}"


def page(title, desc, path, body, image=None, og_type="website"):
    image = image or f"{SITE}/img/og.jpg"
    return f"""<!DOCTYPE html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{e(title)}</title>
<meta name="description" content="{e(desc)}">
<link rel="canonical" href="{SITE}{path}">
<meta property="og:type" content="{og_type}">
<meta property="og:url" content="{SITE}{path}">
<meta property="og:title" content="{e(title)}">
<meta property="og:description" content="{e(desc)}">
<meta property="og:image" content="{e(image)}">
<meta name="twitter:card" content="summary_large_image">
<meta name="theme-color" content="#2F7AA3">
<link rel="icon" href="/img/favicon.png">
<link rel="alternate" type="application/rss+xml" title="PappaPod Giornale" href="{FEED_URL}">
<link rel="preload" href="/fonts/tiktoksans-bold.woff2" as="font" type="font/woff2" crossorigin>
<link rel="stylesheet" href="/giornale/giornale.css">
</head>
<body>
<div class="wrap">
<nav class="top"><a class="home" href="/"><img src="/img/favicon.png" alt="" width="32" height="32">PappaPod</a><a class="cta" href="#iscriviti">Iscriviti</a></nav>
{body}
<footer><a href="/giornale/">Giornale</a><a href="/">Lo show: ascolta e guarda</a><a href="https://ig.me/m/pappapaolo">Instagram</a></footer>
</div>
</body>
</html>
"""


def subscribe_block(heading="Il giornale, nella tua casella."):
    return f"""<section class="sub" id="iscriviti">
<h2>{e(heading)}</h2>
<p>Ogni intervista di PappaPod, messa per iscritto. Lo show, da leggere quando vuoi.</p>
<form action="{SUBSCRIBE_ACTION}" method="post">
<label class="sr" for="email">Email</label>
<input id="email" type="email" name="email" placeholder="la tua email" autocomplete="email" required>
<button type="submit">Iscriviti</button>
</form>
<small>Gratis. Ti disiscrivi quando vuoi.</small>
</section>"""


def issue_item(p, first=False):
    lazy = "" if first else ' loading="lazy"'
    img = f'<img src="{e(p["image"])}" alt=""{lazy} decoding="async">' if p.get("image") else ""
    dek = f'<p class="dek">{e(p["subtitle"])}</p>' if p.get("subtitle") else ""
    return (f'<li class="issue{" first" if first else ""}"><a href="/giornale/{p["slug"]}/">'
            f'<div><p class="kicker">N° {p["n"]} · {fmt_date(p["date"])}</p><h2>{e(p["title"])}</h2>{dek}</div>{img}</a></li>')


def index_page(posts):
    mast = f'<header class="mast"><h1>Giornale</h1><p>{e(TAGLINE)}</p></header>'
    if posts:
        items = "\n".join(issue_item(p, i == 0) for i, p in enumerate(posts))
        body = f'{mast}\n<main><h1 class="sr">Tutti i numeri</h1><ol class="issues" reversed>\n{items}\n</ol></main>\n{subscribe_block()}'
    else:
        body = f"""{mast}
<main class="empty">
<div><p class="kicker">N° 1 · in arrivo</p><h2>Il primo numero sta arrivando.</h2>
<p style="margin-top:20px">Stiamo trascrivendo le interviste di PappaPod. Lascia la tua email e te lo mandiamo appena esce.</p></div>
<img src="/img/cover.jpg" width="900" height="900" alt="PappaPod con Paolo Puglielli">
</main>
{subscribe_block("Fatti trovare pronto.")}"""
    return page("Giornale · PappaPod", TAGLINE, "/giornale/", body)


def post_page(p, posts, known_slugs):
    body_html = clean_html(p["html"], known_slugs)
    hero = ""
    if p.get("image") and cdn_origin(p["image"]) not in {cdn_origin(u) for u in re.findall(r'src="([^"]+)"', body_html)}:
        hero = f'<figure class="hero"><img src="{e(p["image"])}" alt=""></figure>'
    dek = f'<p class="dek">{e(p["subtitle"])}</p>' if p.get("subtitle") else ""
    by = f'<p class="by">Di {e(p["author"])}</p>' if p.get("author") else ""
    others = [q for q in posts if q["slug"] != p["slug"]][:3]
    more = ""
    if others:
        more = ('<section class="more"><h2>Altri numeri</h2><ol class="issues">'
                + "".join(issue_item(q) for q in others) + "</ol></section>")
    body = f"""<article>
<header class="hed"><p class="kicker"><a href="/giornale/" style="text-decoration:none">Giornale</a> · N° {p["n"]} · {fmt_date(p["date"])}</p>
<h1>{e(p["title"])}</h1>{dek}{by}</header>
{hero}
<div class="body">
{body_html}
<p class="end" aria-hidden="true">✳</p>
</div>
</article>
{subscribe_block()}
{more}"""
    return page(f'{p["title"]} · PappaPod Giornale', p.get("subtitle") or TAGLINE,
                f'/giornale/{p["slug"]}/', body, image=p.get("image"), og_type="article")

# ---------------------------------------------------------------- main

def write_if_changed(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == text:
                return False
    except FileNotFoundError:
        pass
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return True


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--feed", help="local RSS file instead of the live feed")
    ap.add_argument("--soft-fail", action="store_true",
                    help="if the feed can't be fetched, warn and exit 0 without touching pages")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."),
                    help="site root (default: repo root)")
    args = ap.parse_args()

    data = open(args.feed, "rb").read() if args.feed else fetch_feed(FEED_URL, args.soft_fail)
    feed_posts = parse_feed(data)
    out = os.path.join(args.out, "giornale")
    manifest_path = os.path.join(out, "posts.json")

    # Keep metadata of older posts that dropped out of the (paginated) feed.
    known = {}
    if os.path.exists(manifest_path):
        for m in json.load(open(manifest_path, encoding="utf-8")):
            known[m["slug"]] = m
    feed_complete = len(feed_posts) < FEED_PAGE_SIZE
    if feed_complete:
        for slug in list(known):
            if slug not in {p["slug"] for p in feed_posts}:
                del known[slug]
                shutil.rmtree(os.path.join(out, slug), ignore_errors=True)
                print(f"rimosso {slug}")
    for p in feed_posts:
        known[p["slug"]] = {k: p[k] for k in ("slug", "title", "subtitle", "author", "date", "image")}

    posts = sorted(known.values(), key=lambda m: (m["date"], m["slug"]))
    for i, m in enumerate(posts, 1):
        m["n"] = i
    posts.reverse()  # newest first
    numbers = {m["slug"]: m["n"] for m in posts}

    changed = []
    if write_if_changed(os.path.join(out, "giornale.css"), CSS.lstrip()):
        changed.append("giornale.css")
    if write_if_changed(os.path.join(out, "index.html"), index_page(posts)):
        changed.append("index.html")
    for p in feed_posts:
        p["n"] = numbers[p["slug"]]
        if write_if_changed(os.path.join(out, p["slug"], "index.html"), post_page(p, posts, set(known))):
            changed.append(p["slug"])
    manifest = json.dumps([{k: v for k, v in m.items() if k != "n"} for m in posts],
                          ensure_ascii=False, indent=1) + "\n"
    if write_if_changed(manifest_path, manifest):
        changed.append("posts.json")
    print(f"{len(feed_posts)} post nel feed, {len(posts)} in archivio; aggiornati: {', '.join(changed) or 'niente'}")


if __name__ == "__main__":
    main()
