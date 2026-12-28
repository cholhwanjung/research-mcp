"""테크 블로그 목록/본문 fetch + 파싱 (ADR-030).

소스 레지스트리 (실측 2026-07-13):
- anthropic: RSS 없음 → `/news` HTML 카드 파싱. 2026-10 개편 뒤 제목은 링크 안 <h3>,
  발행일은 링크 밖 같은 카드의 <time>, 카드마다 카테고리 링크가 섞임 (실측 2026-11-02).
  본문은 `<article>` 스코프로 깨끗하게 추출됨.
- claude:    claude.com/resources/articles — 제품 발표·고객 사례·가이드. anthropic.com/news에
  실리지 않는 글이 여기 있다(예: Claude Duet). RSS 없음, sitemap엔 날짜 없음 → 목록 HTML 파싱.
  카드는 링크 하나 안에 날짜 span·<h3> 제목·<p> 요약. 한 쪽이 8~11편(주 3~11편)이라
  `?page=1`~`4`를 차례로 받아 합친다(약 34편, 한도 30편보다 넓게). 쪽 인자는 2026-11엔 누적
  로드였고 2026-12에 쪽별 분할로 바뀌었다 — 합치기는 두 동작 모두에서 같은 목록을 낸다
  (실측 2026-12-14).
- claude-dev: claude.dev 개발자 블로그(엔지니어링 글 — Claude Code 팀 작업 방식·모델 선택·
  멀티 에이전트 등). claude.com 글의 관련 글 카드에만 링크되고 그쪽 목록엔 없다. 공식 RSS
  (`/rss.xml`, 20편·2026-04~, 월 2~5편), 본문은 `<main>` 스코프로 추출 (실측 2026-11-23).
- openai:    공식 RSS. 개별 글 페이지는 403 JS challenge (브라우저 UA로도 차단)
  → `body: False`, RSS description으로만 요약.
- deepmind:  공식 RSS. 글 페이지에 `<article>` 없음 → `<main>` fallback.
- google-research: research.google 공식 RSS. 논문 단위 연구 발표(헬스·지구과학·
  시계열 등). 본문은 `<article>` 스코프로 추출되나 og:description은 없다.

제외된 소스:
- gemini (blog.google/products/gemini/rss/) — 2026-09-03 제외. 실측 20편 중 14편이
  소비자 제품 글(사용법·구독·제휴)이고, 나머지 6편은 deepmind와 동일 원고라
  교차 게시 중복만 남았다. deepmind가 모델 발표를 이미 싣는다.

본문 추출 휴리스틱: script/style 제거 → `<article>` (없으면 `<main>`) 스코프 →
`<p>` 중 80자 이상만 join. 새 의존성 없음 (stdlib re + html + ElementTree).

동시성 규칙: **같은 소스는 순차, 다른 소스는 동시.** 목록·글 페이지 fetch는 소스별 Lock 안에서
실행되므로 호출자가 여러 URL을 한꺼번에 요청해도 한 호스트에는 요청이 하나씩만 나간다(봇 차단·429
회피). 서로 다른 소스는 Lock이 달라 겹쳐 진행된다. 디스크 캐시 hit는 Lock을 기다리지 않는다.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import re
import weakref
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

from core import cache
from core.http import get

LIST_CACHE_TTL = 6 * 3600  # 목록 6시간 — 신규 글 반영과 재실행 부담의 절충
BODY_CACHE_TTL = 30 * 24 * 3600  # 본문 30일 — 게시 후 사실상 불변

SOURCES: dict[str, dict] = {
    "anthropic": {
        "label": "Anthropic",
        "kind": "anthropic_html",
        "url": "https://www.anthropic.com/news",
        "body": True,
        "domains": ("www.anthropic.com", "anthropic.com"),
    },
    "claude": {
        "label": "Claude",
        "kind": "claude_html",
        "url": "https://claude.com/resources/articles",
        "pages": 4,  # ?page=1..4를 합친다
        "body": True,
        "domains": ("claude.com", "www.claude.com"),
    },
    "claude-dev": {
        "label": "Claude Dev",
        "kind": "rss",
        "url": "https://claude.dev/rss.xml",
        "body": True,
        "domains": ("claude.dev", "www.claude.dev"),
    },
    "openai": {
        "label": "OpenAI",
        "kind": "rss",
        "url": "https://openai.com/news/rss.xml",
        "body": False,  # 글 페이지 403 — RSS description만 사용
        "domains": ("openai.com", "www.openai.com"),
    },
    "google-research": {
        "label": "Google Research",
        "kind": "rss",
        "url": "https://research.google/blog/rss/",
        "body": True,
        "domains": ("research.google",),
    },
    "deepmind": {
        "label": "Google DeepMind",
        "kind": "rss",
        "url": "https://deepmind.google/blog/rss.xml",
        "body": True,
        "domains": ("deepmind.google",),
    },
}

_MIN_PARA_LEN = 80
_TAG_RE = re.compile(r"<[^>]+>")


def _strip_tags(text: str) -> str:
    """태그 제거 + entity unescape + 공백 정규화."""
    return re.sub(r"\s+", " ", html_lib.unescape(_TAG_RE.sub(" ", text))).strip()


def _rfc822_to_iso(text: str) -> str:
    """RSS pubDate (RFC 822) → 'YYYY-MM-DD'. 실패 시 빈 문자열."""
    try:
        return parsedate_to_datetime(text.strip()).date().isoformat()
    except (ValueError, TypeError):
        return ""


def parse_rss(xml_text: str, source: str) -> list[dict]:
    """RSS 2.0 → 표준 post dict 리스트. 파싱 불가면 빈 리스트.

    표준 키: source, title, url, summary(태그 스트립), published(ISO date).
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    posts: list[dict] = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        url = (item.findtext("link") or "").strip()
        if not title or not url:
            continue
        posts.append(
            {
                "source": source,
                "title": title,
                "url": url,
                "summary": _strip_tags(item.findtext("description") or ""),
                "published": _rfc822_to_iso(item.findtext("pubDate") or ""),
            }
        )
    return posts


