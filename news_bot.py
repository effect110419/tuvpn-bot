# -*- coding: utf-8 -*-
"""
TuVPN News Bot — контент-машина канала @tuvpn_news.

Каждый запуск (systemd-таймер, 3 раза в день):
 1. Берёт следующую тему из контент-плана (news_topics.py, ротация без повторов)
    или — если в RSS есть по-настоящему горячая профильная новость — новость.
 2. Пишет пост через Claude (structured outputs — API гарантирует валидный JSON;
    при превышении лимита длины пост автоматически сокращается вторым запросом).
    По редакционному графику 1–2 поста из каждых 4 заканчиваются коротким
    органичным упоминанием TuVPN (promo_queue в news_state.json).
 3. Рендерит футуристичную обложку под заголовок (news_cover.py, без внешних API).
 4. Шлёт Максиму предложку: фото + готовый caption + кнопки
    «✅ В канал» (публикация через copyMessage, хендлер в bot.py) и «❌ Пропустить».

CLI: --topic <id>  — принудительно конкретная тема
     --plan        — игнорировать горячие новости, только контент-план
     --dry         — не отправлять и не менять состояние: пост в stdout, обложка в /tmp/news_dry.png
Зависимости: anthropic, feedparser, requests, pillow
"""

import os
import sys
import json
import html
import random
import logging
import hashlib
import re
import requests
import feedparser
from datetime import datetime, timedelta, timezone

from news_topics import TOPICS, NEWS_META
from news_cover import generate_cover

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("news_bot")


def _load_env():
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    if not os.path.exists(env_path):
        return
    with open(env_path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip())


_load_env()

BOT_TOKEN     = os.environ.get("BOT_TOKEN", "")
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ANTHROPIC_URL = os.environ.get("ANTHROPIC_BASE_URL", "")
SUPERADMIN_ID = 784871620
STATE_FILE    = os.path.join(os.path.dirname(os.path.abspath(__file__)), "news_state.json")

MODEL = "claude-sonnet-5"          # тексты — маркетинг, экономить тут нельзя
HOT_NEWS_MIN_SCORE = 12            # порог «горячей» новости, перебивающей контент-план
HOT_NEWS_PROBABILITY = 0.35        # даже горячую берём не всегда — план важнее

# ── визуальные стили обложек (AI-генерация, ротация по очереди) ──────
IMAGE_MODEL = "openai/gpt-image-1"
IMAGE_SIZE = "1536x1024"   # альбомная, под Telegram-превью
IMAGES_URL = "https://api.proxyapi.ru/v1/images/generations"

IMAGE_STYLES = [
    {
        "name": "Корпоративный 3D-минимализм",
        "suffix": ("3D icon, minimalist corporate style, isometric, smooth textures, "
                   "vibrant color palette, tech aesthetics, render"),
    },
    {
        "name": "Фотореализм с эффектом вспышки",
        "suffix": ("Photojournalism style, caught on camera, raw photography, direct flash, "
                   "candid shot, highly detailed, 4k"),
    },
    {
        "name": "Неоновый киберпанк / Футуризм",
        "suffix": ("Cyberpunk style, neon glow, digital interface elements, dark background, "
                   "holographic, tech, futuristic, sci-fi"),
    },
    {
        "name": "Векторная инфографика",
        "suffix": ("Flat vector illustration, infographic style, clean corporate design, "
                   "minimal, simple shapes, 2D"),
    },
]

# ── КОНТЕКСТ О ПРОДУКТЕ (только чтобы модель не наврала, НЕ для рекламы) ──
PRODUCT_FACTS = """
Канал ведёт команда VPN-сервиса TuVPN (протокол VLESS + Reality, раздельная маршрутизация:
российские сервисы напрямую, заблокированные — через туннель). Эти факты — только для
твоего собственного понимания сути, если тема поста прямо касается устройства современных VPN.
НАЗВАНИЯ технологий (VLESS, Reality, маршрутизация и т.п.) в САМ ТЕКСТ ПОСТА не переносить —
если нужно объяснить, как это работает, — только бытовым образом, без терминов (см. ниже).
Цены, тарифы и условия сервиса в постах НЕ упоминаются никогда.
"""

