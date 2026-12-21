"""Автопостинг у Telegram-канали.

Що робить один запуск (GitHub Actions запускає його кожні 15 хвилин):
1. Читає натискання кнопок «Опублікувати» / «Пропустити» під чернетками.
2. Для кожного каналу перевіряє, чи настав час наступного поста.
3. Якщо настав: бере свіжий матеріал із джерел, переписує його
   українською через Gemini і або надсилає чернетку адміну (режим
   одобрення), або одразу публікує в канал.
4. Зберігає стан у state.json (що вже було, які чернетки чекають).

Потрібні змінні середовища (секрети GitHub):
  TELEGRAM_BOT_TOKEN  токен бота від @BotFather
  ADMIN_CHAT_ID       твій особистий chat id (куди йдуть чернетки)
  GEMINI_API_KEY      ключ Google AI Studio (необов'язково, але без нього
                      пости будуть простішими, а англомовні джерела пропускаються)

Тільки стандартна бібліотека Python 3.9+, нічого встановлювати не треба.
"""

from __future__ import annotations

import html
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

try:
    import card
except Exception:  # без card.py бот просто постить без картинок
    card = None

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "state.json")
KYIV = ZoneInfo("Europe/Kyiv")
USER_AGENT = "Mozilla/5.0 (compatible; channel-autopost/1.0)"
MAX_SEEN = 3000
DRAFT_TTL_HOURS = 48


def log(*args):
    print(*args, flush=True)


# ---------------------------------------------------------------- мережа

def http_get(url: str, timeout: int = 30) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, errors="replace")


def http_post_json(url: str, payload: dict, headers: dict | None = None, timeout: int = 60) -> dict:
    data = json.dumps(payload).encode("utf-8")
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        try:
            return json.loads(body)
        except ValueError:
            return {"ok": False, "description": f"HTTP {e.code}: {body[:300]}"}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        return {"ok": False, "description": f"мережа: {e}"}


# ---------------------------------------------------------------- Telegram