_ANTHROPIC_BASE = "https://www.anthropic.com"
# 글 링크 = <h3> 제목을 품은 /news/ anchor. 카테고리 링크(/news/announcements 등)·이미지 링크엔
# <h3>가 없어 자연히 빠진다. (?:(?!</a>).)*? 로 같은 anchor 안의 <h3>만 잡는다.
_ANTHROPIC_TITLE_RE = re.compile(
    r'<a[^>]+href="(/news/[^"#?]+)"[^>]*>(?:(?!</a>).)*?<h3[^>]*>(.*?)</h3>', re.DOTALL
)
_ANTHROPIC_CARD_OPEN_RE = re.compile(r"<(?:article|li)\b[^>]*>")
_ANTHROPIC_CARD_CLOSE_RE = re.compile(r"</(?:article|li)>")
_ANTHROPIC_TIME_RE = re.compile(r"<time[^>]*>([^<]+)</time>")


def _anthropic_card(html_text: str, start: int, end: int) -> str:
    """제목 링크(start~end)를 감싼 카드 — 직전 <article>/<li>부터 직후 닫는 태그까지."""
    opens = list(_ANTHROPIC_CARD_OPEN_RE.finditer(html_text, 0, start))
    close = _ANTHROPIC_CARD_CLOSE_RE.search(html_text, end)
    return html_text[opens[-1].start() if opens else 0 : close.end() if close else len(html_text)]


def _anthropic_date_to_iso(text: str) -> str:
    """'Oct 12, 2026' → '2026-10-12'. 실패 시 빈 문자열."""
    try:
        return datetime.strptime(text.strip(), "%b %d, %Y").date().isoformat()
    except ValueError:
        return ""