BRAND_VOICE = """
Редполитика канала:
- Это блог о цифровой жизни для ШИРОКОЙ аудитории — НЕ для айтишников и НЕ рекламная витрина.
  Читатель — обычный человек без технического образования: продавец, водитель, студент,
  родитель, который просто пользуется телефоном. Он не знает и не обязан знать слова
  «протокол», «шифрование», «маршрутизация», «IP-адрес», «сервер», «туннель», «узел», «трафик»,
  «TCP/UDP», названия технологий (VPN-протоколов, DPI и т.п.) — и ему не должно быть нужно их
  знать, чтобы дочитать пост и всё понять.
- Голос: любопытный рассказчик, а не технарь. Объясняет через бытовые образы и аналогии из
  жизни (посылка, конверт, курьер, очередь в магазине, телефонная книга, почтальон), а не
  языком документации. Находит неожиданные факты, не умничает, не пугает, не заискивает.
- Самопроверка перед финалом текста: если это прочитает человек, который ни разу не открывал
  настройки VPN на телефоне, — поймёт ли он КАЖДОЕ предложение с первого раза? Если хоть одно
  слово похоже на термин из инструкции роутера — замени его на обычное разговорное слово или
  на образ. Слова «VPN», «Tor», «прокси», названия сервисов (Google, WhatsApp, Telegram) —
  не термины, а бытовые названия, их использовать можно и нужно.
- Конкретика вместо воды: цифры, даты, названия, примеры из жизни, вау-факты — но упакованные
  в простые бытовые слова, без инженерной лексики.
- Лёгкая ирония допустима, кликбейт-истерика — нет.
- Упоминание TuVPN регулируется редакционным графиком — отдельное правило в задании ниже.
  Самовольно бренд не упоминаем.
- Никогда не обещаем «анонимность от спецслужб», не даём юридических советов,
  не призываем нарушать закон.
- Instagram и Meta упоминаем со звёздочкой: Instagram* (*запрещён в РФ).
"""

JARGON_GUARD = """
ЗАПРЕЩЁННЫЕ ФОРМУЛИРОВКИ (замени на бытовые, даже если тема — про технологию):
- «IP-адрес» → «цифровой адрес устройства в интернете» — или вообще не упоминать
- «шифрование/шифрует» → «превращает данные в нечитаемый код» / «запирает на секретный замок»
- «туннель» (в инженерном смысле) → «защищённый канал связи» — не чаще одного раза за пост,
  дальше используй бытовой образ (труба, бронированный конверт), а не сам термин
- «трафик» → «то, что вы смотрите и отправляете в интернете» / «интернет-активность»
- «сервер» → «удалённый компьютер, который отвечает на запрос» (или вообще не упоминать механику)
- «протокол», «маршрутизация», «TCP/UDP», «DNS-over-HTTPS», «DPI», названия конкретных
  VPN-технологий (VLESS, Reality, WireGuard, OpenVPN, Shadowsocks и т.п.) — ЗАПРЕЩЕНЫ в тексте
  поста целиком, включая абзац с TuVPN. Если нужно объяснить принцип — только через образ
  («выглядит для посторонних как обычный заход на сайт», а не «неотличим от HTTPS-трафика»)
- «узел», «нода» → «промежуточная точка на пути» или конкретный бытовой образ
Слова «VPN», «Tor», «прокси» — не термины, а названия вещей, их писать можно свободно.
Проверочный вопрос на каждое предложение: сказал бы это обычный человек другу за чаем?
Нет — переформулируй.
"""

# ── RSS для контекста и горячих новостей ─────────────────────────────
# Узкие ленты (блокировки/безопасность) — для «горячих» новостей по теме канала.
# Общая лента Habr — для широкого контекста (ИИ, гаджеты, интернет-культура),
# чтобы темы из нового, более разнообразного контент-плана тоже получали
# актуальный новостной фон, а не только VPN/блокировки.
RSS_FEEDS = [
    ("https://www.cnews.ru/inc/rss/news.xml",                       "CNews"),
    ("https://habr.com/ru/rss/hub/network_technologies/all/?fl=ru", "Habr Сети"),
    ("https://habr.com/ru/rss/hub/information_security/all/?fl=ru", "Habr Безопасность"),
    ("https://www.securitylab.ru/rss/",                             "SecurityLab"),
    ("https://habr.com/ru/rss/all/all/?fl=ru",                      "Habr Общее"),
]

