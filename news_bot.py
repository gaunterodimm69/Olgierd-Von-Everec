import os
import json
import requests
from datetime import datetime, time, timedelta, timezone
from google import genai

WEBHOOK_URL = os.environ["DISCORD_WEBHOOK_URL"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
DRY_RUN = os.environ.get("DRY_RUN") == "true"  # print the post instead of sending it

MODEL = "models/gemini-3.5-flash-lite"
GENERATION_CONFIG = {"max_output_tokens": 8192}

UB_TZ = timezone(timedelta(hours=8))  # Ulaanbaatar, no daylight saving
SLOTS = [(time(8, 30), "0830"), (time(12, 0), "1200"), (time(17, 0), "1700")]

# The only news source: Investing.com economic calendar (the JSON feed behind the page)
CALENDAR_PAGE = "https://www.investing.com/economic-calendar"
CALENDAR_API = "https://endpoints.investing.com/pd-instruments/v1/calendars/economic/events/occurrences"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
    "Referer": CALENDAR_PAGE,
}

MAX_AGE_HOURS = 72     # covers Friday evening -> Monday morning
DEFAULT_WINDOW = 12    # if nothing was ever posted, look back 12h
ACTUAL_WAIT_MIN = 60   # wait this long for a late "actual" figure before posting without it
PING_EVERYONE = True   # adds @everyone on top of each post (set False to turn off)

SEEN_FILE = "seen_news.json"
DISCORD_LIMIT = 2000

SYSTEM_PROMPT = """Чи бол FX, CFD, futures болон крипто арилжаа сонирхдог, санхүүгийн суурь мэдлэг багатай монгол хүмүүст эдийн засгийн календарийг маш энгийн хэлээр тайлбарладаг редактор.

Чамд Investing.com-ын эдийн засгийн календарийн өндөр нөлөөтэй үйл явдлууд өгөгдөнө.

Дүрэм:
1. Байгалийн монгол хэлээр, найрсаг, товч бич.
2. Зөвхөн өгөгдсөн баримтыг ашигла. Тоо, шалтгаан, хэн юу хэлснийг ЗОХИОХГҮЙ.
3. Жагсаалтыг дахин бүү бич (тэр нь тусдаа нийтлэгдэнэ). Хамгийн чухал 1-3 үйл явдлыг тайлбарла.
4. Гол нэр томьёог нэг өгүүлбэрээр энгийн тайлбарла.
5. Үнэ өснө/буурна гэж таамаглахгүй, "авах/зарах" гэж зөвлөхгүй.
6. Линк, @everyone БИЧИХГҮЙ. Нийт 800 тэмдэгтээс хэтрүүлэхгүй.
7. Загвар:

Юу гэсэн үг вэ:
<3-5 өгүүлбэр: юу болсон, аль валют болон зах зээлд анхаарал татаж болохыг таамаглалгүйгээр>"""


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