def parse_anthropic_news(html_text: str) -> list[dict]:
    """`/news` HTML의 카드 → post dict. 순서 보존 + href 중복 제거.

    2026-10 개편 후 구조(실측): 제목은 글 링크 안 <h3>, 발행일은 링크 밖 같은 카드의 <time>
    (피처드 <article>에선 링크 앞, 목록 <li data-listing-row>에선 링크 뒤), 요약은 같은 글
    링크 안 <p>. 카드마다 카테고리 링크와 이미지 링크가 섞여 있어 <h3> 링크만 글로 본다.
    """
    posts: list[dict] = []
    seen: set[str] = set()
    for m in _ANTHROPIC_TITLE_RE.finditer(html_text):
        href, h3 = m.groups()
        if href in seen:
            continue
        seen.add(href)
        card = _anthropic_card(html_text, m.start(), m.end())
        tm = _ANTHROPIC_TIME_RE.search(card)
        em = re.search(
            rf'<a[^>]+href="{re.escape(href)}"[^>]*>(?:(?!</a>).)*?<p[^>]*>(.*?)</p>', card, re.DOTALL
        )
        posts.append(
            {
                "source": "anthropic",
                "title": _strip_tags(h3) or href.rsplit("/", 1)[-1],
                "url": _ANTHROPIC_BASE + href,
                "summary": _strip_tags(em.group(1)) if em else "",
                "published": _anthropic_date_to_iso(tm.group(1)) if tm else "",
            }
        )
    return posts


_CLAUDE_BASE = "https://claude.com"
# 글 링크 = <h3> 제목을 품은 /resources/articles/ anchor. 날짜·제목·요약이 모두 anchor 안에 있다.
_CLAUDE_ARTICLE_RE = re.compile(
    r'<a[^>]+href="(/resources/articles/[^"#?]+)"[^>]*>((?:(?!</a>).)*?<h3[^>]*>(.*?)</h3>(?:(?!</a>).)*)</a>',
    re.DOTALL,
)
_CLAUDE_DATE_RE = re.compile(r"[A-Z][a-z]{2} \d{1,2}, \d{4}")


def parse_claude_articles(html_text: str) -> list[dict]:
    """claude.com `/resources/articles` 목록 → post dict. 순서 보존 + href 중복 제거.

    카드 구조(실측 2026-11-13): `<a href="/resources/articles/slug">` 안에 종류·날짜 span
    ('Nov 12, 2026'), <h3> 제목, <p> 요약(없을 수 있음), 태그 span. 상단 피처드 영역이 같은
    글을 한 번 더 싣는다. 날짜는 제목 앞 부분에서만 찾는다(제목 속 날짜 문자열 오인 방지).
    """
    posts: list[dict] = []
    seen: set[str] = set()
    for m in _CLAUDE_ARTICLE_RE.finditer(html_text):
        href, inner, h3 = m.groups()
        if href in seen:
            continue
        seen.add(href)
        dm = _CLAUDE_DATE_RE.search(_strip_tags(inner.split("<h3", 1)[0]))
        # <p> 뒤에 공백/닫힘만 허용 — 아이콘의 <path>를 <p>로 잡지 않게
        pm = re.search(r"<p(?:\s[^>]*)?>(.*?)</p>", inner, re.DOTALL)
        posts.append(
            {
                "source": "claude",
                "title": _strip_tags(h3) or href.rsplit("/", 1)[-1],
                "url": _CLAUDE_BASE + href,
                "summary": _strip_tags(pm.group(1)) if pm else "",
                "published": _anthropic_date_to_iso(dm.group(0)) if dm else "",
            }
        )
    return posts


def extract_body(html_text: str, max_chars: int | None = None) -> str:
    """글 페이지 HTML → 본문 문단 텍스트 (요약 입력용).

    기본은 본문 전체 — 창 단위로 잘라 읽기는 도구 계층이 맡는다 (ADR-081).

    script/style 제거 → <article>, <main> 순으로 스코프를 시도해 **80자 이상 문단이
    하나라도 나오는 첫 스코프**를 채택. 둘 다 없으면 문서 전체. 본문을 못 찾으면 빈 문자열.

    첫 <article>이 본문이 아닐 수 있다 — DeepMind 일부 페이지는 관련 글 카드
    (`<article class="card card-blog …">`, <p> 0개)가 본문보다 앞에 온다 (2026-09-07 실측).
    """
    cleaned = re.sub(
        r"<(script|style)[^>]*>.*?</\1>", "", html_text, flags=re.DOTALL | re.IGNORECASE
    )
    scopes: list[str] = []
    for tag in ("article", "main"):
        m = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", cleaned, flags=re.DOTALL | re.IGNORECASE)
        if m:
            scopes.append(m.group(1))
    if not scopes:
        scopes = [cleaned]
    for scope in scopes:
        paras: list[str] = []
        total = 0
        for p in re.findall(r"<p[^>]*>(.*?)</p>", scope, flags=re.DOTALL | re.IGNORECASE):
            text = _strip_tags(p)
            if len(text) < _MIN_PARA_LEN:
                continue
            paras.append(text)
            total += len(text)
            if max_chars is not None and total >= max_chars:
                break
        if paras:
            body = "\n\n".join(paras)
            return body if max_chars is None else body[:max_chars]
    return ""