STRONG_KEYWORDS = [
    "vpn", "впн", "роскомнадзор", "ркн", "рунет", "блокировк", "замедлен",
    "wireguard", "xray", "shadowsocks", "v2ray", "dpi", "тспу", "цензур",
]

# Широкие ключевые слова под новый, более разнообразный контент-план
# (ИИ, гаджеты, мошенничество, спутники и т.п.) — считаются как WEAK_KEYWORDS.
WIDE_WEAK_KEYWORDS = [
    "нейросет", "искусственный интеллект", "ии ", "дипфейк", "deepfake",
    "умный дом", "смартфон", "гаджет", "криптовалют", "биометри",
    "спутник", "starlink", "мошенник", "утечка данных", "умные часы",
]
WEAK_KEYWORDS = [
    "telegram", "телеграм", "youtube", "ютуб", "прокси", "tor", "dns",
    "приватност", "анонимност", "шифрован", "утечк", "слежк", "провайдер",
]


def strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text or "").strip()


# ── состояние (ротация тем + кэш новостей) ───────────────────────────

def load_state() -> dict:
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state: dict):
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
    except Exception as e:
        log.warning(f"Не удалось сохранить состояние: {e}")


def next_topic(state: dict) -> dict:
    """Следующая тема цикла. Цикл — перемешанный список id, без повторов до конца."""
    ids = [t["id"] for t in TOPICS]
    cycle = [i for i in state.get("cycle", []) if i in ids]
    if not cycle:
        cycle = ids[:]
        random.shuffle(cycle)
        log.info("Контент-план: новый цикл из %d тем", len(cycle))
    topic_id = cycle.pop(0)
    state["cycle"] = cycle
    return next(t for t in TOPICS if t["id"] == topic_id)


# ── новости ──────────────────────────────────────────────────────────

def fetch_news(state: dict) -> list:
    """Свежие релевантные статьи из RSS (для контекста и «горячего» режима)."""
    articles = []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=48)
    sent = state.get("sent_news", {})
    sent_cutoff = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    state["sent_news"] = {k: v for k, v in sent.items() if v > sent_cutoff}

    for url, source in RSS_FEEDS:
        try:
            feed = feedparser.parse(url)
            for entry in (feed.entries or [])[:25]:
                title = strip_html(entry.get("title") or "")
                summary = strip_html(entry.get("summary") or entry.get("description") or "")[:500]
                link = (entry.get("link") or "").strip()
                if not title or not link:
                    continue
                uid = hashlib.md5(link.encode()).hexdigest()[:12]
                if uid in state["sent_news"]:
                    continue
                pub = entry.get("published_parsed") or entry.get("updated_parsed")
                if pub:
                    try:
                        if datetime(*pub[:6], tzinfo=timezone.utc) < cutoff:
                            continue
                    except Exception:
                        pass
                text_lower = (title + " " + summary).lower()
                strong = sum(1 for kw in STRONG_KEYWORDS if kw in text_lower)
                weak = sum(1 for kw in WEAK_KEYWORDS if kw in text_lower)
                wide = sum(1 for kw in WIDE_WEAK_KEYWORDS if kw in text_lower)
                score = strong * 4 + weak + wide * 2
                # Пропускаем либо явную VPN/блокировочную тему, либо достаточно уверенное
                # совпадение по широким темам (ИИ, гаджеты, мошенничество и т.п.) — так
                # новостной фон доступен и новому, более разнообразному контент-плану.
                if strong == 0 and wide < 2:
                    continue
                articles.append({"uid": uid, "title": title, "summary": summary,
                                 "link": link, "source": source, "score": score})
        except Exception as e:
            log.warning(f"RSS {source}: {e}")

    articles.sort(key=lambda x: x["score"], reverse=True)
    log.info(f"Релевантных новостей: {len(articles)}")
    return articles


# ── ротация упоминаний TuVPN (1–2 поста из каждых 4) ─────────────────

