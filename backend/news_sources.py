"""Read public syndication feeds and find illustrative media, without executing remote content."""
import datetime as dt
from collections import Counter, defaultdict
import email.utils
import hashlib
import html
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
import urllib.parse as urls
from xml.etree import ElementTree as ET


FEEDS = [
    "https://www.chinanews.com.cn/rss/scroll-news.xml",
    "https://www.news.gov.hk/tc/common/html/topstories.rss.xml",
    "https://feeds.bbci.co.uk/zhongwen/simp/rss.xml",
]


def text(value, size=250):
    plain = re.sub(r"<[^>]*>", " ", html.unescape(str(value or "")))
    return " ".join(plain.split())[:size]


def web_url(url, https=False):
    p = urls.urlsplit(url)
    if not p.hostname or p.scheme not in ({"https"} if https else {"http", "https"}) or p.username or p.password \
            or p.port not in (None, 80, 443) or len(url) > 2048 or any(ord(c) <= 32 or c == "\\" for c in url):
        raise ValueError("Invalid public URL.")
    return p


class PublicHTTPS(http.client.HTTPSConnection):
    def connect(self):
        # Connect to the exact IP checked here. The certificate must match the original hostname.
        infos = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        for _, _, _, _, addr in infos:
            ip = ipaddress.ip_address(addr[0])
            if not ip.is_global or ip.is_multicast or ip.is_loopback or ip.is_link_local:
                raise ValueError("Only public HTTPS sources are supported.")
        for family, kind, proto, _, addr in infos:
            sock = socket.socket(family, kind, proto)
            sock.settimeout(self.timeout)
            try:
                sock.connect(addr)
                self.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)
                return
            except OSError:
                sock.close()
        raise OSError("Could not connect to this source.")


def fetch(url, limit=3_000_000, *, output=None, host=None):
    deadline = time.monotonic() + (150 if output else 25)
    for _ in range(4):
        p = web_url(url, True)
        if host and p.hostname != host:
            raise ValueError("Unexpected media host.")
        conn = PublicHTTPS(p.hostname, port=443, timeout=10)
        try:
            path = urls.urlunsplit(("", "", p.path or "/", p.query, ""))
            conn.request("GET", path, headers={"User-Agent": "GristDesktop/0.1 (RSS reader; local user)"})
            res = conn.getresponse()
            if res.status in (301, 302, 303, 307, 308):
                url = urls.urljoin(url, res.getheader("Location") or "")
                continue
            if res.status != 200:
                raise ValueError(f"HTTP {res.status}")
            chunks = []
            total = 0
            while block := res.read(65536):
                total += len(block)
                if total > limit or time.monotonic() > deadline:
                    raise ValueError("Source exceeded the download limit.")
                if output:
                    output.write(block)
                else:
                    chunks.append(block)
            return b"".join(chunks)
        finally:
            conn.close()
    raise ValueError("Too many redirects.")


def timestamp(value):
    if value:
        for parse in (email.utils.parsedate_to_datetime, dt.datetime.fromisoformat):
            try:
                parsed = parse(value.strip())
                if parsed.tzinfo:
                    return int(parsed.timestamp())
            except (ValueError, TypeError, OverflowError, OSError):
                pass
    return None


def key(value):
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def parse_feed(raw, feed):
    if b'<!DOCTYPE' in raw.replace(b'\0', b'').upper() or b'<!ENTITY' in raw.replace(b'\0', b'').upper():
        raise ValueError("Unsupported XML declarations.")
    root = ET.fromstring(raw)
    local = lambda element: element.tag.rsplit("}", 1)[-1].lower()
    if local(root) not in {"rss", "feed", "rdf"}:
        raise ValueError("Expected RSS or Atom.")
    found = {}
    for item in root.iter():
        if local(item) not in {"item", "entry"}:
            continue
        fields = {local(el): el.text or "" for el in item}
        href = next((el.get("href") or el.text for el in item if local(el) == "link"
                     and el.get("rel", "alternate") == "alternate"), "")
        title = text(fields.get("title"))
        if not title or not href:
            continue
        try:
            p = web_url(urls.urljoin(feed, href.strip()))
        except ValueError:
            continue
        query = urls.urlencode([(k, v) for k, v in urls.parse_qsl(p.query, keep_blank_values=True)
                               if not k.lower().startswith("utm_")])
        url = p._replace(fragment="", query=query).geturl()
        when = timestamp(fields.get("pubdate") or fields.get("published") or fields.get("date") or fields.get("updated"))
        summary = text(fields.get("description") or fields.get("summary") or fields.get("content"), 550)
        found[url] = dict(id=key(url), title=title, url=url, host=p.hostname, published=when,
                          summary=summary, feed=feed, revision=key(title + "\n" + summary + str(when)))
        if len(found) >= 150:
            break
    return list(found.values())


