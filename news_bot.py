import os
import re
import json
import requests
import xml.etree.ElementTree as ET
from datetime import datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlparse
from google import genai

WEBHOOK_URL = os.environ["DISCORD_WEBHOOK_URL"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]

MODEL = "models/gemini-3.5-flash-lite"
GENERATION_CONFIG = {
    "max_output_tokens": 8192,
}

UB_TZ = timezone(timedelta(hours=8))  # Ulaanbaatar, no daylight saving

# Every day: 08:30 (Bloomberg only), 12:00 and 17:00 (all credible sources), Ulaanbaatar time.
# Only on FORECAST_DATE: one extra US-opening forecast at 22:00.
FORECAST_DATE = "2026-12-21"  # Monday: US stocks open 22:30 UB
FORECAST_WINDOW = 8  # hours of news the forecast looks at


def slots_for_today(now_ub):
    """Today's schedule in Ulaanbaatar time: list of (time, name, mode)."""
    slots = [
        (time(8, 30), "0830", "bloomberg"),
        (time(12, 0), "1200", "general"),
        (time(17, 0), "1700", "general"),
    ]
    if now_ub.date().isoformat() == FORECAST_DATE:
        slots.append((time(22, 0), "2200", "forecast"))
    return slots


# Google News RSS searches: FX, CFD products (gold, oil, indices) and crypto
TOPIC_QUERIES = [
    "forex", "US dollar Fed", "ECB euro", "Bank of Japan yen", "gold price",
    "oil prices OPEC", "Nasdaq S&P 500", "bitcoin", "stablecoin", "ethereum altcoin",
]
# 08:30 slot (Bloomberg only): FX, CFD products and futures, no crypto
BLOOMBERG_QUERIES = [
    "forex", "US dollar Fed", "ECB euro", "Bank of Japan yen", "gold price",
    "oil prices OPEC", "stock futures", "Treasury yields", "commodity futures",
]
# 08:30 fallback, still Bloomberg only: broader market/economy news, then the closest one is picked
BLOOMBERG_BROAD_QUERIES = ["markets", "economy", "stocks", "business"]
# Forecast: what moves the US open (futures, premarket, yields, data)
FORECAST_QUERIES = [
    "stock futures", "premarket stocks", "Wall Street open", "Dow S&P Nasdaq futures",
    "Treasury yields", "US dollar Fed", "oil prices OPEC", "gold price", "bitcoin",
    "US economic data today",
]
FEED_URL = "https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"

# Only these websites count as credible (matched by the article's real domain).
CREDIBLE_DOMAINS = [
    "reuters.com", "bloomberg.com", "cnbc.com", "wsj.com", "ft.com",
    "apnews.com", "barrons.com", "marketwatch.com",
    "theblock.co", "coindesk.com", "cointelegraph.com",
]

MAX_AGE_HOURS = 24     # never look further back than 24h
DEFAULT_WINDOW = 12    # if nothing was ever posted, look back 12h
FALLBACK_HOURS = 48    # quiet period (weekend): if nothing new, look back this far
PING_EVERYONE = True   # adds @everyone on top of each post (set False to turn off)

SEEN_FILE = "seen_news.json"
DISCORD_LIMIT = 2000

client = genai.Client(api_key=GEMINI_API_KEY)

BLOOMBERG_FOCUS = "FX, CFD products and futures contracts (currencies, gold, oil, stock index futures, interest-rate futures)"
GENERAL_FOCUS = "FX, CFD products and crypto (currencies, gold, oil, stock indices, bitcoin, stablecoins, altcoins)"

RANK_PROMPT = """You are a market news editor for traders of FOCUS.
Below are numbered headlines. Pick the ONE headline most likely to move these markets the most.
Prefer: central banks, interest rates, inflation, jobs data, wars/sanctions, big oil or gold news, futures-market moves, and (only if crypto is in the list above) major crypto news.
Avoid: opinion pieces, "how to" articles, company PR, old news repeated.
Reply with ONLY the number, nothing else."""