def next_promo_flag(state: dict) -> bool:
    """Окно из 4 постов: в 1–2 случайных слотах пост заканчивается упоминанием TuVPN."""
    queue = [v for v in state.get("promo_queue", []) if isinstance(v, bool)]
    if not queue:
        n = random.choice([1, 2])
        queue = [True] * n + [False] * (4 - n)
        random.shuffle(queue)
        log.info("Промо-график: новое окно из 4 постов, упоминаний TuVPN: %d", n)
    flag = queue.pop(0)
    state["promo_queue"] = queue
    return flag


def next_image_style(state: dict) -> dict:
    """Следующий визуальный стиль обложки — строго по кругу (0,1,2,3,0,...), а не случайно."""
    idx = state.get("image_style_idx", 0) % len(IMAGE_STYLES)
    state["image_style_idx"] = (idx + 1) % len(IMAGE_STYLES)
    return IMAGE_STYLES[idx]


# ── генерация текста ─────────────────────────────────────────────────

POST_TARGET = 800   # целевая длина поста для промпта
POST_LIMIT = 950    # жёсткий потолок (Telegram caption — 1024, оставляем запас)

# схема для structured outputs: API гарантирует валидный JSON ровно этой формы
POST_SCHEMA = {
    "type": "object",
    "properties": {
        "cover_title": {"type": "string"},
        "cover_subtitle": {"type": "string"},
        "post": {"type": "string"},
        "image_prompt": {"type": "string"},
    },
    "required": ["cover_title", "cover_subtitle", "post", "image_prompt"],
    "additionalProperties": False,
}

def _classify_api_error(e: Exception) -> str:
    """Переводит ошибку API в понятную человеку причину."""
    s = str(e)
    low = s.lower()
    if "401" in s or "authentication" in low or "invalid x-api-key" in low:
        return "ключ API отклонён (401) — проверь ANTHROPIC_API_KEY в .env"
    if "402" in s or "insufficient" in low or "balance" in low or "credit" in low or "quota" in low:
        return "закончились средства/кредиты на API (402) — пополни баланс proxyapi"
    if "429" in s or "rate limit" in low:
        return "превышен лимит запросов API (429) — попробуй чуть позже"
    if "529" in s or "overloaded" in low:
        return "API перегружен (529) — попробуй чуть позже"
    if "timed out" in low or "timeout" in low:
        return "таймаут запроса к API — сеть или API тормозят"
    if "connection" in low or "connect" in low:
        return "нет соединения с API"
    return f"ошибка API: {s[:200]}"


def _claude(prompt: str, structured: bool = True) -> str:
    import anthropic
    client = anthropic.Anthropic(
        api_key=ANTHROPIC_KEY,
        **({"base_url": ANTHROPIC_URL} if ANTHROPIC_URL else {}),
    )
    # structured outputs: сервер валидирует ответ по схеме — JSON всегда корректный.
    # Передаём через extra_body, чтобы не зависеть от версии SDK на сервере.
    extra = {}
    if structured:
        extra["extra_body"] = {
            "output_config": {"format": {"type": "json_schema", "schema": POST_SCHEMA}}
        }
    msg = client.messages.create(
        model=MODEL,
        # у sonnet-5 адаптивное мышление включено по умолчанию и тратит max_tokens —
        # даём запас, иначе JSON приходит обрезанным
        max_tokens=6000,
        messages=[{"role": "user", "content": prompt}],
        **extra,
    )
    # ответ может содержать thinking-блоки — берём только текстовые
    parts = [b.text for b in msg.content if getattr(b, "type", "") == "text"]
    return "\n".join(parts).strip()


def generate_ai_cover(image_prompt: str, style: dict) -> bytes:
    """AI-обложка через proxyapi.ru (OpenAI-совместимый /v1/images/generations,
    тот же ключ, что и для Claude). Кидает исключение при любой проблеме —
    вызывающий код сам решает, падать в процедурный generate_cover() или нет."""
    if not ANTHROPIC_KEY:
        raise RuntimeError("ANTHROPIC_API_KEY не задан — AI-обложка недоступна")
    full_prompt = (
        f"{image_prompt} {style['suffix']}. "
        f"No text, no letters, no numbers, no logos, no watermarks anywhere in the image."
    )
    r = requests.post(
        IMAGES_URL,
        headers={"Authorization": f"Bearer {ANTHROPIC_KEY}", "Content-Type": "application/json"},
        json={"model": IMAGE_MODEL, "prompt": full_prompt, "size": IMAGE_SIZE, "n": 1},
        timeout=90,
    )
    r.raise_for_status()
    body = r.json()
    b64 = body["data"][0]["b64_json"]
    import base64
    return base64.b64decode(b64)