def extract_og(html_text: str) -> dict:
    """og:title / og:description 메타. 없으면 빈 문자열."""
    out: dict = {}
    for key in ("title", "description"):
        m = re.search(
            rf'<meta[^>]+property="og:{key}"[^>]+content="([^"]*)"', html_text
        ) or re.search(rf'<meta[^>]+content="([^"]*)"[^>]+property="og:{key}"', html_text)
        out[key] = html_lib.unescape(m.group(1)) if m else ""
    return out


def source_for_url(url: str) -> str | None:
    """URL 도메인 → 소스 slug. 미등록 도메인은 None (read_blog_post 허용 범위 제한)."""
    host = urlparse(url).netloc.lower()
    for slug, cfg in SOURCES.items():
        if host in cfg["domains"]:
            return slug
    return None


# 소스별 직렬화 Lock. asyncio 프리미티브는 처음 대기한 이벤트 루프에 묶이므로 루프마다 따로 만든다
# (CLI의 asyncio.run·테스트는 호출마다 새 루프). 루프가 수거되면 항목도 사라진다.
_source_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


def _source_lock(source: str) -> asyncio.Lock:
    """현재 이벤트 루프의 소스별 Lock — 같은 소스의 네트워크 요청을 한 번에 하나로 묶는다."""
    loop = asyncio.get_running_loop()
    per_loop = _source_locks.get(loop)
    if per_loop is None:
        per_loop = _source_locks[loop] = {}
    lock = per_loop.get(source)
    if lock is None:
        lock = per_loop[source] = asyncio.Lock()
    return lock


async def _fetch_claude_pages(source: str, cfg: dict) -> str:
    """`?page=1..N` 목록을 차례로 받아 이어 붙인 HTML. 쪽마다 겹치는 카드는 파서가 중복 제거한다.

    앞 쪽들에 없던 글이 하나도 없는 쪽이 나오면 실패 — 쪽 인자가 무시되면 목록이 한 쪽으로
    줄어 그 밖의 글이 조용히 누락되기 때문이다.
    """
    parts: list[str] = []
    urls: set[str] = set()
    for n in range(1, cfg["pages"] + 1):
        text = await get(f"{cfg['url']}?page={n}")
        new = {p["url"] for p in parse_claude_articles(text)} - urls
        if not new:
            raise RuntimeError(f"{source} 목록 {n}쪽에 새 글이 없음 — 쪽 인자 동작이 바뀌었을 수 있음")
        urls |= new
        parts.append(text)
    return "\n".join(parts)


async def fetch_posts(source: str) -> list[dict]:
    """소스의 목록 endpoint를 fetch(디스크 캐시 경유) 후 표준 post 리스트로 파싱."""
    cfg = SOURCES[source]

    async def _do():
        async with _source_lock(source):
            if "pages" in cfg:
                return await _fetch_claude_pages(source, cfg)
            return await get(cfg["url"])

    text = await cache.get_or_fetch(f"tech_blogs:list:{source}", _do, ttl=LIST_CACHE_TTL)
    if not isinstance(text, str):
        return []
    if cfg["kind"] == "rss":
        return parse_rss(text, source=source)
    if cfg["kind"] == "claude_html":
        return parse_claude_articles(text)
    return parse_anthropic_news(text)


async def fetch_post_page(url: str) -> str:
    """글 페이지 HTML fetch (디스크 캐시 경유). 본문은 불변이라 TTL 30일.

    같은 소스의 페이지 요청은 소스 Lock으로 순차 실행 — 여러 URL을 동시에 요청해도 호스트당 하나씩.
    """
    source = source_for_url(url) or urlparse(url).netloc.lower()

    async def _do():
        async with _source_lock(source):
            return await get(url)

    html_text = await cache.get_or_fetch(f"tech_blogs:page:{url}", _do, ttl=BODY_CACHE_TTL)
    return html_text if isinstance(html_text, str) else ""