SYSTEM_PROMPT = """Чи бол FX, CFD, futures (валют, алт, газрын тос, индекс) болон крипто (bitcoin, stablecoin, altcoin) арилжаа сонирхдог, санхүүгийн суурь мэдлэг багатай монгол хүмүүст дэлхийн мэдээг маш энгийн хэлээр тайлбарладаг редактор.

Чамд зөвхөн мэдээний гарчиг, эх сурвалж, огноо өгөгдөнө. Нийтлэлийн бүтэн эх чамд байхгүй.

Дүрэм:
1. Байгалийн монгол хэлээр, найрсаг, товч бич. Шууд үгчилж орчуулахгүй.
2. Зөвхөн гарчигт байгаа баримтыг ашигла. Тоо, нэр, дүн, шалтгаан ЗОХИОХГҮЙ. Гарчигт байхгүй зүйлийг "тодорхойгүй" гэж үз.
3. Гол нэр томьёог (жишээ нь бодлогын хүү, stablecoin, токенжуулалт) нэг өгүүлбэрээр энгийн тайлбарла.
4. Үнэ өснө/буурна гэж таамаглахгүй, "авах/зарах" гэж зөвлөхгүй.
5. Хэрэв гарчиг санхүү, бизнес, крипто, зах зээлтэй холбоогүй (жишээ нь спорт) бол зөвхөн SKIP гэж хариул, өөр юу ч бүү бич.
6. Линк БИЧИХГҮЙ. @everyone БИЧИХГҮЙ. Нийт 1200 тэмдэгтээс хэтрүүлэхгүй.
7. Доорх загварыг яг баримтал:

<Эможи> *<Товч гарчиг>*

<Нэг догол мөр: юу болсон, ямар нэр томьёо гэдгийг энгийнээр>

Юу гэсэн үг вэ:
<2-3 өгүүлбэр: энэ мэдээ FX/CFD болон крипто арилжаачдад ямар зах зээлд (валют, алт, газрын тос, индекс, крипто) анхаарал татаж болохыг ерөнхийд нь, таамаглалгүйгээр>"""

FORECAST_PROMPT = """Чи бол АНУ-ын хөрөнгийн зах зээл нээгдэхээс өмнө (Улаанбаатарын 22:30) монгол арилжаачдад зориулж ТОВЧ ТОЙМ + ХҮЛЭЭЛТ бичдэг редактор.

Чамд зөвхөн найдвартай эх сурвалжийн (Reuters, Bloomberg, CNBC гэх мэт) сүүлийн цагийн мэдээний гарчгууд өгөгдөнө. Бүтэн эх байхгүй.

Дүрэм:
1. Байгалийн монгол хэлээр, энгийн, товч бич.
2. Зөвхөн гарчигт байгаа баримтыг ашигла. Тоо, нэр, хувь, шалтгаан ЗОХИОХГҮЙ. Гарчигт байхгүй зүйлийг бүү дурд.
3. Хүлээлтийг "магадлалтай", "анхаарал татаж болзошгүй", "хүлээгдэж байна" гэх мэт болгоомжтой үгээр бич. Баттай таамаглал бүү өг.
4. "Авах/зарах" гэж ЗӨВЛӨХГҮЙ. Хөрөнгө оруулалтын зөвлөгөө БИШ.
5. Зөвхөн БҮХ гарчгууд санхүүгийн зах зээлтэй огт холбоогүй бол SKIP гэж хариул. Гарчиг цөөн байвал байгаа гарчгаараа товч бичиж, мэдээ хязгаарлагдмал байгааг дурд.
6. Линк, @everyone БИЧИХГҮЙ. Нийт 1400 тэмдэгтээс хэтрүүлэхгүй.
7. Загвар:

🔔 *АНУ-ын зах зээл нээгдэхийн өмнөх хүлээлт*

Одоогийн байдал:
<2-3 өгүүлбэр: futures, ам.долларын ханш, өгөөж, газрын тос, алт, крипто зэрэгт гарчгуудаас юу харагдаж байгаа>

Нээлтэд юу хүлээгдэж байна:
<2-3 өгүүлбэр: ямар мэдээ/өгөгдөл нээлтэд нөлөөлж болзошгүйг, магадлалын хэллэгээр>

Анхаарах зүйл:
<1-2 өгүүлбэр: ямар нэр томьёо эсвэл эрсдэл>"""