class Telegram:
    def __init__(self, token: str):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method: str, **params) -> dict:
        res = http_post_json(self.base + method, params)
        if not res.get("ok"):
            log(f"Telegram {method} помилка: {res.get('description')}")
        return res

    def send(self, chat_id, text: str, buttons=None) -> dict:
        params = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if buttons:
            params["reply_markup"] = {"inline_keyboard": buttons}
        return self.call("sendMessage", **params)

    def send_photo(self, chat_id, photo, caption: str, buttons=None) -> dict:
        """photo: байти PNG (нове фото) або рядок file_id (вже завантажене)."""
        fields = {"chat_id": str(chat_id), "caption": caption, "parse_mode": "HTML"}
        if buttons:
            fields["reply_markup"] = json.dumps({"inline_keyboard": buttons})
        if isinstance(photo, str):
            fields["photo"] = photo
            return self.call("sendPhoto", **fields)
        boundary = "----autopost" + str(int(time.time() * 1000))
        body = io.BytesIO()
        for k, v in fields.items():
            body.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n".encode())
            body.write(v.encode("utf-8") + b"\r\n")
        body.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"card.png\"\r\n"
                   "Content-Type: image/png\r\n\r\n".encode())
        body.write(photo + b"\r\n" + f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(self.base + "sendPhoto", data=body.getvalue(), method="POST",
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                res = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            res = {"ok": False, "description": e.read().decode("utf-8", errors="replace")[:300]}
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            res = {"ok": False, "description": f"мережа: {e}"}
        if not res.get("ok"):
            log(f"Telegram sendPhoto помилка: {res.get('description')}")
        return res


# ---------------------------------------------------------------- розбір джерел

def strip_html(text: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text or "")
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(el, *names) -> str:
    for child in el:
        if _local(child.tag) in names:
            if _local(child.tag) == "link" and child.get("href"):
                return child.get("href")
            return (child.text or "").strip()
    return ""


def _parse_date(value: str):
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def parse_feed(xml_text: str) -> list[dict]:
    """RSS 2.0 або Atom -> список матеріалів (новіші першими, як у стрічці)."""
    root = ET.fromstring(xml_text.encode("utf-8") if isinstance(xml_text, str) else xml_text)
    items = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        link = _child_text(el, "link")
        title = strip_html(_child_text(el, "title"))
        summary = strip_html(_child_text(el, "description", "summary", "content", "encoded"))
        guid = _child_text(el, "guid", "id") or link
        date = _parse_date(_child_text(el, "pubdate", "published", "updated", "date"))
        if not (link or guid) or not title:
            continue
        items.append({"id": guid or link, "title": title, "link": link or guid,
                      "summary": summary, "date": date.isoformat() if date else None})
    return items


class _LinkCollector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []  # (href, text)
        self._href = None
        self._text = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.links.append((self._href, re.sub(r"\s+", " ", "".join(self._text)).strip()))
            self._href = None


def parse_html_list(page_html: str, base_url: str, link_pattern: str) -> list[dict]:
    """Сторінка зі списком новин -> посилання, що підходять під шаблон."""
    parser = _LinkCollector()
    parser.feed(page_html)
    rx = re.compile(link_pattern)
    seen, items = set(), []
    for href, text in parser.links:
        if not href:
            continue
        url = urllib.parse.urljoin(base_url, href).split("#")[0]
        if not rx.search(url) or len(text) < 20 or url in seen:
            continue
        seen.add(url)
        items.append({"id": url, "title": text, "link": url, "summary": "", "date": None})
    return items


class _ArticleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = {}
        self.paragraphs = []
        self._in_p = 0
        self._buf = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            key = a.get("property") or a.get("name")
            if key in ("og:title", "og:description", "description") and a.get("content"):
                self.meta[key] = a["content"]
        if tag == "p":
            self._in_p += 1
            self._buf = []

    def handle_data(self, data):
        if self._in_p:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag == "p" and self._in_p:
            self._in_p -= 1
            text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
            if len(text) > 40:
                self.paragraphs.append(text)


def extract_article(page_html: str) -> str:
    parser = _ArticleText()
    parser.feed(page_html)
    parts = []
    desc = parser.meta.get("og:description") or parser.meta.get("description")
    if desc:
        parts.append(desc)
    parts.extend(parser.paragraphs)
    return " ".join(parts)[:4000]


class _TgPreview(HTMLParser):
    """Веб-версія відкритого каналу t.me/s/<name>: пости з текстом і посиланням."""

    def __init__(self):
        super().__init__()
        self.posts = []
        self._post = None
        self._depth = 0  # глибина div усередині тексту поста
        self._buf = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        if tag == "div" and a.get("data-post"):
            self._post = {"id": a["data-post"], "text": "", "date": None}
            self.posts.append(self._post)
        if self._post is None:
            return
        if tag == "div" and "tgme_widget_message_text" in cls.split() and not self._depth:
            self._depth = 1
            self._buf = []
        elif tag == "div" and self._depth:
            self._depth += 1
        elif tag == "br" and self._depth:
            self._buf.append("\n")
        elif tag == "time" and a.get("datetime") and not self._post["date"]:
            self._post["date"] = a["datetime"]

    def handle_data(self, data):
        if self._depth:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag == "div" and self._depth:
            self._depth -= 1
            if not self._depth and self._post is not None:
                self._post["text"] = re.sub(r"[ \t]+", " ", "".join(self._buf)).strip()


def parse_tg_preview(page_html: str) -> list[dict]:
    parser = _TgPreview()
    parser.feed(page_html)
    items = []
    for p in reversed(parser.posts):  # новіші першими
        if len(p["text"]) < 40:
            continue
        first = p["text"].split("\n", 1)[0][:120]
        date = _parse_date(p["date"]) if p["date"] else None
        items.append({"id": "tg:" + p["id"], "title": first, "link": "https://t.me/" + p["id"],
                      "summary": p["text"][:4000], "date": date.isoformat() if date else None})
    return items


def fetch_source(src: dict) -> list[dict]:
    if src["type"] == "rss":
        return parse_feed(http_get(src["url"]))
    if src["type"] == "html_list":
        return parse_html_list(http_get(src["url"]), src["url"], src["link_pattern"])
    if src["type"] == "tg_channel":
        name = src["channel"].lstrip("@")
        return parse_tg_preview(http_get(f"https://t.me/s/{name}"))
    raise ValueError(f"Невідомий тип джерела: {src['type']}")


def matches(item: dict, src: dict) -> bool:
    if src.get("keywords_in") == "title":
        text = item["title"].lower()
    else:
        text = f"{item['title']} {item['summary']}".lower()
    inc = [k.lower() for k in src.get("include_keywords", [])]
    exc = [k.lower() for k in src.get("exclude_keywords", [])]
    if inc and not any(k in text for k in inc):
        return False
    if any(k in text for k in exc):
        return False
    return True


def _words(text: str) -> set:
    # грубе «скорочення до основи»: перші 4 літери слова, щоб «заяви» і «заяву» збігались
    return {w[:4] for w in re.findall(r"\w{4,}", (text or "").lower()) if not w.isdigit()}


def is_duplicate(item: dict, state: dict, channel_id: str, threshold: float = 0.6) -> bool:
    """Та сама новість з іншого джерела: більшість слів заголовка збігається з недавнім постом."""
    words = _words(item["title"] + " " + (item.get("summary") or "")[:200])
    if len(words) < 4:
        return False
    for prev in state.setdefault("recent", {}).get(channel_id, []):
        pw = set(prev)
        if pw and len(words & pw) / min(len(words), len(pw)) >= threshold:
            return True
    return False


def remember_post(item: dict, state: dict, channel_id: str) -> None:
    words = sorted(_words(item["title"] + " " + (item.get("summary") or "")[:200]))
    lst = state.setdefault("recent", {}).setdefault(channel_id, [])
    lst.append(words)
    del lst[:-40]


def fresh_enough(item: dict, max_age_days: int, now: datetime) -> bool:
    if not item.get("date"):
        return True
    try:
        return now - datetime.fromisoformat(item["date"]) <= timedelta(days=max_age_days)
    except ValueError:
        return True


# ---------------------------------------------------------------- текст поста

TEMPLATES = {
    "job": {
        "what": "вакансія",
        "fields": {
            "headline": "посада, коротко (до 60 символів)",
            "company": "компанія і чим займається, 2–5 слів",
            "format": "формат роботи: віддалено / гібрид / офіс + місто, тільки з тексту",
            "pay": "зарплата, тільки якщо вказана, інакше порожньо",
            "hook": "1 жива фраза, чим цікава вакансія (без вигадок)",
            "bullets": "список з 2–3 найважливіших вимог, кожна до 60 символів",
        },
        "button": "Відгукнутися на {source}",
        "tag": "#вакансія",
    },
    "freelance": {
        "what": "замовлення на фрілансі",
        "fields": {
            "headline": "що треба зробити, коротко (до 60 символів)",
            "pay": "бюджет, тільки якщо вказаний, інакше порожньо",
            "deadline": "строк, тільки якщо вказаний, інакше порожньо",
            "hook": "1–2 речення: суть задачі простими словами",
            "bullets": "список з 1–3 головних вимог або навичок, кожна до 60 символів",
        },
        "button": "Взяти замовлення на {source}",
        "tag": "#фриланс",
    },
    "news": {
        "what": "новина для ФОП і малого бізнесу",
        "fields": {
            "headline": "головне одним реченням (до 80 символів)",
            "hook": "1–2 речення: що сталося і чому це важливо підприємцю",
            "who": "кого стосується, коротко",
            "deadline": "до якої дати діяти, тільки якщо дата є в тексті, інакше порожньо",
            "bullets": "список з 1–3 конкретних кроків, що зробити",
        },
        "button": "Детальніше: {source}",
        "tag": "#ФОП",
    },
}

PROMPT = """Ти редактор Telegram-каналу «{channel}». З матеріалу нижче зроби пост українською ({what}).

Правила:
- Тільки факти з матеріалу. Нічого не вигадуй: зарплату, бюджет, дати, умови пиши лише якщо вони є в тексті.
- Своїми словами, коротко і живо, як для зайнятої людини, яка гортає стрічку. Без канцеляризмів.
- Без емодзі, без хештегів, без посилань (бот додасть сам).
- Якщо матеріал не підходить каналу (не та тема, реклама, або вакансія не віддалена для каналу про віддалену роботу), поверни {{"skip": true}}.
{hint}
Поверни тільки JSON з полями:
{fields}
  "skip": false

Матеріал:
Заголовок: {title}
Текст: {body}
"""


def _template(src: dict) -> dict:
    return TEMPLATES.get(src.get("template", "news"), TEMPLATES["news"])


def _parse_json(text: str):
    text = text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    try:
        data = json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
        except ValueError:
            return None
    return data if isinstance(data, dict) else None


def rewrite_with_gemini(item: dict, channel: dict, src: dict, api_key: str, model: str):
    """Повертає dict з полями поста, "SKIP" або None (якщо Gemini недоступний)."""
    tpl = _template(src)
    fields = "\n".join(f'  "{k}": "{v}",' if k != "bullets" else f'  "{k}": ["{v}"],'
                       for k, v in tpl["fields"].items())
    prompt = PROMPT.format(
        channel=channel["name"], what=tpl["what"], fields=fields,
        hint=("Підказка: " + src["prompt_hint"] + "\n") if src.get("prompt_hint") else "",
        title=item["title"],
        body=(item.get("body") or item.get("summary") or "")[:4000],
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {"contents": [{"parts": [{"text": prompt}]}],
               "generationConfig": {"responseMimeType": "application/json"}}
    for attempt in range(3):
        res = http_post_json(url, payload, headers={"x-goog-api-key": api_key})
        try:
            text = res["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError, TypeError):
            log(f"Gemini не відповів (спроба {attempt + 1}): {str(res)[:300]}")
            time.sleep(5 * (attempt + 1))
            continue
        data = _parse_json(text)
        if data is None:
            log(f"Gemini повернув не JSON: {text[:200]}")
            continue
        if data.get("skip"):
            return "SKIP"
        if not str(data.get("headline", "")).strip():
            continue
        return data
    return None


def simple_fields(item: dict) -> dict:
    body = item.get("summary") or item.get("body") or ""
    if len(body) > 300:
        body = body[:300].rsplit(" ", 1)[0] + "…"
    return {"headline": item["title"], "hook": body}


def _clean(v) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()


def build_post(data, item: dict, src: dict, channel: dict | None = None) -> str:
    """Збирає пост з полів. data може бути dict від Gemini або простим рядком."""
    if isinstance(data, str):
        first, _, rest = data.strip().partition("\n")
        data = {"headline": first, "hook": rest.strip()}
    e = html.escape
    tpl = _template(src)
    lines = [f"<b>{e(_clean(data.get('headline')))}</b>"]
    facts = []
    for key, icon in (("company", "🏢"), ("format", "📍"), ("pay", "💰"), ("who", "👥"), ("deadline", "📅")):
        val = _clean(data.get(key))
        if val and val.lower() not in ("немає", "не вказано", "-", "—"):
            facts.append(f"{icon} {e(val)}")
    if facts:
        lines.append("\n".join(facts))
    hook = _clean(data.get("hook"))
    if hook:
        lines.append(e(hook))
    bullets = [b for b in (_clean(x) for x in (data.get("bullets") or []) if x) if b][:3]
    if bullets:
        lines.append("\n".join(f"✔️ {e(b)}" for b in bullets))
    source = src.get("credit", src["name"])
    link = e(item["link"], quote=True)
    button = tpl["button"].format(source=src["name"])
    lines.append(f"👉 <a href=\"{link}\">{e(button)}</a>")
    footer = tpl["tag"]
    if channel:
        footer += f" · <a href=\"https://t.me/{e(channel['id'].lstrip('@'))}\">{e(channel['name'])}</a>"
    lines.append(f"{footer}\n<i>Джерело: {e(source)}</i>")
    return "\n\n".join(lines)


def headline_of(data) -> str:
    if isinstance(data, dict):
        return _clean(data.get("headline"))
    return str(data)


CAPTION_LIMIT = 900  # підпис до фото в Telegram: до 1024 символів


def url_button(item: dict, src: dict):
    """Кнопка під постом, що веде на сторінку, де можна відгукнутися."""
    text = "👉 " + _template(src)["button"].format(source=src["name"])
    return [[{"text": text, "url": item["link"]}]]


def make_image(text: str, channel: dict):
    if card is None or not channel.get("images", True):
        return None
    try:
        return card.render_card(text, channel["name"], channel["id"],
                                channel.get("card_color", "#1F4E79"), channel.get("card_accent", "#FFD43B"))
    except Exception as e:
        log(f"Не вдалося намалювати картинку: {e}")
        return None


# ---------------------------------------------------------------- стан

def load_json(path: str, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def empty_state() -> dict:
    return {"update_offset": 0, "seen": {}, "drafts": {}, "last_slot": {}, "rr": {}}


def due_slot(channel: dict, state: dict, now_kyiv: datetime) -> str | None:
    """Повертає назву слоту (напр. '2026-12-19 13:00'), якщо час поста настав."""
    done = state["last_slot"].get(channel["id"])
    due = None
    for t in sorted(channel["post_times"]):
        h, m = map(int, t.split(":"))
        slot_dt = now_kyiv.replace(hour=h, minute=m, second=0, microsecond=0)
        if slot_dt <= now_kyiv:
            due = slot_dt.strftime("%Y-%m-%d %H:%M")
    if due and due != done and (done is None or due > done):
        return due
    return None


# ---------------------------------------------------------------- логіка

def process_buttons(tg: Telegram, state: dict, admin_id: int, channels: dict) -> None:
    res = tg.call("getUpdates", offset=state["update_offset"], timeout=0,
                  allowed_updates=["callback_query", "message"])
    for upd in res.get("result", []):
        state["update_offset"] = upd["update_id"] + 1
        if "message" in upd:
            chat = upd["message"]["chat"]
            log(f"Повідомлення боту від chat_id={chat['id']} (@{chat.get('username', '')})")
            continue
        cq = upd.get("callback_query")
        if not cq:
            continue
        if cq["from"]["id"] != admin_id:
            log(f"Ігнорую кнопку від чужого користувача {cq['from']['id']}")
            continue
        action, _, draft_id = (cq.get("data") or "").partition(":")
        draft = state["drafts"].pop(draft_id, None)
        msg = cq.get("message", {})
        if not draft:
            tg.call("answerCallbackQuery", callback_query_id=cq["id"], text="Чернетка вже неактуальна")
            continue
        if action == "pub":
            btn = draft.get("button")
            if draft.get("photo"):
                r = tg.send_photo(draft["channel"], draft["photo"], draft["text"], btn)
            else:
                r = tg.send(draft["channel"], draft["text"], btn)
            note = "✅ Опубліковано" if r.get("ok") else "⚠️ Не вдалося опублікувати"
        else:
            note = "❌ Пропущено"
        tg.call("answerCallbackQuery", callback_query_id=cq["id"], text=note)
        if msg:
            tg.call("editMessageReplyMarkup", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
                    reply_markup={"inline_keyboard": [[{"text": note, "callback_data": "noop:"}]]})
        log(f"Чернетка {draft_id}: {note}")


PENDING_MAX_AGE_HOURS = 36
PENDING_MAX_PER_CHANNEL = 2


def publish_pending(tg: Telegram, state: dict, now: datetime) -> None:
    """Без режиму одобрення: публікуємо свіжі чернетки, що чекали на кнопку
    (не більше двох найновіших на канал), а старі просто видаляємо."""
    kept = {}
    for did, d in sorted(state["drafts"].items(), key=lambda kv: kv[1]["created"], reverse=True):
        too_old = now - datetime.fromisoformat(d["created"]) > timedelta(hours=PENDING_MAX_AGE_HOURS)
        if too_old or kept.get(d["channel"], 0) >= PENDING_MAX_PER_CHANNEL:
            state["drafts"].pop(did)
            log(f"Стара чернетка {did} видалена без публікації")
        else:
            kept[d["channel"]] = kept.get(d["channel"], 0) + 1
    for did, d in sorted(state["drafts"].items(), key=lambda kv: kv[1]["created"]):
        btn = d.get("button")
        r = tg.send_photo(d["channel"], d["photo"], d["text"], btn) if d.get("photo") else {"ok": False}
        if not r.get("ok"):
            r = tg.send(d["channel"], d["text"], btn)
        if r.get("ok"):
            state["drafts"].pop(did)
            log(f"Чернетка {did} опублікована в {d['channel']}")


def expire_drafts(state: dict, now: datetime) -> None:
    for did, d in list(state["drafts"].items()):
        if now - datetime.fromisoformat(d["created"]) > timedelta(hours=DRAFT_TTL_HOURS):
            state["drafts"].pop(did)
            log(f"Чернетка {did} застаріла і видалена")


def pick_item(channel: dict, state: dict, now: datetime, fetch=fetch_source):
    seen = state["seen"].setdefault(channel["id"], [])
    seen_set = set(seen)
    sources = [s for s in channel["sources"] if s.get("enabled", True)]
    if not sources:
        return None, None
    start = state["rr"].get(channel["id"], 0)
    for i in range(len(sources)):
        idx = (start + i) % len(sources)
        src = sources[idx]
        try:
            items = fetch(src)
        except Exception as e:  # одне зламане джерело не повинно зупиняти решту
            log(f"[{channel['id']}] джерело «{src['name']}» недоступне: {e}")
            continue
        for item in items:
            if item["id"] in seen_set:
                continue
            seen.append(item["id"])
            seen_set.add(item["id"])
            if not matches(item, src) or not fresh_enough(item, channel.get("max_age_days", 3), now):
                continue
            if is_duplicate(item, state, channel["id"]):
                log(f"[{channel['id']}] повтор новини, пропускаю: {item['title'][:60]}")
                continue
            state["rr"][channel["id"]] = (idx + 1) % len(sources)
            del seen[:-MAX_SEEN]
            return item, src
    del seen[:-MAX_SEEN]
    return None, None


def make_text(item, channel, src, api_key, model, fetch_page=http_get):
    if src["type"] == "html_list" and not item.get("body"):
        try:
            item["body"] = extract_article(fetch_page(item["link"]))
        except Exception as e:
            log(f"Не вдалося відкрити статтю {item['link']}: {e}")
    if api_key:
        data = rewrite_with_gemini(item, channel, src, api_key, model)
        if data == "SKIP":
            log(f"Gemini пропустив: {item['title']}")
        return data
    if src.get("lang", "uk") != "uk":
        return "SKIP"  # без перекладу англійські вакансії не публікуємо
    return simple_fields(item)


def run(env=os.environ, now_utc: datetime | None = None, fetch=fetch_source, fetch_page=http_get,
        tg_factory=Telegram, rewrite=None) -> int:
    token = env.get("TELEGRAM_BOT_TOKEN")
    if not token:
        log("Немає TELEGRAM_BOT_TOKEN. Додай секрет у GitHub.")
        return 1
    admin_raw = env.get("ADMIN_CHAT_ID", "").strip()
    api_key = env.get("GEMINI_API_KEY", "").strip()
    config = load_json(CONFIG_PATH, None)
    state = load_json(STATE_PATH, empty_state())
    for k, v in empty_state().items():
        state.setdefault(k, v)
    model = config.get("gemini_model", "gemini-3.1-flash-lite")
    tg = tg_factory(token)
    now = now_utc or datetime.now(timezone.utc)
    now_kyiv = now.astimezone(KYIV)
    approval = config.get("approval_mode", True)
    channels = {c["id"]: c for c in config["channels"]}

    if not admin_raw:
        log("Немає ADMIN_CHAT_ID. Напиши боту /start, і нижче з'явиться твій chat_id.")
        res = tg.call("getUpdates", timeout=0)
        for upd in res.get("result", []):
            chat = (upd.get("message") or {}).get("chat")
            if chat:
                log(f"chat_id={chat['id']} (@{chat.get('username', '')})")
        save_json(STATE_PATH, state)
        return 0
    admin_id = int(admin_raw)

    if approval:
        process_buttons(tg, state, admin_id, channels)
        expire_drafts(state, now)
    else:
        publish_pending(tg, state, now)

    for ch in config["channels"]:
        try:
            post_for_channel(ch, state, now, now_kyiv, approval, admin_id, api_key, model,
                             tg, fetch, fetch_page, rewrite)
        except Exception as e:  # помилка в одному каналі не повинна зупиняти інші й губити стан
            log(f"[{ch['id']}] помилка: {e!r}")

    save_json(STATE_PATH, state)
    return 0


def post_for_channel(ch, state, now, now_kyiv, approval, admin_id, api_key, model,
                     tg, fetch, fetch_page, rewrite):
    slot = due_slot(ch, state, now_kyiv)
    if not slot:
        return
    log(f"[{ch['id']}] час поста: {slot}")
    for _attempt in range(5):
        item, src = pick_item(ch, state, now, fetch=fetch)
        if not item:
            log(f"[{ch['id']}] нових матеріалів немає, спробую в наступний слот")
            break
        text = (rewrite or make_text)(item, ch, src, api_key, model, fetch_page)
        if text is None:
            log(f"[{ch['id']}] не вдалося написати текст, спробую пізніше")
            state["seen"][ch["id"]].remove(item["id"])
            break
        if text == "SKIP":
            continue
        post = build_post(text, item, src, ch)
        image = make_image(headline_of(text), ch) if len(post) <= CAPTION_LIMIT else None
        if approval:
            draft_id = f"{int(now.timestamp())}{len(state['drafts'])}"
            header = f"📝 Чернетка для {html.escape(ch['name'])} ({html.escape(ch['id'])}):\n\n"
            buttons = [[{"text": "✅ Опублікувати", "callback_data": f"pub:{draft_id}"},
                        {"text": "❌ Пропустити", "callback_data": f"skip:{draft_id}"}]]
            photo_id = None
            r = tg.send_photo(admin_id, image, header + post, buttons) if image else {"ok": False}
            if r.get("ok"):
                photo_id = r["result"]["photo"][-1]["file_id"]
            else:
                r = tg.send(admin_id, header + post, buttons)
            if r.get("ok"):
                state["drafts"][draft_id] = {"channel": ch["id"], "text": post, "photo": photo_id,
                                             "button": url_button(item, src),
                                             "created": now.isoformat()}
        else:
            btn = url_button(item, src)
            r = tg.send_photo(ch["id"], image, post, btn) if image else {"ok": False}
            if not r.get("ok"):
                tg.send(ch["id"], post, btn)
        remember_post(item, state, ch["id"])
        state["last_slot"][ch["id"]] = slot
        break
    else:
        state["last_slot"][ch["id"]] = slot


if __name__ == "__main__":
    sys.exit(run())
