#!/usr/bin/env python3
"""Build the PappaPod Newsletter (/newsletter/) from the Substack RSS feed.

Substack is only the backend: this script reads the feed, cleans each post's
HTML and writes static pages styled like the rest of pappapod.com.

    python3 tools/build_newsletter.py                  # real feed
    python3 tools/build_newsletter.py --feed file.xml  # local fixture
    python3 tools/build_newsletter.py --out /tmp/site  # write elsewhere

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
    # Substack's CDN serves /feed stale for a while after publishing; a query string bypasses it.
    url += ("&" if "?" in url else "?") + f"nocache={int(time.time())}"
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; pappapod-newsletter/1.0; +https://pappapod.com/newsletter/)",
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
            "title": html.unescape(item.findtext("title") or "").strip(),
            "subtitle": html.unescape(item.findtext("description") or "").strip(),  # CDATA holds entities (&#242;)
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
            return f"/newsletter/{slug}/" + (f"#{u.fragment}" if u.fragment else "")
        if u.path in ("", "/", "/archive"):
            return "/newsletter/"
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
:root{--ink:#111;--mute:#6b6b6b;--line:#e6e6e6;--bg:#fff;--blue:#2F7AA3;
--sans:-apple-system,BlinkMacSystemFont,"Helvetica Neue",Helvetica,Arial,sans-serif;--bold:"TT",var(--sans);
--serif:"Iowan Old Style",Charter,Georgia,serif}
*{box-sizing:border-box;margin:0}
html{-webkit-text-size-adjust:100%}
body{background:var(--bg);color:var(--ink);font:17px/1.6 var(--sans);-webkit-font-smoothing:antialiased}
a{color:inherit}
img{max-width:100%;height:auto;display:block}
.wrap{max-width:720px;margin:0 auto;padding:0 max(22px,env(safe-area-inset-left)) env(safe-area-inset-bottom)}
.top{display:flex;justify-content:space-between;align-items:center;padding:18px 0;font:700 15px/1 var(--bold)}
.top a{text-decoration:none;display:flex;align-items:center;gap:10px}
.top img{width:34px;height:34px;border-radius:8px}
.top .cta{font:600 14px var(--sans);color:var(--mute)}
/* list (newsletter index + home) */
.nl-head{padding:48px 0 8px}
.nl-head h1,.nl-head h2{font:700 34px/1.05 var(--bold);letter-spacing:-.02em}
.nl-head p{color:var(--mute);margin-top:8px}
.list{list-style:none;padding:0}
.item a{display:flex;gap:18px;align-items:flex-start;padding:22px 0;border-bottom:1px solid var(--line);text-decoration:none}
.item:first-child a{border-top:1px solid var(--line)}
.item img{width:96px;height:96px;object-fit:cover;border-radius:6px;flex:none}
.item .meta{font-size:13px;color:var(--mute)}
.item h3{font:700 20px/1.2 var(--bold);letter-spacing:-.01em;margin:4px 0 6px}
.item p.dek{font-size:15px;line-height:1.45;color:#333}
.item a:hover h3{text-decoration:underline}
@media(min-width:600px){.item img{width:150px;height:150px}.item h3{font-size:23px}}
.soon{padding:28px 0;border-top:1px solid var(--line);border-bottom:1px solid var(--line);color:var(--mute)}
/* article */
.hed{padding:40px 0 28px}
.hed .meta{font-size:14px;color:var(--mute)}
.hed h1{font:700 clamp(32px,7vw,48px)/1.06 var(--bold);letter-spacing:-.02em;margin:10px 0 14px;text-wrap:balance}
.hed .dek{font:clamp(19px,2.6vw,22px)/1.4 var(--serif);color:#333}
.hero{margin:0 0 32px}.hero img{width:100%;border-radius:6px}
.body{font:19px/1.65 var(--serif)}
.body>*+*{margin-top:1em}
.body .q{font:700 17px/1.4 var(--sans);margin-top:2em}
.body .q+p{margin-top:.5em}
.body h2,.body h3,.body h4{font:700 24px/1.2 var(--bold);margin-top:1.8em;letter-spacing:-.01em}
.body blockquote{font:700 clamp(24px,4.5vw,30px)/1.2 var(--bold);letter-spacing:-.015em;margin:1.6em 0;padding-left:18px;border-left:4px solid var(--ink)}
.body figure{margin:1.8em 0}.body figure img,.body>img{border-radius:6px}
.body figcaption{font:13px/1.4 var(--sans);color:var(--mute);margin-top:8px}
.body a{text-underline-offset:3px}
.body ul,.body ol{padding-left:1.3em}.body li+li{margin-top:.35em}
.body hr{border:0;border-top:1px solid var(--line);margin:2.2em 0}
.body .embed{position:relative;aspect-ratio:16/9}.body .embed.audio{aspect-ratio:auto;height:232px}
.body .embed iframe{position:absolute;inset:0;width:100%;height:100%;border:0;border-radius:6px}
.body .footnote{font:14px/1.5 var(--sans);color:var(--mute);display:flex;gap:.5em}
.body a.fn{font-size:.7em;vertical-align:super;text-decoration:none}
/* subscribe */
.sub{margin:48px 0;padding:24px;border:1px solid var(--line);border-radius:12px}
.sub h2{font:700 22px/1.2 var(--bold)}
.sub p{color:var(--mute);font-size:15px;margin:6px 0 16px}
.sub form{display:flex;gap:8px}
.sub input{flex:1;min-width:0;height:50px;padding:0 14px;border:1px solid #ccc;border-radius:10px;font:16px var(--sans);background:#fff;color:var(--ink)}
.sub input:focus{outline:2px solid var(--ink);outline-offset:1px;border-color:transparent}
.sub button{height:50px;padding:0 20px;border:0;border-radius:10px;background:#000;color:#fff;font:700 16px var(--bold);cursor:pointer}
.more h2{font:700 15px var(--bold);margin:0 0 4px}
footer{padding:36px 0 48px;font-size:14px;color:var(--mute);display:flex;gap:18px;flex-wrap:wrap}
footer a{text-decoration:none}footer a:hover{color:var(--ink)}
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
<link rel="icon" href="/img/favicon.png">
<link rel="alternate" type="application/rss+xml" title="PappaPod Newsletter" href="{FEED_URL}">
<link rel="stylesheet" href="/newsletter/newsletter.css">
</head>
<body>
<div class="wrap">
<nav class="top"><a href="/"><img src="/img/cover.jpg" alt="" width="34" height="34">PappaPod</a><a class="cta" href="#iscriviti">Iscriviti</a></nav>
{body}
<footer><a href="/">Ascolta lo show</a><a href="/newsletter/">Newsletter</a><a href="https://www.instagram.com/pappa.pod/">Instagram</a></footer>
</div>
</body>
</html>
"""