def _parse_json_answer(raw: str) -> dict | None:
    """Достаёт JSON из ответа модели (терпит ```json обёртки и сырые переносы строк)."""
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    if not m:
        log.warning("В ответе нет JSON: %s", raw[:200])
        return None
    blob = m.group(0)
    for parser in (
        lambda s: json.loads(s),
        lambda s: json.loads(s, strict=False),  # разрешает \n внутри строк
    ):
        try:
            data = parser(blob)
            if data.get("post") and data.get("cover_title"):
                return data
        except Exception:
            continue
    log.warning("JSON не распарсился: %s", blob[:200])
    return None


def _sanitize_html(text: str) -> str:
    """Оставляет только <b>/<i>, при несбалансированных тегах убирает все —
    иначе Telegram отклонит caption целиком."""
    text = re.sub(r"<(?!/?(?:b|i)>)[^>]*>", "", text).strip()
    for tag in ("b", "i"):
        if text.count(f"<{tag}>") != text.count(f"</{tag}>"):
            return re.sub(r"</?[bi]>", "", text)
    return text


def _shorten_post(data: dict, structured: bool) -> dict | None:
    """Отдельный запрос на сжатие готового поста — надёжнее, чем регенерация с нуля."""
    prompt = f"""Ниже пост для Telegram-канала длиной {len(data["post"])} символов — это слишком длинно.
Сократи текст поста до {POST_TARGET} символов МАКСИМУМ (включая HTML-теги и хэштеги):
убери наименее важные детали, сохрани хук первой строки, суть, финальный вывод и хэштеги.
Форматирование — только <b> и <i>. cover_title и cover_subtitle не меняй.

{json.dumps(data, ensure_ascii=False)}

Ответь СТРОГО одним JSON-объектом вида {{"cover_title": "...", "cover_subtitle": "...", "post": "..."}} без пояснений."""
    try:
        return _parse_json_answer(_claude(prompt, structured))
    except Exception as e:
        log.warning("Сжатие поста не удалось: %s", e)
        return None