def tokens(value):
    words = re.findall(r"[a-z0-9]{2,}|[\u3400-\u9fff]+", value.casefold())
    return {w[i:i+2] for w in words for i in range(len(w)-1)} | set(words)


def matching_phrases(narration, metadata):
    """Keep whole words and the longest shared Chinese phrases for the explanation."""
    if not narration or not metadata:
        return []
    phrases = set()
    for word in re.findall(r"[a-z0-9]{2,}|[\u3400-\u9fff]{2,}", metadata.casefold()):
        if word.isascii():
            if word in narration:
                phrases.add(word)
            continue
        i = 0
        while i + 1 < len(word):
            if word[i:i+2] not in narration:
                i += 1
                continue
            end = i + 2
            while end < len(word) and word[i:end+1] in narration:
                end += 1
            phrases.add(word[i:end])
            i = end
    result = []
    for phrase in sorted(phrases, key=lambda w: (-len(w), w)):
        if not any(phrase in longer for longer in result):
            result.append(phrase)
        if len(result) == 6:
            break
    return result


def clusters(items):
    groups = []
    by_term = defaultdict(list)
    for item in sorted(items, key=lambda x: x["published"] or 0, reverse=True):
        terms = tokens(item["title"])
        # Only compare with headlines sharing at least one term. A full cache has up to 3600 stories.
        matches = Counter(i for term in terms for i in by_term[term])
        for i, overlap in sorted(matches.items(), key=lambda pair: (-pair[1], pair[0])):
            group, other = groups[i]
            if abs((item["published"] or 0) - (group[0]["published"] or 0)) >= 86400:
                continue
            if item["title"] == group[0]["title"] or (
                    overlap >= 4 and overlap / (len(terms) + len(other) - overlap) >= .74):
                group.append(item)
                break
        else:
            for term in terms:
                by_term[term].append(len(groups))
            groups.append(([item], terms))
    return [group for group, _ in groups]


def commons(query, kind):
    if not query.strip() or len(query) > 140 or kind not in {"image", "video"}:
        raise ValueError("Enter a short image or video search.")
    params = dict(action="query", generator="search", gsrnamespace=6, gsrlimit=10, prop="imageinfo",
                  gsrsearch=query + " filetype:" + ("video" if kind == "video" else "bitmap"),
                  iiprop="url|mime|size|extmetadata", iiextmetadatafilter="Artist|LicenseShortName|LicenseUrl|DateTimeOriginal",
                  iiurlwidth=360, format="json", formatversion=2)
    data = json.loads(fetch("https://commons.wikimedia.org/w/api.php?" + urls.urlencode(params)))
    if data.get("error"):
        raise ValueError("Media search failed.")
    found = []
    for page in data.get("query", {}).get("pages", []):
        info = (page.get("imageinfo") or [{}])[0]
        if info.get("mime") not in {"image/jpeg", "image/png", "image/webp", "video/webm", "video/mp4"}:
            continue
        if not info["mime"].startswith(kind + "/"):
            continue
        metadata = info.get("extmetadata", {})
        field = lambda name: text(metadata.get(name, {}).get("value"))
        found.append(dict(id=key(info["url"]), name=text(page["title"].removeprefix("File:")),
                          url=info["descriptionurl"], download=info["url"], thumb=info.get("thumburl", ""),
                          kind=kind, license=field("LicenseShortName"), license_url=field("LicenseUrl"),
                          author=field("Artist"), captured=field("DateTimeOriginal"), size=info.get("size", 0)))
    return found
