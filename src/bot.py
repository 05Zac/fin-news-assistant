#!/usr/bin/env python3
"""
bot.py — v3 Discord app: /news, /ask, /brief over the fin-news DB.

Runs as a gateway bot (no public URL needed). Reads the DB read-only.
Env: DISCORD_BOT_TOKEN, optional DISCORD_GUILD_ID (commands appear instantly in that server),
FREE_API_KEY / FREE_API_BASE for /ask.
"""
from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import sys
import time
from contextlib import closing

sys.path.insert(0, os.path.dirname(__file__))
import entities  # noqa: E402
import llm  # noqa: E402
from agent_pm import split_message  # noqa: E402
from config import db_path  # noqa: E402

SEARCH_ONLY_SQL = "('gdelt', 'ecb_fx')"  # see sources.SEARCH_ONLY
NEWS_LIMIT = 8
ASK_ARTICLES = 40
ASK_COOLDOWN_S = 5
ASK_BUDGET_S = 120  # Discord lets a deferred reply wait 15 min; users won't

_ASK_SYSTEM = (
    "You are a financial news assistant. Answer the user's question using ONLY the numbered "
    "articles given (each starts with its date; today is {today}). Prefer the newest articles "
    "unless the question asks about an earlier time. Cite articles as [n] after each claim. If the articles do not answer the "
    "question, say so plainly. Start with one line 'TL;DR: <one sentence>', then up to 8 "
    "bullets (350 words in all), grouped by theme when there are several. No investment advice."
)
_LINK_SYSTEM = (
    "You are a financial news assistant. Summarize the article text given. Start with one line "
    "'TL;DR: <one sentence>', then up to 8 bullets with the key facts and numbers, then one "
    "line 'Market impact: <assets likely affected and which way>'. Use only the article text. "
    "No investment advice."
)
_URL_RE = re.compile(r"https?://[^\s<>]+")
LINK_MAX_BYTES = 2_000_000
LINK_CHARS = 20000


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path()}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august",
           "september", "october", "november", "december")
_MONTH_RE = re.compile(r"\b(" + "|".join(m[:3] for m in _MONTHS) + r")[a-z]*\b(?:\s+(20\d\d))?", re.I)


def month_range(text: str, today=None) -> tuple[str, str] | None:
    """('2026-10-01', '2026-11-01') when the text names a month; the latest one not in the future."""
    import datetime as dt
    today = today or dt.date.today()
    m = _MONTH_RE.search(text)
    if not m or (m.group(1).lower() == "may" and not m.group(2)):  # "may" is usually the verb
        return None
    month = [x[:3] for x in _MONTHS].index(m.group(1).lower()[:3]) + 1
    year = int(m.group(2)) if m.group(2) else today.year - (month > today.month)
    end = dt.date(year + (month == 12), month % 12 + 1, 1)
    return dt.date(year, month, 1).isoformat(), end.isoformat()


def _cased(conn: sqlite3.Connection, query: str) -> str:
    """Users type 'apple' or 'aapl'; entity aliases are case-sensitive (so 'an apple' isn't AAPL).
    Add the capitalised words and any word that is itself a ticker code, upper-cased."""
    known = {c for (c,) in conn.execute("SELECT code FROM entities")}
    words = re.findall(r"[A-Za-z0-9&.+-]+", query)
    extra = [w.upper() for w in words if w.upper() in known and w != w.upper()]
    return " ".join([query, " ".join(w.capitalize() for w in words), *extra])


_REL_RE = re.compile(r"\b(?:past|last|previous)\s+(\d+|a|one|two|three|few|couple(?: of)?)?\s*(day|week|month)s?\b"
                     r"|\b(today|yesterday|this week|this month)\b", re.I)
_NUM = {"a": 1, "one": 1, "two": 2, "three": 3, "few": 3, "couple": 2, "couple of": 2}