def api_time(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def fetch_high_impact(since, until):
    """High-impact (3 bulls) releases scheduled between since and until, oldest first.
    Raises on any fetch problem, so a blocked request never looks like a quiet day."""
    params = {"domain_id": 1, "limit": 200,
              "start_date": api_time(since), "end_date": api_time(until)}
    events, occurrences, cursors = {}, [], set()
    while True:
        res = requests.get(CALENDAR_API, params=params, headers=HEADERS, timeout=30)
        if res.status_code != 200:
            raise RuntimeError(f"Investing.com returned HTTP {res.status_code}: {res.text[:200]}")
        data = res.json()
        events.update({e["event_id"]: e for e in data["events"]})
        occurrences.extend(data["occurrences"])
        cursor = data.get("next_page_cursor")
        if not cursor:
            break
        if cursor in cursors or len(cursors) >= 20:
            raise RuntimeError("Investing.com pagination did not advance")
        cursors.add(cursor)
        params["page_cursor"] = cursor

    print(f"Fetched {len(occurrences)} calendar rows")
    found = {}
    for occ in occurrences:
        event = events.get(occ["event_id"], {})
        if str(event.get("importance", "")).lower() != "high":
            continue
        when = datetime.fromisoformat(occ["occurrence_time"].replace("Z", "+00:00"))
        if not since <= when <= until:
            continue
        name = (event.get("event_translated") or event.get("long_name")
                or event.get("short_name") or "Unnamed event")
        found[occ["occurrence_id"]] = {
            **occ, "id": f"inv:{occ['occurrence_id']}", "time": when,
            "name": name, "currency": event.get("currency") or "",
        }
    return sorted(found.values(), key=lambda i: i["time"])


def waiting_for_actual(item, now):
    """A data release that just came out and has no published figure yet."""
    is_data = item.get("forecast") is not None or item.get("previous") is not None
    return (is_data and item.get("actual") is None
            and now - item["time"] < timedelta(minutes=ACTUAL_WAIT_MIN))


def number(item, key):
    value = item.get(key)
    if value is None:
        return None
    precision = item.get("precision")
    text = f"{value:.{precision}f}" if precision is not None else str(value)
    return text + (item.get("unit") or "")


def format_event(item):
    period = f" ({item['reference_period']})" if item.get("reference_period") else ""
    line = (f"🔴 `{item['time'].astimezone(UB_TZ):%m-%d %H:%M}` "
            f"**{item['currency']}** {item['name']}{period}")
    labels = [("actual", "Бодит"), ("forecast", "Таамаг"), ("previous", "Өмнөх")]
    values = [f"{label}: {number(item, key)}" for key, label in labels
              if number(item, key) is not None]
    return line + ("\n└ " + " | ".join(values) if values else "")


def explain(items):
    """Short Mongolian explanation. If Gemini fails, the calendar is still posted."""
    facts = "\n".join(format_event(i) for i in items)
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        interaction = client.interactions.create(
            model=MODEL,
            input=f"{SYSTEM_PROMPT}\n\n{facts}",
            generation_config=GENERATION_CONFIG,
            timeout=90,
        )
        text = getattr(interaction, "output_text", None) or interaction.outputs[-1].text
        return text.strip()[:1500]
    except Exception as e:
        print(f"Explanation failed, posting the calendar only: {e}")
        return ""


def build_messages(items, explanation):
    """Split into as many Discord messages as needed, so no event is dropped."""
    blocks = ["📅 **Өндөр нөлөөтэй мэдээ** (Улаанбаатарын цагаар)"]
    blocks += [format_event(i) for i in items]
    if explanation:
        blocks.append("\n" + explanation)
    blocks.append(f"\n🔗 <{CALENDAR_PAGE}>")

    messages = ["@everyone" if PING_EVERYONE else ""]
    for block in blocks:
        joined = f"{messages[-1]}\n{block}".lstrip("\n")
        if len(joined) <= DISCORD_LIMIT:
            messages[-1] = joined
        else:
            messages.append(block[:DISCORD_LIMIT])
    return messages


def send_to_discord(messages):
    for content in messages:
        res = requests.post(
            WEBHOOK_URL,
            json={"content": content, "allowed_mentions": {"parse": ["everyone"]}},
            timeout=30,
        )
        if res.status_code not in (200, 204):
            raise RuntimeError(f"Discord error {res.status_code}: {res.text}")


def run():
    state = load_state()
    now = datetime.now(timezone.utc)
    now_ub = now.astimezone(UB_TZ)

    due = [name for at, name in SLOTS if now_ub.time() >= at]
    slot_key = f"{now_ub.date().isoformat()}:{due[-1]}" if due else None
    if not DRY_RUN:
        if not slot_key:
            print("No slot due yet today (Ulaanbaatar time).")
            return
        if slot_key in state["slots_done"]:
            print(f"Slot {slot_key} is already done.")
            return

    # Window = since the last post (plus a small overlap for late figures), never more than 72h
    if DRY_RUN:
        since = now - timedelta(hours=24)
    elif state["posted_at"]:
        last = max(datetime.fromisoformat(t) for t in state["posted_at"])
        since = max(last - timedelta(minutes=ACTUAL_WAIT_MIN), now - timedelta(hours=MAX_AGE_HOURS))
    else:
        since = now - timedelta(hours=DEFAULT_WINDOW)
    print(f"Looking at events since {since:%Y-%m-%d %H:%M} UTC")

    items = [i for i in fetch_high_impact(since, now)
             if i["id"] not in state["seen"] and not waiting_for_actual(i, now)]
    print(f"New high-impact events: {len(items)}")
    if not items:
        return

    messages = build_messages(items, explain(items))
    if DRY_RUN:
        print("\n--- next message ---\n".join(messages))
        return
    send_to_discord(messages)
    state["seen"].extend(i["id"] for i in items)
    state["posted_at"].append(now.isoformat())
    state["slots_done"].append(slot_key)
    save_state(state)
    print(f"Posted {len(items)} events.")


if __name__ == "__main__":
    run()