def load_state():
    state = {"seen": [], "posted_at": [], "slots_done": []}
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            state.update(json.load(f))
    return state


def save_state(state):
    state["seen"] = state["seen"][-500:]
    state["posted_at"] = state["posted_at"][-20:]
    state["slots_done"] = state["slots_done"][-20:]
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f)


def domain_matches(url, domains):
    """True if the url's host is one of the domains or a subdomain (www.reuters.com -> reuters.com)."""
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in domains)


def parse_feed(xml_text, since):
    """Turn Google News RSS text into a list of dicts. Keeps only items newer than `since` from credible sites."""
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
        if published < since:
            continue
        if not domain_matches(source_url, CREDIBLE_DOMAINS):
            continue
        items.append({"title": title, "link": link, "source": source,
                      "source_url": source_url, "published": published})
    return items


def fetch_items(since, queries, suffix="", days=1):
    found = {}
    for topic in queries:
        url = FEED_URL.format(q=quote(f"{topic}{suffix} when:{days}d"))
        try:
            res = requests.get(url, headers={"User-Agent": "Mozilla/5.0 (delta-bot)"}, timeout=30)
            res.raise_for_status()
            for item in parse_feed(res.text, since):
                found[item["link"]] = item  # same story from two searches counts once
        except Exception as e:
            print(f"Could not fetch '{topic}': {e}")
    return sorted(found.values(), key=lambda i: i["published"], reverse=True)


def ask_gemini(prompt, timeout):
    interaction = client.interactions.create(
        model=MODEL,
        input=prompt,
        generation_config=GENERATION_CONFIG,
        timeout=timeout,  # never hang
    )
    text = getattr(interaction, "output_text", None) or interaction.outputs[-1].text
    return text.strip()


def pick_best(items, focus):
    """Ask Gemini which headline moves FX/CFD/crypto the most. Falls back to the newest item."""
    top = items[:25]
    if len(top) == 1:
        return top[0]
    lines = "\n".join(f"{n}. {i['title']} ({i['source']})" for n, i in enumerate(top, 1))
    try:
        answer = ask_gemini(f"{RANK_PROMPT.replace('FOCUS', focus)}\n\n{lines}", timeout=60)
        n = int(re.search(r"\d+", answer).group())
        if 1 <= n <= len(top):
            return top[n - 1]
    except Exception as e:
        print(f"Ranking failed, using newest item: {e}")
    return top[0]


def facts_text(item):
    return (
        f"Headline: {item['title']}\n"
        f"Source: {item['source']}\n"
        f"Published: {item['published']:%Y-%m-%d %H:%M} UTC"
    )


def write_mongolian_post(facts: str) -> str:
    return ask_gemini(f"{SYSTEM_PROMPT}\n\n{facts}", timeout=90)


def build_message(body: str, links) -> str:
    prefix = "@everyone\n" if PING_EVERYONE else ""
    # <> stops Discord from adding a generic "Google News" preview card
    footer = "\n\n" + "\n".join(f"🔗 <{l}>" for l in links)
    room = DISCORD_LIMIT - len(prefix) - len(footer)
    return prefix + body[:room] + footer  # the links are never cut


def latest_due_slot(now_ub):
    """The latest slot of today whose time has already passed, or None."""
    due = [s for s in slots_for_today(now_ub) if now_ub.time() >= s[0]]
    return due[-1] if due else None


def post_to_discord(body, links, state, now, slot_key, seen_links=()):
    """Send to Discord. On success save state right away so a crash can't cause duplicates."""
    res = requests.post(
        WEBHOOK_URL,
        json={
            "content": build_message(body, links),
            "allowed_mentions": {"parse": ["everyone"]},  # lets @everyone actually ping
        },
        timeout=30,
    )
    if res.status_code in (200, 204):
        state["seen"].extend(seen_links)
        state["posted_at"].append(now.isoformat())
        state["slots_done"].append(slot_key)
        save_state(state)
        return True
    print(f"Discord error {res.status_code}: {res.text}")
    return False