def relative_range(text: str) -> tuple[str, str] | None:
    """'past 2 weeks', 'last month', 'yesterday', 'this week' -> SQLite datetime modifiers."""
    m = _REL_RE.search(text)
    if not m:
        return None
    if m.group(3):
        days = {"today": 1, "yesterday": 2, "this week": 7, "this month": 31}[m.group(3).lower()]
    else:
        n = m.group(1) or "1"
        n = int(n) if n.isdigit() else _NUM[n.lower()]
        days = n * {"day": 1, "week": 7, "month": 31}[m.group(2).lower()]
    return f"-{days} days", "9999-12-31"


_STOP = set("""a an the and or of to in on for at by with about from into over past last previous
this that these those what whats what's how why when who which is are was were be been do does did
doing done has have had news stock stocks share shares price prices company companies week weeks
day days month months year years today yesterday recent recently latest update tell me us show give
going doing performing look looking happen happened happening think will would could should any
summary summarize market markets""".split())


def live_company_news(query: str, start: str | None = None, limit: int = ASK_ARTICLES,
                      get=None) -> list[dict]:
    """Stocks outside the entities table: find the company on Finnhub and pull its news live.
    Up to 3 symbol searches per question; [] when nothing matches or no key."""
    import datetime as dt
    import requests
    key = os.getenv("FINNHUB_API_KEY")
    if not key:
        return []
    get = get or (lambda url, params: requests.get(url, params={**params, "token": key}, timeout=15).json())
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z.&-]+", query) if w.lower() not in _STOP][:3]
    for w in words:
        try:
            found = get("https://finnhub.io/api/v1/search", {"q": w}).get("result", [])
        except Exception:  # noqa: BLE001 - lookup is best effort
            return []
        match = next((x for x in found if x.get("type") == "Common Stock" and "." not in x["symbol"]
                      and (x["symbol"] == w.upper() or re.match(rf"{re.escape(w)}\b", x.get("description", ""), re.I))),
                     None)
        if not match:
            continue
        today = dt.date.today()
        frm = (start or "")[:10] if (start or "")[:1].isdigit() else (today - dt.timedelta(days=14)).isoformat()
        try:
            items = get("https://finnhub.io/api/v1/company-news",
                        {"symbol": match["symbol"], "from": frm, "to": today.isoformat()})
        except Exception:  # noqa: BLE001
            return []
        return [{"title": it.get("headline", ""), "url": it.get("url"), "symbols": match["symbol"],
                 "description": it.get("summary") or "", "source": it.get("source") or "finnhub",
                 "published_at": dt.datetime.fromtimestamp(int(it.get("datetime") or 0), dt.timezone.utc).isoformat()}
                for it in items if it.get("headline")][:limit]
    return []