def generate_content(topic: dict | None, article: dict | None, news_context: list,
                     promo: bool = False) -> tuple:
    """Пост + заголовок/подзаголовок обложки.
    Возвращает (data, None) при успехе или (None, причина) при неудаче."""
    if not ANTHROPIC_KEY:
        return None, "ANTHROPIC_API_KEY не задан в .env — генерация невозможна"

    if topic:
        task = (f"Тема поста из контент-плана: «{topic['title']}»\n"
                f"Редакторский бриф (угол подачи): {topic['brief']}")
    else:
        task = (f"Пост по горячей новости:\n"
                f"Заголовок: {article['title']}\nИсточник: {article['source']}\n"
                f"Суть: {article['summary']}\n"
                f"Свяжи новость с пользой/риском для обычного пользователя интернета в РФ.")

    ctx = ""
    if news_context:
        ctx = "\nСвежий новостной фон (используй ТОЛЬКО если органично усиливает пост):\n" + \
              "\n".join(f"- {a['title']}" for a in news_context[:3])

    if promo:
        mention_rule = ("5. Упоминание TuVPN (по редакционному графику — именно в этом посте): "
                        "в КОНЦЕ поста, перед хэштегами, добавь 1–2 ПРОСТЫХ предложения, органично "
                        "вытекающие из темы — без единого технического термина или названия технологии "
                        "(см. JARGON_GUARD выше — правило действует и здесь). Объясни пользу бытовым "
                        "языком, например: «в TuVPN трафик выглядит для посторонних как обычный заход "
                        "на сайт — не отличить, что это вообще VPN». Тон нейтральный, как дружеский "
                        "совет между делом, не как реклама. БЕЗ цен, тарифов, призывов "
                        "«подключайся/попробуй», ссылок и @-хендлов.")
    else:
        mention_rule = "5. TuVPN в этом посте НЕ упоминай вовсе — ни прямо, ни намёком."

    prompt = f"""Ты — автор блога о цифровой жизни для широкой аудитории — Telegram-канала для обычных людей, не айтишников.
Твои посты собирают высокий охват, потому что их реально интересно читать: цепляют с первой строки, дают пользу или неожиданный факт, написаны простым языком без терминов — и не пахнут рекламой.

{BRAND_VOICE}
{JARGON_GUARD}
{PRODUCT_FACTS}
{task}
{ctx}

Напиши пост для Telegram-канала. Жёсткие требования:
1. Первая строка — хук: <b>жирный заголовок</b> с 1 эмодзи. Не повторяй тему дословно — переформулируй так, чтобы захотелось читать дальше (вопрос, цифра, неожиданный факт).
2. Тело: 2–3 коротких абзаца ИЛИ абзац + маркированный список (маркер «—» или эмодзи). Каждое предложение несёт факт, пользу или наблюдение. Пустая строка между абзацами.
3. Конкретика обязательна: названия, цифры, даты, примеры — но простыми словами (см. JARGON_GUARD). Никаких «в современном мире» и «как известно». Не выдумывай факты, в которых не уверен; лучше меньше цифр, но точных.
4. Финал — сильный вывод, неожиданная мысль или практический совет одной строкой. ЗАПРЕЩЕНО всегда: любые телеграм-хендлы (@-упоминания), ссылки-приглашения, упоминания цен, тарифов, пробных периодов и промо-акций.
{mention_rule}
6. Последняя строка: 2–3 тематических хэштега (без #TuVPN).
7. Форматирование: ТОЛЬКО HTML-теги <b> и <i>, обязательно закрытые. БЕЗ markdown, без других тегов.
8. ДЛИНА ПОСТА: это caption к фото, лимит жёсткий. Пиши сразу компактно, целься в 600–{POST_TARGET} символов включая теги и хэштеги; {POST_TARGET} — потолок. Лучше выбросить второстепенный факт, чем превысить.

Также придумай текст для обложки:
- cover_title: 3–6 слов, мощная выжимка поста (НЕ обязательно = заголовку поста). Одно ключевое слово оберни в *звёздочки* — оно будет подсвечено неоном. Без @-хендлов.
- cover_subtitle: до 7 слов, поясняющая строка без точки в конце, без @-хендлов и промо.

И отдельно — image_prompt: сцена для AI-генерации картинки к посту (НЕ текст поста, а именно
визуальная сцена). Требования:
- На английском языке, 1–3 содержательных предложения.
- Конкретный предметный образ, который передаёт СУТЬ темы поста буквально (не абстрактная
  метафора вроде «глобальная сеть»), например: рука со смартфоном в ночном городе, человек за
  ноутбуком в кафе, спутниковая тарелка на крыше, ряд серверных стоек, турист с телефоном в
  аэропорту — то, что реально узнаваемо на картинке.
- БЕЗ текста, букв, цифр, логотипов, надписей на картинке — только визуальная сцена.
- Без названий брендов и конкретных людей.

Ответь СТРОГО одним JSON-объектом без пояснений, переносы строк внутри значений экранируй как \\n:
{{"cover_title": "...", "cover_subtitle": "...", "post": "...", "image_prompt": "..."}}"""

    last_reason = "неизвестная ошибка"
    structured = True
    for attempt in range(3):
        try:
            raw = _claude(prompt, structured)
        except Exception as e:
            # прокси/старый API могут не знать output_config — падаем на обычный режим
            if structured and "400" in str(e):
                log.warning("Structured output отклонён (%s) — переключаюсь на обычный режим", str(e)[:120])
                structured = False
                continue
            last_reason = _classify_api_error(e)
            log.error(f"Claude API error: {e}")
            continue

        data = _parse_json_answer(raw)
        if not data:
            last_reason = "модель вернула невалидный ответ (JSON не распарсился)"
            log.warning("Ответ не распарсился, попытка %d", attempt + 1)
            continue

        data["post"] = _sanitize_html(data["post"])

        # превышение лимита чиним отдельным запросом на сжатие, а не регенерацией
        if len(data["post"]) > POST_LIMIT:
            log.warning("Пост длиннее лимита (%d > %d) — сжимаю", len(data["post"]), POST_LIMIT)
            shorter = _shorten_post(data, structured)
            if shorter:
                shorter["post"] = _sanitize_html(shorter["post"])
                if len(shorter["post"]) <= POST_LIMIT:
                    data = shorter
            if len(data["post"]) > POST_LIMIT:
                last_reason = f"пост превысил лимит длины ({len(data['post'])} символов)"
                log.warning("Сжать не удалось, попытка %d", attempt + 1)
                continue

        plain = re.sub(r"<[^>]+>", "", data["post"])
        log.info("Текст готов: %d символов (plain %d), обложка: %s",
                 len(data["post"]), len(plain), data["cover_title"])
        return data, None
    return None, last_reason


