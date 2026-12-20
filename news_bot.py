
import os
import re
import json
import requests
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlparse
from google import genai

WEBHOOK_URL = os.environ["DISCORD_WEBHOOK_URL"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]

MODEL = "models/gemini-3.5-flash-lite"
GENERATION_CONFIG = {
    "max_output_tokens": 8192,
}

# One Google News RSS search per firm (Google News is the simplest source: no key, one format)
FIRMS = ["JPMorgan", "Citibank", "BlackRock", "Citadel Securities"]
FEED_URL = "https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"

# The headline (or publisher) must mention one of these. Plain "Citadel" is NOT used:
# it matches The Citadel military college sports teams. "Citi" skips Citi Field / Citi Open.
FIRM_REGEX = re.compile(
    r"\b(JPMorgan|JP Morgan|Citigroup|Citibank|Citi(?! Field| Open| Bike)|BlackRock|Citadel Securities|Citadel LLC|Ken Griffin)\b",
    re.I,
)

# Only these websites count as credible (matched by the article's real domain).
CREDIBLE_DOMAINS = [
    "reuters.com", "bloomberg.com", "cnbc.com", "wsj.com", "ft.com",
    "apnews.com", "barrons.com", "marketwatch.com",
    "theblock.co", "coindesk.com", "cointelegraph.com",
]
# The firms' own websites: their own announcements always pass (no firm name needed in the headline).
OWN_DOMAINS = [
    "jpmorganchase.com", "jpmorgan.com", "citigroup.com", "citi.com",
    "blackrock.com", "citadelsecurities.com",
]

MAX_POSTS = 3          # at most 3 posts ...
WINDOW_HOURS = 12      # ... per 12 hours
MAX_AGE_HOURS = 24     # ignore articles older than 24h
PING_EVERYONE = False  # set True to add @everyone on top of each post

SEEN_FILE = "seen_news.json"
DISCORD_LIMIT = 2000

client = genai.Client(api_key=GEMINI_API_KEY)

SYSTEM_PROMPT = """Чи бол арилжаа хийж үзээгүй, санхүүгийн суурь мэдлэггүй монгол хүмүүст дэлхийн санхүүгийн мэдээг маш энгийн хэлээр тайлбарладаг редактор.

Чамд зөвхөн мэдээний гарчиг, эх сурвалж, огноо өгөгдөнө. Нийтлэлийн бүтэн эх чамд байхгүй.

Дүрэм:
1. Байгалийн монгол хэлээр, найрсаг, товч бич. Шууд үгчилж орчуулахгүй.
2. Зөвхөн гарчигт байгаа баримтыг ашигла. Тоо, нэр, дүн, шалтгаан ЗОХИОХГҮЙ. Гарчигт байхгүй зүйлийг "тодорхойгүй" гэж үз.
3. Гол нэр томьёог (жишээ нь токенжуулалт, ETF, хедж сан) нэг өгүүлбэрээр энгийн тайлбарла.
4. Үнэ өснө/буурна гэж таамаглахгүй, "авах/зарах" гэж зөвлөхгүй.
5. Хэрэв гарчиг санхүү, бизнес, крипто, зах зээлтэй холбоогүй (жишээ нь спорт) бол зөвхөн SKIP гэж хариул, өөр юу ч бүү бич.
6. Линк БИЧИХГҮЙ. @everyone БИЧИХГҮЙ. Нийт 1200 тэмдэгтээс хэтрүүлэхгүй.
7. Доорх загварыг яг баримтал:

<Эможи> *<Товч гарчиг>*

<Нэг догол мөр: юу болсон, ямар нэр томьёо гэдгийг энгийнээр>

Юу гэсэн үг вэ:
<2-3 өгүүлбэр: энэ мэдээ арилжаа сурч буй хүнд яагаад сонирхолтой вэ>"""


def load_state():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"seen": [], "posted_at": []}


def save_state(state):
    state["seen"] = state["seen"][-500:]
    state["posted_at"] = state["posted_at"][-20:]
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f)


def domain_matches(url, domains):
    """True if the url's host is one of the domains or a subdomain (www.reuters.com -> reuters.com)."""
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in domains)