def find_articles(conn: sqlite3.Connection, query: str, limit: int = NEWS_LIMIT,
                  days: int = 36500) -> list[sqlite3.Row]:
    """Articles for a ticker/topic/question, newest first: by entity tags, then by title words.
    Searches the whole database by default."""
    tags = entities.tag_text(conn, _cased(conn, query))
    # "apple stock": search Apple, not every article tagged 'stocks'; fall back to broader tags
    named = [t for t in tags if t["via"] == "mention" and t["kind"] in entities.TRADABLE_KINDS]
    codes = list(dict.fromkeys(t["code"] for t in (named or tags)))
    start, end = month_range(query) or relative_range(query) or (f"-{days} days", "9999-12-31")
    if not start[0].isdigit():
        start = conn.execute("SELECT datetime('now', ?)", (start,)).fetchone()[0]
    rows: list[sqlite3.Row] = []
    if codes:
        marks = ",".join("?" * len(codes))
        # an article named in its headline ranks above one tagged by body or fan-out
        rows = conn.execute(
            f"""SELECT r.id, r.title, r.url, r.published_at, r.symbols, r.description, r.source,
                       MAX(ae.in_title) AS hit
                FROM article_entities ae JOIN raw_events r ON r.id = ae.article_id
                WHERE ae.entity_code IN ({marks}) AND r.source NOT IN {SEARCH_ONLY_SQL}
                  AND r.source != 'forexfactory'
                  AND datetime(r.published_at) >= datetime(?) AND datetime(r.published_at) < datetime(?)
                GROUP BY r.id ORDER BY hit DESC, datetime(r.published_at) DESC LIMIT ?""",
            (*codes, start, end, limit),
        ).fetchall()
    if not named:
        live = live_company_news(query, start, limit)  # a company we don't track, e.g. Palantir
        if live:
            return live
    if not rows:
        words = [w for w in query.split() if len(w) > 2][:4]
        if words:
            where = " AND ".join("r.title LIKE ?" for _ in words)
            rows = conn.execute(
                f"""SELECT r.id, r.title, r.url, r.published_at, r.symbols, r.description, r.source
                    FROM raw_events r WHERE {where} AND r.source NOT IN {SEARCH_ONLY_SQL}
                      AND datetime(r.published_at) >= datetime(?) AND datetime(r.published_at) < datetime(?)
                    ORDER BY datetime(r.published_at) DESC LIMIT ?""",
                (*[f"%{w}%" for w in words], start, end, limit),
            ).fetchall()
    return rows


def _line(r: sqlite3.Row, n: int | None = None) -> str:
    title = (r["title"] or "(no title)").strip().replace("[", "(").replace("]", ")")
    link = f"[{title}](<{r['url']}>)" if r["url"] else title
    day = (r["published_at"] or "")[:10]
    tags = f" `{r['symbols'].replace(',', ', ')}`" if r["symbols"] else ""
    return f"{f'[{n}] ' if n else '- '}{link} · {day}{tags}"


def format_news(query: str, rows: list[sqlite3.Row]) -> str:
    if not rows:
        return f"No news for **{query}** in the database."
    return "\n".join([f"**Latest news: {query}**", *(_line(r) for r in rows)])