# ── уведомление о сбое ───────────────────────────────────────────────

def send_failure_notice(reason: str) -> bool:
    """Сообщает суперадмину о неудачной генерации, с кнопкой повтора."""
    try:
        kb = {"inline_keyboard": [[{"text": "🔁 Попробовать снова", "callback_data": "news_retry"}]]}
        r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage", json={
            "chat_id": SUPERADMIN_ID,
            "text": ("⚠️ <b>Не удалось сгенерировать пост</b>\n\n"
                     f"Причина: {html.escape(reason)[:800]}"),
            "parse_mode": "HTML",
            "reply_markup": kb,
            "disable_web_page_preview": True,
        }, timeout=15)
        ok = bool(r.json().get("ok"))
        log.info("Уведомление о сбое: %s", "доставлено" if ok else "НЕ доставлено")
        return ok
    except Exception as e:
        log.error(f"Не удалось отправить уведомление о сбое: {e}")
        return False


def _fail(reason: str):
    """Единая точка выхода при сбое: уведомляем и завершаемся.
    exit 0 — сбой обработан (уведомление доставлено), OnFailure не сработает.
    exit 1 — уведомить не удалось, systemd OnFailure отправит запасное уведомление."""
    log.error("Генерация не удалась: %s", reason)
    sys.exit(0 if send_failure_notice(reason) else 1)


# ── отправка предложки ───────────────────────────────────────────────

def send_proposal(data: dict, cover_png: bytes, meta_line: str) -> bool:
    """Фото + чистый caption (готов к публикации) + кнопки. Мета — отдельным сообщением."""
    base = f"https://api.telegram.org/bot{BOT_TOKEN}"

    # мета-сообщение (не попадёт в канал — публикуется только фото ниже)
    try:
        requests.post(f"{base}/sendMessage", json={
            "chat_id": SUPERADMIN_ID,
            "text": f"🗞 <b>Предложка для @tuvpn_news</b>\n{meta_line}",
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }, timeout=15)
    except Exception:
        pass

    keyboard = {"inline_keyboard": [[
        {"text": "✅ В канал", "callback_data": "news_pub"},
        {"text": "❌ Пропустить", "callback_data": "news_skip"},
    ]]}
    caption = data["post"][:1024]
    try:
        r = requests.post(
            f"{base}/sendPhoto",
            data={"chat_id": SUPERADMIN_ID, "caption": caption, "parse_mode": "HTML",
                  "reply_markup": json.dumps(keyboard)},
            files={"photo": ("cover.png", cover_png, "image/png")},
            timeout=60,
        )
        resp = r.json()
        if resp.get("ok"):
            log.info("Предложка отправлена, message_id=%s", resp["result"]["message_id"])
            return True
        log.error("sendPhoto: %s", resp.get("description"))
        # fallback: HTML мог не пройти — шлём без parse_mode
        r2 = requests.post(
            f"{base}/sendPhoto",
            data={"chat_id": SUPERADMIN_ID, "caption": re.sub(r"<[^>]+>", "", caption),
                  "reply_markup": json.dumps(keyboard)},
            files={"photo": ("cover.png", cover_png, "image/png")},
            timeout=60,
        )
        return bool(r2.json().get("ok"))
    except Exception as e:
        log.error(f"sendPhoto exception: {e}")
        return False


# ── main ─────────────────────────────────────────────────────────────

