"""Signal ⑨: what was just listed where people launch, rank and talk about things.

Each feed reads one list and the radar keeps what it has not seen before (state/feeds.json.gz);
the first run of a feed only takes its snapshot. Names go to the leads like any other signal.

Free:
- Product Hunt's Atom feed of featured launches;
- Show HN on Hacker News (Algolia's API), posts with `hn_points` or more;
- OpenRouter's model list and Civitai's newest checkpoints: new model names;
- the App Store's top-grossing apps per genre (Apple's RSS; the legacy feed, which has grossing
  and genres, first, the marketing-tools one when it fails);
- new entries in awesome lists on GitHub (`awesome`: raw README URLs).

Paid, small:
- `google_new`: pages Google indexed in the last week under a path (DataForSEO through AIsa, about
  $0.02 a path, AIsa media credits): Figma community plugins, There's An AI For That tool pages,
  Chrome Web Store items. The sites themselves are not touched: Figma answers bots with 403 and
  There's An AI For That with a Cloudflare challenge.
- `trending`: trending searches on Douyin and TikTok, trending TikTok hashtags and Reddit's
  trending searches (TikHub through AIsa, $0.001 each), kept only when they name a tool, an
  effect, a template or AI.
- `rising`: the root-word method. For each seed ("ai generator", "ai detector", "ai converter" ...)
  the searches Google Trends calls rising next to it this month (GoAnyAPI, 6 credits a seed).
"""
from __future__ import annotations

import html
import json
import os
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import UA, aisa, goanyapi, snap
from .i18n import t

TIMEOUT = 20
SERP = "post_dataforseo_serp_google_organic_live_regular"
# "AI换脸" has no word boundary between I and 换, so the Latin words are fenced by letters, not by \b.
# TikTok names what is trending, not a tool ("Stranger Things Video Trend", "mrs doubtfire dance
# trend"): on 2026-11-08 its 95 trending searches held no tool word at all, so trend and meme words count.
TOOLISH = re.compile(r"(?<![a-z])(ai|app|tool|generator|filter|effect|template|prompt|editor|maker|bot|gpt|agent|plugin|extension|"
                     r"converter|translator|avatar|trend|meme|viral|dance|edit|clip|reel)s?(?![a-z])"
                     r"|特效|模板|滤镜|工具|生成|剪辑|一键|智能|插件", re.I)
class FeedError(aisa.AisaError):
    """A feed that ran, spent money and failed: the cost still reaches the run's total."""
    def __init__(self, msg: str, cost: int = 0):
        super().__init__(msg)
        self.cost = cost


_SERP_DATE = re.compile(r"^\d+\s+(?:second|minute|hour|day|week|month|year)s?\s+ago\s+[—–-]\s*", re.I)
NOTE = {"google_new": "note_feed_google_new"}      # a feed whose label does not fit the generic sentence
LABEL = {"producthunt": "Product Hunt", "hn": "Show HN", "openrouter": "OpenRouter", "civitai": "Civitai", "appstore": "App Store",
         "awesome": "awesome list", "taaft": "There's An AI For That", "google_new": "Google, new this week",
         "trending": "trending", "rising": "rising with", "reddit_asks": "Reddit"}