def latest_brief(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT summary_text FROM summaries ORDER BY id DESC LIMIT 1").fetchone()
    return row[0] if row else "No briefing yet."


_TAG_JUNK_RE = re.compile(r"</?(?:arg_value|arg_key|tool_call|tool_calls|function_calls?|answer|invoke|parameter)[^>]*>", re.I)


def _clean(text: str | None) -> str | None:
    """Drop tool-call/markup tags some free models leak into their answer."""
    return _TAG_JUNK_RE.sub("", text).strip() if text else text


_NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_CITE_RE = re.compile(r"\[(\d+)\]")


def fix_citations(text: str, rows: list) -> str:
    """When a bullet quotes numbers none of its cited articles contain, point it at the
    article that does. Lines without numbers, or whose numbers appear nowhere, are left as is."""
    docs = [f"{r['title']} {(r['description'] if 'description' in r.keys() else '') or ''} "
            f"{(r['symbols'] if 'symbols' in r.keys() else '') or ''}".replace(",", " ") for r in rows]
    out = []
    for line in text.splitlines():
        cited = [int(n) for n in _CITE_RE.findall(line) if 0 < int(n) <= len(docs)]
        nums = [n for n in _NUM_RE.findall(_CITE_RE.sub("", line)) if len(n.replace(",", "")) >= 3 or "." in n]
        if cited and nums and not any(n in docs[c - 1] for c in cited for n in nums):
            best = max(range(len(docs)), key=lambda i: sum(n in docs[i] for n in nums))
            if any(n in docs[best] for n in nums):
                line = _CITE_RE.sub("", line).rstrip(" .") + f" [{best + 1}]"
        elif cited and not nums:
            # no numbers to check: compare the claim's words with each article's
            words = {w for w in re.findall(r"[a-z]{4,}", line.lower()) if w not in _STOP}
            if len(words) >= 3:
                score = [len(words & set(re.findall(r"[a-z]{4,}", d.lower()))) / len(words) for d in docs]
                best = max(range(len(docs)), key=score.__getitem__)
                if max(score[c - 1] for c in cited) < 0.15 and score[best] >= 0.4:
                    line = _CITE_RE.sub("", line).rstrip(" .") + f" [{best + 1}]"
        out.append(line)
    return "\n".join(out)


def _public_url(url: str) -> bool:
    """Only fetch public web pages: a user-supplied link must not reach this machine or the LAN."""
    import ipaddress
    import socket
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    except OSError:
        return False
    return all(ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos)


def fetch_page(url: str) -> str:
    """Article text of a public page, following at most 3 redirects, each one checked."""
    import requests
    from sources import UA, _ArticleText
    for _ in range(4):
        if not _public_url(url):
            raise ValueError("that link isn't a public web page")
        resp = requests.get(url, headers=UA, timeout=20, stream=True, allow_redirects=False)
        if resp.is_redirect:
            url = requests.compat.urljoin(url, resp.headers.get("location", ""))
            continue
        resp.raise_for_status()
        page = resp.raw.read(LINK_MAX_BYTES, decode_content=True).decode(resp.encoding or "utf-8", "replace")
        for container in ("article", "main", "body"):
            parser = _ArticleText(lambda tag, attrs, c=container: tag == c)
            parser.feed(page)
            if len(" ".join(parser.paras)) > 300:
                return " ".join(parser.paras)[:LINK_CHARS]
        return " ".join(parser.paras)[:LINK_CHARS]
    raise ValueError("too many redirects")


def _default_chat(msgs):
    return llm._guarded_chat(msgs, budget=ASK_BUDGET_S, max_tokens=4000, temperature=0.2, timeout=90)


def summarize_link(conn: sqlite3.Connection, url: str, chat=None, fetch=fetch_page) -> str:
    try:
        text = fetch(url)
    except Exception as exc:  # noqa: BLE001 - any fetch failure becomes a plain reply
        text, err = "", str(exc)
    else:
        err = "no readable article text"
    if len(text) < 200:  # paywalled or script-only page: fall back to what the DB stored
        row = conn.execute("SELECT title, description FROM raw_events WHERE url = ?", (url,)).fetchone()
        text = f"{row[0]}. {row[1] or ''}" if row else text
    if len(text) < 80:
        return f"I couldn't read that link ({err})."
    out, _meta = (chat or _default_chat)([
        {"role": "system", "content": _LINK_SYSTEM + llm._ANSWER_RULE},
        {"role": "user", "content": f"Article ({url}):\n{text}"},
    ])
    out = _clean(out)
    return f"{out}\n\n**Source**\n<{url}>" if out else "The AI didn't answer in time. Try again in a minute."


def recent_articles(conn: sqlite3.Connection, limit: int = ASK_ARTICLES) -> list[sqlite3.Row]:
    return conn.execute(
        f"""SELECT id, title, url, published_at, symbols, description, source FROM raw_events
            WHERE source NOT IN {SEARCH_ONLY_SQL} AND source NOT IN ('forexfactory', 'finnhub')
            ORDER BY datetime(published_at) DESC LIMIT ?""", (limit,)).fetchall()


def answer(conn: sqlite3.Connection, question: str, chat=None, fetch=fetch_page) -> str:
    """/ask: a link is summarized; empty = latest-news recap; a bare topic = topic summary;
    otherwise a grounded answer from the matching articles. Every reply starts with a TL;DR."""
    question = question.strip()
    url = _URL_RE.search(question)
    if url:
        return summarize_link(conn, url.group(0), chat, fetch)
    if not question:
        rows = recent_articles(conn)
        question = "Summarize the most important market news right now and what it means for markets."
    else:
        rows = find_articles(conn, question, limit=ASK_ARTICLES)
        if "?" not in question and len(question.split()) <= 3:
            question = f"Summarize the recent news about {question} and its likely market impact."
    if not rows:
        return "I couldn't find news about that. Try `/news` with a ticker, e.g. `/news NVDA`."
    block = "\n".join(
        f"[{i}] {r['published_at'][:16]} {r['title']}. {(r['description'] or '')[:800]}"
        for i, r in enumerate(rows, 1)
    )
    text, _meta = (chat or _default_chat)([
        {"role": "system", "content": _ASK_SYSTEM.format(today=time.strftime("%Y-%m-%d")) + llm._ANSWER_RULE},
        {"role": "user", "content": f"Articles:\n{block}\n\nQuestion: {question}"},
    ])
    text = _clean(text)
    if not text:
        return "The AI didn't answer in time. Here are the articles I found:\n" + "\n".join(
            _line(r, i) for i, r in enumerate(rows[:NEWS_LIMIT], 1))
    text = fix_citations(text, rows)
    used = sorted({int(n) for n in re.findall(r"\[(\d+)\]", text) if 0 < int(n) <= len(rows)})
    sources = [_line(rows[n - 1], n) for n in used] or [_line(r, i) for i, r in enumerate(rows[:3], 1)]
    return f"{text}\n\n**Sources**\n" + "\n".join(sources)


def main() -> None:
    import discord
    from discord import app_commands

    token = os.getenv("DISCORD_BOT_TOKEN")
    if not token:
        sys.exit("DISCORD_BOT_TOKEN is not set")
    guild = discord.Object(int(os.environ["DISCORD_GUILD_ID"])) if os.getenv("DISCORD_GUILD_ID") else None

    client = discord.Client(intents=discord.Intents.default())
    tree = app_commands.CommandTree(client)
    last_ask: dict[int, float] = {}  # shortcut: in-memory cooldown, resets on restart; fine for a small server
    none = discord.AllowedMentions.none()

    async def send_parts(interaction: discord.Interaction, text: str) -> None:
        for part in split_message(text):
            await interaction.followup.send(part, allowed_mentions=none, suppress_embeds=True)

    @tree.command(name="news", description="Latest news for a ticker or topic, e.g. NVDA, gold, chips")
    @app_commands.describe(query="Ticker or topic")
    async def news(interaction: discord.Interaction, query: str):
        await interaction.response.defer()
        with closing(connect()) as conn:
            text = format_news(query, find_articles(conn, query))
        await send_parts(interaction, text)

    @tree.command(name="brief", description="Today's daily briefing")
    async def brief(interaction: discord.Interaction):
        await interaction.response.defer()
        with closing(connect()) as conn:
            text = latest_brief(conn)
        await send_parts(interaction, text)

    @tree.command(name="ask", description="Ask about the news, summarize a link or topic, or leave empty for a recap")
    @app_commands.describe(question="A question, an article link, a ticker/topic, or empty for a news recap")
    async def ask(interaction: discord.Interaction, question: str = ""):
        wait = ASK_COOLDOWN_S - (time.monotonic() - last_ask.get(interaction.user.id, -1e9))
        if wait > 0:
            await interaction.response.send_message(f"Slow down a little: try again in {int(wait)}s.",
                                                    ephemeral=True)
            return
        last_ask[interaction.user.id] = time.monotonic()
        await interaction.response.defer(thinking=True)

        def run() -> str:
            with closing(connect()) as conn:
                return answer(conn, question[:500])

        text = await asyncio.to_thread(run)
        await send_parts(interaction, f"> {question[:300] or 'Latest news recap'}\n{text}")

    @client.event
    async def on_ready():
        if guild:
            tree.copy_global_to(guild=guild)
            await tree.sync(guild=guild)
            tree.clear_commands(guild=None)
            await tree.sync()  # drop any global copies so the server doesn't list each command twice
        else:
            await tree.sync()  # global commands can take up to an hour to appear
        print(f"[bot] ready as {client.user}", flush=True)

    client.run(token, log_handler=None)


if __name__ == "__main__":
    main()