def parse_feed(xml_text, now):
    """Turn Google News RSS text into a list of dicts. Keeps only fresh, credible items."""
    items = []
    root = ET.fromstring(xml_text)
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        source_el = it.find("source")
        source = (source_el.text or "").strip() if source_el is not None else ""
        source_url = source_el.get("url", "") if source_el is not None else ""
        try:
            published = parsedate_to_datetime(it.findtext("pubDate"))
        except (TypeError, ValueError):
            continue
        if not (title and link):
            continue
        if source and title.endswith(" - " + source):  # Google adds " - Publisher" to titles
            title = title[: -len(" - " + source)]
        if now - published > timedelta(hours=MAX_AGE_HOURS):
            continue
        if domain_matches(source_url, OWN_DOMAINS):
            pass  # the firm's own announcement: always allowed
        elif not (domain_matches(source_url, CREDIBLE_DOMAINS) and FIRM_REGEX.search(title)):
            continue  # must be a credible website AND the headline names one of the firms
        items.append({"title": title, "link": link, "source": source, "published": published})
    return items


def fetch_items(now):
    found = {}
    for firm in FIRMS:
        url = FEED_URL.format(q=quote(f'"{firm}" when:1d'))
        try:
            res = requests.get(url, headers={"User-Agent": "Mozilla/5.0 (delta-bot)"}, timeout=30)
            res.raise_for_status()
            for item in parse_feed(res.text, now):
                found[item["link"]] = item  # same story from two searches counts once
        except Exception as e:
            print(f"Could not fetch {firm}: {e}")
    return sorted(found.values(), key=lambda i: i["published"], reverse=True)


def facts_text(item):
    return (
        f"Headline: {item['title']}\n"
        f"Source: {item['source']}\n"
        f"Published: {item['published']:%Y-%m-%d %H:%M} UTC"
    )


def write_mongolian_post(facts: str) -> str:
    interaction = client.interactions.create(
        model=MODEL,
        input=f"{SYSTEM_PROMPT}\n\n{facts}",
        generation_config=GENERATION_CONFIG,
        timeout=90,  # never hang: give up after 90s, run() skips this item
    )
    text = getattr(interaction, "output_text", None) or interaction.outputs[-1].text
    return text.strip()


def build_message(body: str, link: str) -> str:
    prefix = "@everyone\n" if PING_EVERYONE else ""
    footer = f"\n\n🔗 <{link}>"  # <> stops Discord from adding a generic "Google News" preview card
    room = DISCORD_LIMIT - len(prefix) - len(footer)
    return prefix + body[:room] + footer  # the link is never cut


def run():
    state = load_state()
    now = datetime.now(timezone.utc)

    recent = [t for t in state["posted_at"]
              if now - datetime.fromisoformat(t) < timedelta(hours=WINDOW_HOURS)]
    slots = MAX_POSTS - len(recent)
    if slots <= 0:
        print(f"Limit reached: {len(recent)} posts in the last {WINDOW_HOURS}h.")
        return

    all_items = fetch_items(now)
    items = [i for i in all_items if i["link"] not in state["seen"]]
    print(f"Credible items found: {len(all_items)}, new: {len(items)}")
    if not items:
        print("No new credible news.")
        return

    for item in items:
        if slots <= 0:
            break
        try:
            body = write_mongolian_post(facts_text(item))
            if body.strip().upper().startswith("SKIP"):  # model says it is not finance news
                state["seen"].append(item["link"])
                save_state(state)
                print(f"Not finance, skipped: {item['title']}")
                continue
            res = requests.post(
                WEBHOOK_URL,
                json={"content": build_message(body, item["link"])},
                timeout=30,
            )
        except Exception as e:
            print(f"Skipped {item['title']}: {e}")
            continue

        if res.status_code in (200, 204):
            state["seen"].append(item["link"])
            state["posted_at"].append(now.isoformat())
            save_state(state)  # save right after each post so a crash can't cause duplicates
            slots -= 1
            print(f"Posted: {item['title']}")
        else:
            print(f"Discord error {res.status_code}: {res.text}")


if __name__ == "__main__":
    run()