def get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json, application/xml;q=0.9, */*;q=0.8"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
        return res.read()


def recent(stamp: str, days: int = 2) -> bool:
    """Whether an ISO date or datetime falls in the last `days` days."""
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).days < days


def clean(text: str, n: int = 200) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text or "")).split())[:n]


PH_API = "https://api.producthunt.com/v2/api/graphql"
PH_QUERY = """
query ($after: DateTime, $cursor: String) {
  posts(postedAfter: $after, featured: true, first: 20, order: VOTES, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    edges { node { name tagline slug url votesCount commentsCount productLinks { url type } } }
  }
}"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs) -> None:
        return None


_PH_OPENER = urllib.request.build_opener(_NoRedirect)


def ph_real_url(link: str) -> str:
    """The site behind a Product Hunt outbound link. Every link in the API is producthunt.com/r/…;
    its GET is a Cloudflare challenge, but a HEAD that does not follow answers 301 with the URL."""
    try:
        _PH_OPENER.open(urllib.request.Request(link, headers={"User-Agent": UA}, method="HEAD"), timeout=10)
        return ""
    except urllib.error.HTTPError as exc:
        return exc.headers.get("Location", "") if exc.code in (301, 302, 303, 307, 308) else ""
    except (OSError, ValueError):
        return ""


def page_title(url: str) -> str:
    """The page's own <title>: what the site says it is for, keywords and all."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=12) as res:
            html_text = res.read(120_000).decode("utf-8", "replace")
    except (OSError, ValueError):
        return ""
    m = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.I | re.S)
    return clean(m.group(1)) if m else ""


def producthunt_api(token: str) -> list[dict]:
    """The day's featured launches through the GraphQL API (a free developer token, read-only).
    The Atom feed only carries a slow slice of them; the API has the whole list and its votes,
    so the report can keep the ones that actually moved."""
    after = (datetime.now(timezone.utc) - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out: list[dict] = []
    cursor = None
    for _ in range(5):      # 20 a page: five pages take the whole 30-hour window, not just its top
        body = json.dumps({"query": PH_QUERY, "variables": {"after": after, "cursor": cursor}}).encode()
        req = urllib.request.Request(PH_API, data=body, headers={
            "Authorization": f"Bearer {token}", "Content-Type": "application/json",
            "Accept": "application/json", "User-Agent": UA})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
            answer = json.loads(res.read())
        posts = (answer.get("data") or {}).get("posts") or {}
        for edge in posts.get("edges") or []:
            n = edge["node"]
            url = n.get("url") or f"https://www.producthunt.com/posts/{n.get('slug', '')}"
            links = n.get("productLinks") or []
            site = next((l["url"] for l in links if (l.get("type") or "").lower() == "website"), "")
            site = site or next((l["url"] for l in links if l.get("url")), "")
            out.append({"key": url, "name": (n.get("name") or "")[:80], "url": url,
                        "about": clean(n.get("tagline") or ""), "score": int(n.get("votesCount") or 0),
                        "comments": int(n.get("commentsCount") or 0), "site": site, "fresh": True})
        page = posts.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            break
        cursor = page.get("endCursor")
    return out


def producthunt(c: dict) -> tuple[list[dict], int]:
    token = os.environ.get("PH_API_KEY", "").strip()
    if token:
        try:
            items = producthunt_api(token)
            if items:
                return items, 0
        except (OSError, ValueError, KeyError, TypeError):
            pass                        # a revoked token or a changed schema falls back to the free feed
    xml = get("https://www.producthunt.com/feed").decode("utf-8", "replace")
    out = []
    for entry in re.findall(r"<entry>(.*?)</entry>", xml, re.S):
        title = re.search(r"<title>(.*?)</title>", entry, re.S)
        link = re.search(r'<link[^>]+href="([^"]+)"', entry)
        content = re.search(r"<content[^>]*>(.*?)</content>", entry, re.S)
        published = re.search(r"<published>(.*?)</published>", entry)
        if title and link:
            out.append({"key": link.group(1), "name": clean(title.group(1), 80), "url": link.group(1),
                        "about": clean(html.unescape(content.group(1)) if content else ""), "fresh": recent(published.group(1) if published else "")})
    return out, 0


def _reddit_rss(sub: str, pause: float) -> str:
    """One subreddit's newest posts as Atom. Reddit 429s a burst, so a 429 waits once."""
    for attempt in range(2):
        try:
            return get(f"https://www.reddit.com/r/{sub}/new/.rss").decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt:
                raise
            time.sleep(pause)
    return ""


def reddit_asks(c: dict) -> tuple[list[dict], int]:
    """Reddit: posts that ask for something, from the subreddits where people say what they want
    built. Read through each subreddit's RSS because reddit.com answers bots with 403 and its
    trending searches are the day's news, not a wish. The sentence is the demand itself, so it
    goes to the reader whole and no term is written for the judge."""
    out, seen, failed = [], set(), []
    for i, sub in enumerate(c["reddit_subs"]):
        if i:
            time.sleep(c["reddit_pause"])      # a subreddit a minute; the rate limit is per minute
        try:
            xml = _reddit_rss(sub, c["reddit_pause"])
        except OSError as exc:                 # one subreddit down must not lose the others
            failed.append(f"r/{sub} {getattr(exc, 'code', type(exc).__name__)}")
            continue
        kept = 0
        for entry in re.findall(r"<entry>(.*?)</entry>", xml, re.S):
            title = re.search(r"<title[^>]*>(.*?)</title>", entry, re.S)
            link = re.search(r'<link[^>]+href="([^"]+)"', entry)
            if not (title and link):
                continue
            name = clean(title.group(1), 400)
            if len(name) > 140:
                name = name[:140].rstrip() + "…"    # the report shows the title as posted; say it was cut
            if name.lower() in seen:           # crossposted to both subreddits: it is one wish
                continue
            if _asks_for_something(name):
                seen.add(name.lower())
                out.append({"key": link.group(1), "name": name, "url": link.group(1), "about": "",
                            "where": f"r/{sub}", "fresh": True})
                kept += 1
                if kept >= c["reddit_per_sub"]:        # every subreddit gets a share of the candidates
                    break
    if failed and not out:      # Reddit answers bots with 429 mixed with 404: no wishes is not no answer
        raise ValueError("; ".join(failed)[:200])
    return out, 0


def _asks_for_something(title: str) -> bool:
    """A post that names a thing someone wants, not a question put to the community. A wish
    phrased as a question ("is there an app that…") is still a wish."""
    return not title.rstrip().endswith("?") or bool(re.search(r"is there (a|an|any) ", title, re.I))


def show_hn(c: dict) -> tuple[list[dict], int]:
    since = int(time.time()) - 2 * 86400
    url = ("https://hn.algolia.com/api/v1/search_by_date?tags=show_hn&hitsPerPage=100&numericFilters="
           f"created_at_i>{since},points>={c['hn_points']}")
    out = []
    for h in json.loads(get(url)).get("hits", []):
        m = re.match(r"show hn:\s*(.+?)(?:\s+[–—-]\s+|:\s+|$)", h.get("title") or "", re.I)
        if m:
            out.append({"key": h["objectID"], "name": m.group(1).strip()[:80], "url": h.get("url") or
                        f"https://news.ycombinator.com/item?id={h['objectID']}", "about": clean(h.get("title") or ""),
                        "score": h.get("points") or 0, "fresh": True})          # the query asks for the last two days
    return out, 0


def openrouter(c: dict) -> tuple[list[dict], int]:
    since = time.time() - 7 * 86400
    models = json.loads(get("https://openrouter.ai/api/v1/models")).get("data", [])
    return [{"key": m["id"], "name": (m.get("name") or m["id"]).split(": ", 1)[-1][:80], "url": f"https://openrouter.ai/{m['id']}",
             "about": clean(m.get("description") or ""), "fresh": True} for m in models if (m.get("created") or 0) >= since], 0


def civitai(c: dict) -> tuple[list[dict], int]:
    data = json.loads(get("https://civitai.com/api/v1/models?sort=Newest&types=Checkpoint&limit=50"))
    return [{"key": str(m["id"]), "name": m["name"][:80], "url": f"https://civitai.com/models/{m['id']}",
             "about": clean(m.get("description") or ""),
             "fresh": recent(((m.get("modelVersions") or [{}])[0] or {}).get("publishedAt") or "")} for m in data.get("items", [])], 0


def appstore(c: dict) -> tuple[list[dict], int]:
    out = []
    for genre in c["app_genres"]:
        try:
            feed = json.loads(get(f"https://itunes.apple.com/us/rss/topgrossingapplications/limit=50/genre={genre}/json"))["feed"]
            for e in feed.get("entry", []):
                out.append({"key": e["id"]["attributes"]["im:id"], "name": e["im:name"]["label"][:80],
                            "url": e["id"]["label"], "about": clean(e.get("summary", {}).get("label", ""))})
        except (OSError, ValueError, KeyError):
            data = json.loads(get("https://rss.marketingtools.apple.com/api/v2/us/apps/top-free/50/apps.json"))
            out += [{"key": a["id"], "name": a["name"][:80], "url": a["url"], "about": ""} for a in data["feed"]["results"]]
            break
    return out, 0


ENTRY = re.compile(r"^\s*[-*]\s+\[([^\]]{2,80})\]\((https?://[^)\s]+)\)\s*[-–—:]?\s*(.*)$", re.M)


def awesome(c: dict) -> tuple[list[dict], int]:
    out = []
    for url in c["awesome"]:
        text = get(url).decode("utf-8", "replace")
        out += [{"key": link, "name": clean(name, 80), "url": link, "about": clean(desc)} for name, link, desc in ENTRY.findall(text)]
    return out, 0


def _week_under(path: str) -> tuple[list[dict], int]:
    """Google's pages under `path` indexed in the last seven days, asked twice when the first answer has none:
    the same query came back empty and then full on the next call (2026-11-20), so an empty answer is not a fact."""
    cost, items = 0, []
    for attempt in (0, 1):
        if attempt:
            time.sleep(3)
        data, spent = aisa.call([{"call_id": "g", "tool": SERP, "arguments": {"body": [{
            "keyword": f"site:{path}", "location_code": 2840, "language_code": "en", "depth": 100,
            "search_param": "tbs=qdr:w"}]}}])
        cost += spent
        if "g" not in data:      # a failed task is left out of the batch rather than raised: no pages is not no answer
            raise FeedError(f"{path}: the search did not answer", cost)
        res = ((((data.get("g") or {}).get("tasks") or [{}])[0].get("result") or [{}])[0]) or {}
        items = [i for i in res.get("items") or [] if i.get("type") == "organic" and i.get("url")]
        if items:
            break
    return [{"key": i["url"], "name": clean(re.split(r"\s+[|–—-]\s+", i.get("title") or "")[0], 80),
             "url": i["url"], "about": clean(_SERP_DATE.sub("", i.get("description") or "")), "where": path,
             "fresh": True} for i in items], cost        # indexed in the last seven days


def taaft(c: dict) -> tuple[list[dict], int]:
    """There's An AI For That's own "just released" list, through GoAnyAPI (5 credits a day).

    `google_new` finds those pages with a `site:` query because the directory answers bots with a Cloudflare
    challenge; this feed is the list itself, with the category and the description written for each tool.
    """
    if not goanyapi.key():
        return [], 0
    rows, cost = goanyapi.taaft_just_released()
    return [{"key": r["url"] or r["name"].lower(), "name": clean(r["name"], 80), "url": r["url"],
             "about": clean(r["about"]), "where": r["category"], "fresh": recent(r["released"])} for r in rows], cost


def google_new(c: dict) -> tuple[list[dict], int]:
    """Pages Google indexed in the last seven days under each path."""
    out, cost = [], 0
    for path in c["google_new"]:
        got, spent = _week_under(path)
        out += got
        cost += spent
    return out, cost


TRENDING = {
    "douyin": ("get_tikhub_douyin_app_v3_fetch_hot_search_list", {}, lambda d: [w.get("word") for k in ("word_list", "trending_list")
                                                                                 for w in (d.get("data") or {}).get(k) or []]),
    "tiktok": ("get_tikhub_tiktok_web_fetch_trending_searchwords", {}, lambda d: [w.get("trendingSearchWord") for w in d.get("trending_search_words") or []]),
    "tiktok_tags": ("post_tikhub_tiktok_ads_get_trends_hashtag_list", {"country_code": "US", "time_range": 7, "limit": 50},
                    lambda d: [w.get("hashtagName") for w in d.get("items") or []]),
    "reddit": ("get_tikhub_reddit_app_fetch_trending_searches", {"need_format": True},
               lambda d: [w.get("displayQuery") for w in d.get("trendingQueries") or []]),
}


def trending(c: dict) -> tuple[list[dict], int]:
    calls = [{"call_id": k, "tool": TRENDING[k][0], "arguments": TRENDING[k][1]} for k in c["trending"]]
    data, cost = aisa.call(calls)
    out = []
    for k in c["trending"]:
        words = TRENDING[k][2](((data.get(k) or {}).get("data")) or {})
        out += [{"key": f"{k}:{w}", "name": w[:80], "url": "", "about": "", "where": k, "fresh": True} for w in words if w and TOOLISH.search(w)]
    return out, cost


def rising(c: dict) -> tuple[list[dict], int]:
    """The rising searches next to each root word ("ai generator", "ai detector" ...): GoAnyAPI Trends, 6 credits a seed,
    four seeds at a time."""
    out, cost = [], 0
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(goanyapi.related_queries, c["seeds"]))
    for seed, (groups, spent) in zip(c["seeds"], answers):
        cost += spent
        head = [w for w in seed.split() if w != "ai"] or seed.split()
        # Trends answered "ai generator" with "best pizza near me" and "how to bake a cake" on 2026-10-15: a rising
        # search that does not share the seed's word is the day's general news, not something people build tools for
        out += [{"key": q, "name": q, "url": "", "about": "", "where": seed, "fresh": True} for q in groups.get("rising", [])
                if q != seed and any(w in q.split() for w in head)]
    return out, cost


FEEDS = {"producthunt": producthunt, "reddit_asks": reddit_asks, "hn": show_hn, "openrouter": openrouter,
         "civitai": civitai, "appstore": appstore, "awesome": awesome, "taaft": taaft, "google_new": google_new,
         "trending": trending, "rising": rising}


def feeds(cfg: dict, state: Path, today: date | None = None, weekly: bool = False) -> dict:
    """Every enabled feed; the `weekly` ones (paid searches) only on `weekday` or when asked."""
    c = cfg["feeds"]
    today = today or date.today()
    weekly = weekly or today.weekday() == c["weekday"]
    path = state / "feeds.json.gz"
    seen: dict[str, str] = snap.load(path) or {}
    out = {"read": {}, "new": {}, "first_run": [], "errors": [], "cost_micros": 0, "terms": []}
    for name in c["enabled"]:
        if name in c["weekly"] and not weekly:
            continue
        try:
            items, cost = FEEDS[name](c)
        except (OSError, ValueError, KeyError, TypeError, aisa.AisaError, goanyapi.GoAnyError) as exc:
            out["errors"].append(f"{name}: {str(exc)[:120]}")
            out["read"][name] = 0        # it ran and failed: the chapter says why instead of dropping out
            out["cost_micros"] += getattr(exc, "cost", 0)
            continue
        out["cost_micros"] += cost
        out["read"][name] = len(items)
        first = not any(k.startswith(name + ":") for k in seen)
        fresh = []
        for i in items:                     # a link listed twice must not take two places off the cap
            key = f"{name}:{i['key']}"
            if key not in seen:
                fresh.append(i)
                seen[key] = today.isoformat()
        if first:               # the snapshot is taken; what the source itself dates as recent is news already
            out["first_run"].append(name)
            fresh = [i for i in fresh if i.get("fresh")]
            if not fresh:
                continue
        cap = c["max_per_feed"] if name != "reddit_asks" else \
            len(c["reddit_subs"]) * c["reddit_per_sub"]      # the reading step drops what has no demand
        fresh = sorted(fresh, key=lambda i: -(i.get("score") or 0))[:cap]
        if name == "producthunt":       # what each launch calls itself in its own <title>, for the ones listed
            with ThreadPoolExecutor(6) as pool:
                titles = list(pool.map(lambda i: page_title(ph_real_url(i["site"])) if i.get("site") else "", fresh))
            for item, title in zip(fresh, titles):
                if title:
                    item["title"] = title[:120]
        out["new"][name] = fresh
        for i in fresh:
            if name == "reddit_asks":
                continue                # a wish sentence is for the reader, not a term to judge
            # Which platform it came from, so the report can give each its own chapter: `trending`
            # covers TikTok and Reddit, and only the item knows which.
            where = f"{name}:{i['where']}" if name == "trending" and i.get("where") else name
            out["terms"].append({"term": i["name"].lower(), "recent": 1, "feed": where,
                                 "about": (i["url"], i["about"]) if i["url"] else None,
                                 "examples": [f"{LABEL[name]}{' · ' + i['where'] if i.get('where') else ''}: {i['name']}"],
                                 "note": t(NOTE.get(name, "note_feed"), where=LABEL[name])})
    snap.save(path, seen)
    out["terms"] = [{k: v for k, v in r.items() if v is not None} for r in out["terms"]]
    return out