def main():
    if not BOT_TOKEN:
        log.error("BOT_TOKEN не задан")
        sys.exit(1)

    force_topic = None
    plan_only = "--plan" in sys.argv
    dry_run = "--dry" in sys.argv
    if "--topic" in sys.argv:
        try:
            force_topic = sys.argv[sys.argv.index("--topic") + 1]
        except IndexError:
            pass

    state = load_state()
    articles = fetch_news(state)

    topic, article = None, None
    if force_topic:
        topic = next((t for t in TOPICS if t["id"] == force_topic), None)
        if not topic:
            log.error("Тема %s не найдена. Доступные: %s", force_topic, ", ".join(t["id"] for t in TOPICS))
            sys.exit(1)
    elif (not plan_only and articles and articles[0]["score"] >= HOT_NEWS_MIN_SCORE
          and random.random() < HOT_NEWS_PROBABILITY):
        article = articles[0]
        log.info("Горячая новость перебила план: [%s] %s (score=%d)",
                 article["source"], article["title"][:70], article["score"])
    else:
        topic = next_topic(state)
        log.info("Тема из плана: %s", topic["title"])

    # новостной контекст — только темам, которым он полезен
    ctx = articles[:3] if (topic and topic.get("news_context")) else []
    promo = next_promo_flag(state)
    if promo:
        log.info("Этот пост — с упоминанием TuVPN (по графику)")
    data, gen_error = generate_content(topic, article, ctx, promo=promo)
    if not data:
        if dry_run:
            log.error("Генерация не удалась: %s", gen_error)
            sys.exit(1)
        _fail(gen_error)

    meta = topic if topic else NEWS_META
    cover_title = data.get("cover_title") or (topic["title"] if topic else article["title"])
    style = next_image_style(state)
    image_prompt = data.get("image_prompt") or f"{cover_title}. {data.get('cover_subtitle') or ''}"
    cover, used_style = None, None
    try:
        cover = generate_ai_cover(image_prompt, style)
        used_style = style["name"]
        log.info("AI-обложка готова (%s): %d байт", style["name"], len(cover))
    except Exception as e:
        log.warning("AI-обложка не удалась (%s) — fallback на процедурную: %s", style["name"], str(e)[:200])
        try:
            cover = generate_cover(
                title=cover_title,
                subtitle=data.get("cover_subtitle") or "",
                palette=meta["palette"],
                motif=meta["motif"],
                seed=random.randint(0, 10 ** 9),
            )
            used_style = "процедурная (fallback)"
        except Exception as e2:
            if dry_run:
                raise
            _fail(f"ошибка генерации обложки (AI и fallback): {str(e2)[:200]}")
    log.info("Обложка готова: %d байт, стиль: %s", len(cover), used_style)

    if dry_run:
        with open("/tmp/news_dry.png", "wb") as f:
            f.write(cover)
        print("── упоминание TuVPN:", "да" if promo else "нет")
        print("── стиль обложки:", used_style)
        print("── image_prompt:", data.get("image_prompt"))
        print("── cover_title:", data.get("cover_title"))
        print("── cover_subtitle:", data.get("cover_subtitle"))
        print("── post ──\n" + data["post"])
        return

    if topic:
        meta_line = f"📋 Тема плана: <i>{html.escape(topic['title'])}</i>\n🎨 Стиль: <i>{html.escape(used_style)}</i>"
    else:
        meta_line = (f"🔥 Горячая новость: <i>{html.escape(article['title'])}</i>\n"
                     f'📡 {html.escape(article["source"])} · <a href="{article["link"]}">оригинал</a>\n'
                     f"🎨 Стиль: <i>{html.escape(used_style)}</i>")

    if send_proposal(data, cover, meta_line):
        if article:
            state.setdefault("sent_news", {})[article["uid"]] = datetime.now(timezone.utc).isoformat()
        save_state(state)
        log.info("Готово")
    else:
        # тему возвращаем в начало цикла, чтобы не потерять
        if topic:
            state["cycle"] = [topic["id"]] + state.get("cycle", [])
            save_state(state)
        _fail("Telegram не принял предложку (sendPhoto) — подробности в journalctl -u tuvpn-news")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        # непредвиденный краш: пытаемся уведомить сами, иначе сработает systemd OnFailure
        log.exception("Необработанная ошибка")
        _fail(f"внутренняя ошибка: {type(e).__name__}: {str(e)[:200]}")