def subscribe_block():
    return f"""<section class="sub" id="iscriviti">
<h2>La newsletter di PappaPod</h2>
<p>Le interviste dello show, da leggere. Gratis, nella tua email.</p>
<form action="{SUBSCRIBE_ACTION}" method="post">
<label class="sr" for="email">Email</label>
<input id="email" type="email" name="email" placeholder="La tua email" autocomplete="email" required>
<button type="submit">Iscriviti</button>
</form>
</section>"""


def issue_item(p):
    img = f'<img src="{e(p["image"])}" alt="" loading="lazy" decoding="async">' if p.get("image") else ""
    dek = f'<p class="dek">{e(p["subtitle"])}</p>' if p.get("subtitle") else ""
    return (f'<li class="item"><a href="/newsletter/{p["slug"]}/">{img}'
            f'<div><p class="meta">{fmt_date(p["date"])}</p><h3>{e(p["title"])}</h3>{dek}</div></a></li>')


def list_html(posts):
    if not posts:
        return '<p class="soon">La prima intervista esce a breve.</p>'
    return '<ol class="list">' + "".join(issue_item(p) for p in posts) + "</ol>"


def index_page(posts):
    body = (f'<header class="nl-head"><h1>Newsletter</h1><p>{e(TAGLINE)}</p></header>\n'
            f'<main>{list_html(posts)}</main>\n{subscribe_block()}')
    return page("Newsletter · PappaPod", TAGLINE, "/newsletter/", body)


def home_section(posts):
    """The articles block under the buttons on the home page."""
    return (f'<section class="home-nl"><div class="wrap">'
            f'<header class="nl-head"><h2>Newsletter</h2><p>{e(TAGLINE)}</p></header>'
            f'{list_html(posts[:6])}'
            + ('<p style="margin-top:18px"><a href="/newsletter/">Tutte le interviste →</a></p>' if len(posts) > 6 else "")
            + f'{subscribe_block()}</div></section>')


def post_page(p, posts, known_slugs):
    body_html = clean_html(p["html"], known_slugs)
    hero = ""
    if p.get("image") and cdn_origin(p["image"]) not in {cdn_origin(u) for u in re.findall(r'src="([^"]+)"', body_html)}:
        hero = f'<figure class="hero"><img src="{e(p["image"])}" alt=""></figure>'
    dek = f'<p class="dek">{e(p["subtitle"])}</p>' if p.get("subtitle") else ""
    others = [q for q in posts if q["slug"] != p["slug"]][:3]
    more = ('<section class="more"><h2>Altre interviste</h2><ol class="list">'
            + "".join(issue_item(q) for q in others) + "</ol></section>") if others else ""
    body = f"""<article>
<header class="hed"><p class="meta">{fmt_date(p["date"])}</p><h1>{e(p["title"])}</h1>{dek}</header>
{hero}
<div class="body">
{body_html}
</div>
</article>
{subscribe_block()}
{more}"""
    return page(f'{p["title"]} · PappaPod', p.get("subtitle") or TAGLINE,
                f'/newsletter/{p["slug"]}/', body, image=p.get("image"), og_type="article")


def update_home(root, posts):
    path = os.path.join(root, "index.html")
    text = open(path, encoding="utf-8").read()
    new = re.sub(r"<!--newsletter-->.*?<!--/newsletter-->",
                 lambda m: "<!--newsletter-->" + home_section(posts) + "<!--/newsletter-->", text, flags=re.S)
    return write_if_changed(path, new)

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
    out = os.path.join(args.out, "newsletter")
    manifest_path = os.path.join(out, "posts.json")

    # Keep metadata of older posts that dropped out of the (paginated) feed.
    known = {}
    if os.path.exists(manifest_path):
        for m in json.load(open(manifest_path, encoding="utf-8")):
            known[m["slug"]] = m
    # An empty feed is more likely a stale cache than every post deleted: keep the archive.
    feed_complete = 0 < len(feed_posts) < FEED_PAGE_SIZE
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
    if write_if_changed(os.path.join(out, "newsletter.css"), CSS.lstrip()):
        changed.append("newsletter.css")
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
    if update_home(args.out, posts):
        changed.append("home")
    print(f"{len(feed_posts)} post nel feed, {len(posts)} in archivio; aggiornati: {', '.join(changed) or 'niente'}")


if __name__ == "__main__":
    main()