def run_forecast(state, now, slot_key):
    """22:00 slot: one US-opening forecast built from several credible headlines."""
    since = now - timedelta(hours=FORECAST_WINDOW)
    items = fetch_items(since, FORECAST_QUERIES)
    if len(items) < 4:  # quiet period: look at the last 24h instead
        print(f"Only {len(items)} items in {FORECAST_WINDOW}h, widening to 24h.")
        items = fetch_items(now - timedelta(hours=24), FORECAST_QUERIES)
    items = items[:8]
    print(f"Forecast: {len(items)} credible items")
    for i in items:
        print(f"  - {i['title']} ({i['source']})")
    if not items:
        print("No credible news for the forecast.")
        return
    lines = "\n".join(
        f"- {i['title']} ({i['source']}, {i['published']:%H:%M} UTC)" for i in items
    )
    try:
        body = ask_gemini(f"{FORECAST_PROMPT}\n\n{lines}", timeout=90)
    except Exception as e:
        print(f"Forecast failed: {e}")
        return
    if body.upper().startswith("SKIP"):
        print(f"Forecast skipped by Gemini. Reply was: {body[:200]}")
        return
    links = [i["link"] for i in items[:3]]  # top 3 sources
    try:
        if post_to_discord(body, links, state, now, slot_key):
            print("Posted forecast.")
    except Exception as e:
        print(f"Forecast post failed: {e}")


def run():
    state = load_state()
    now = datetime.now(timezone.utc)
    now_ub = now.astimezone(UB_TZ)

    slot = latest_due_slot(now_ub)
    if not slot:
        print("No slot due yet today (Ulaanbaatar time).")
        return
    _, slot_name, mode = slot
    slot_key = f"{now_ub.date().isoformat()}:{slot_name}"
    if slot_key in state["slots_done"]:
        print(f"Slot {slot_key} is already done.")
        return

    if mode == "forecast":
        run_forecast(state, now, slot_key)
        return

    # Window = from the last post until now (never more than 24h)
    if state["posted_at"]:
        window_start = max(datetime.fromisoformat(t) for t in state["posted_at"])
    else:
        window_start = now - timedelta(hours=DEFAULT_WINDOW)
    since = max(window_start, now - timedelta(hours=MAX_AGE_HOURS))
    print(f"Slot {slot_key}, looking at news since {since:%Y-%m-%d %H:%M} UTC")

    focus = BLOOMBERG_FOCUS if mode == "bloomberg" else GENERAL_FOCUS

    def collect(since, days):
        if mode == "bloomberg":
            # 08:30: Bloomberg only. No matching topic news -> broader Bloomberg news, never other sites
            only_bloomberg = lambda found: [i for i in found if domain_matches(i["source_url"], ["bloomberg.com"])]
            found = only_bloomberg(fetch_items(since, BLOOMBERG_QUERIES, " site:bloomberg.com", days))
            if not found:
                print("No topic news on Bloomberg, using broader Bloomberg news.")
                found = only_bloomberg(fetch_items(since, BLOOMBERG_BROAD_QUERIES, " site:bloomberg.com", days))
        else:
            found = fetch_items(since, TOPIC_QUERIES, "", days)
        return [i for i in found if i["link"] not in state["seen"]]

    items = collect(since, 1)
    if not items:
        # Quiet period (e.g. weekend): widen the window instead of posting nothing
        wide_since = now - timedelta(hours=FALLBACK_HOURS)
        print(f"Nothing new, widening the window to {FALLBACK_HOURS}h.")
        items = collect(wide_since, max(1, FALLBACK_HOURS // 24))
    print(f"Credible new items: {len(items)}")
    if not items:
        print("Nothing to post for this slot." + (" (Bloomberg only)" if mode == "bloomberg" else ""))
        return

    best = pick_best(items, focus)
    order = [best] + [i for i in items if i is not best][:2]  # best first, 2 backups

    for item in order:
        try:
            body = write_mongolian_post(facts_text(item))
            if body.upper().startswith("SKIP"):  # model says it is not finance news
                state["seen"].append(item["link"])
                save_state(state)
                print(f"Not finance, skipped: {item['title']}")
                continue
            ok = post_to_discord(body, [item["link"]], state, now, slot_key,
                                 seen_links=[item["link"]])
        except Exception as e:
            print(f"Skipped {item['title']}: {e}")
            continue

        if ok:
            print(f"Posted: {item['title']}")
            return


if __name__ == "__main__":
    run()