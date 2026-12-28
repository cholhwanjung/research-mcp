"""MCP tools: get_tech_blog_posts / read_blog_post / mark_blog_posts_seen (ADR-030, ADR-070).

`tech-blog-digest` 스킬의 입력. seen 상태는 조회(get)와 분리 — 요약을 vault에
저장한 뒤 mark_blog_posts_seen으로 확정해야 다음 실행에서 제외된다.
조회 범위는 소스별 마지막 seen 발행일 이후 — 옛 미요약 글(백로그)은 받지 않는다.

소스별 목록 fetch는 서로 독립이라 `asyncio.gather`로 동시에 보낸다 — 총 대기 시간이
소스 지연의 합이 아니라 최대값이 된다. 한 소스의 실패는 그 소스의 한 줄로만 남고
나머지 결과는 그대로 나온다(순차일 때와 같은 격리).
"""

from __future__ import annotations

import asyncio

from sources import tech_blogs
from wiki.blog_state import mark_seen as _mark_seen, seen_urls as _seen_urls

# read_blog_post가 한 번에 돌려주는 본문 분량(문자). 나머지는 offset으로 이어 읽는다 (ADR-081).
_BODY_WINDOW = 12000


async def _collect(slug: str) -> tuple[list[dict], Exception | None]:
    """소스 하나의 목록 수집. 실패는 예외 객체로 돌려줘 다른 소스의 수집을 막지 않는다."""
    try:
        return await tech_blogs.fetch_posts(slug), None
    except Exception as e:
        return [], e


async def get_tech_blog_posts(limit_per_source: int = 30) -> str:
    """테크 블로그(Anthropic·Claude·Claude Dev·OpenAI·Google DeepMind·Google Research)의 미요약 신규
    포스트를 소스별 최신순 최대 N개 반환합니다.

    소스마다 mark_blog_posts_seen으로 처리한 포스트 중 가장 최근 발행일 이후
    (같은 날짜 포함) 글만 나옵니다 — 그보다 옛날의 미요약 글은 한도가 남아도
    받지 않습니다. 피드에 처리한 글이 없으면(첫 실행) 최신순 N개.
    조회만으로 seen 상태는 바뀌지 않습니다.

    Args:
        limit_per_source: 소스당 최대 포스트 수 (기본 30). 넘친 글은 다음 실행에서도 제외.
    """
    seen = _seen_urls()
    lines = [f"🗞️ Tech Blog 신규 포스트 (소스별 최대 {limit_per_source})"]
    slugs = list(tech_blogs.SOURCES)
    results = await asyncio.gather(*(_collect(slug) for slug in slugs))
    for slug, (posts, error) in zip(slugs, results):  # gather는 입력 순서를 보존 — 출력 순서 유지
        cfg = tech_blogs.SOURCES[slug]
        if error is not None:
            lines.append(f"\n⚠️ {slug} 수집 실패: {error}")
            continue
        # 발행일은 날짜 단위라 마지막 seen과 같은 날 올라온 글도 남긴다 (>=).
        cutoff = max((p.get("published") or "" for p in posts if p["url"] in seen), default="")
        fresh = [p for p in posts if p["url"] not in seen and (p.get("published") or "") >= cutoff]
        fresh.sort(key=lambda p: p.get("published") or "", reverse=True)
        picked = fresh[:limit_per_source]
        mode = "본문 요약" if cfg["body"] else "RSS 요약 — 본문 차단"
        lines.append(
            f"\n[{slug}] {cfg['label']} — 신규 {len(fresh)}건 중 {len(picked)}건 ({mode})"
        )
        if not picked:
            lines.append("  (신규 없음)")
        for i, p in enumerate(picked, 1):
            pub = f" ({p['published']})" if p.get("published") else ""
            lines.append(f"  [{i}] {p['title']}{pub}\n      {p['url']}")
            if p.get("summary"):
                lines.append(f"      RSS 요약: {p['summary'][:200]}")
    lines.append(
        "\n→ 본문 요약 소스는 read_blog_post(url)로 본문 조회."
        " 요약 저장 완료 후 mark_blog_posts_seen(urls)로 확정."
    )
    return "\n".join(lines)


def _window_end(body: str, offset: int) -> tuple[int, int | None]:
    """offset에서 시작하는 창의 끝 위치와 다음 offset(남은 본문이 없으면 None).

    창은 `_BODY_WINDOW`자 안의 마지막 문단 경계에서 끊는다. 한 문단이 창보다 길면 문단 중간에서 끊는다.
    """
    end = offset + _BODY_WINDOW
    if end >= len(body):
        return len(body), None
    cut = body.rfind("\n\n", offset, end)
    if cut > offset:
        return cut, cut + 2
    return end, end


async def read_blog_post(url: str, offset: int = 0) -> str:
    """등록된 테크 블로그 글의 본문 텍스트를 반환합니다 (몇 문단 요약의 입력).

    긴 글은 한 번에 약 12,000자씩 문단 경계에서 끊어 돌려주고, 남은 분량이 있으면
    출력 끝에 이어 읽을 offset을 안내합니다.

    Args:
        url: get_tech_blog_posts 결과의 포스트 URL.
        offset: 본문에서 읽기 시작할 문자 위치. 직전 출력이 안내한 값을 그대로 넘깁니다.
    """
    source = tech_blogs.source_for_url(url)
    if source is None:
        return f"❌ 등록된 테크 블로그 도메인이 아닙니다: {url}"
    cfg = tech_blogs.SOURCES[source]
    if not cfg["body"]:
        return (
            f"❌ {cfg['label']}은 글 페이지가 봇 차단(403)이라 본문을 읽을 수 없습니다.\n"
            "   get_tech_blog_posts의 RSS 요약(description)으로 요약하세요."
        )
    try:
        html_text = await tech_blogs.fetch_post_page(url)
    except Exception as e:
        return f"❌ 페이지 fetch 오류: {e}"
    body = tech_blogs.extract_body(html_text)
    if not body:
        return f"❌ 본문 추출 실패 (페이지 레이아웃 변경 가능성): {url}"
    total = len(body)
    if not 0 <= offset < total:
        return f"❌ offset={offset}이 본문 범위(0~{total - 1}) 밖입니다: {url}"
    end, next_offset = _window_end(body, offset)
    og = tech_blogs.extract_og(html_text)
    title = og.get("title") or url
    head = f"📰 {title}\n🔗 {url}\n"
    if offset == 0 and og.get("description"):
        head += f"한 줄 소개: {og['description']}\n"
    if offset or next_offset is not None:
        head += f"본문 범위: {offset}~{end} / 전체 {total}자\n"
    out = head + "\n" + body[offset:end]
    if next_offset is not None:
        out += (
            f"\n\n⏭ 본문이 더 있습니다 (남은 {total - next_offset}자) — "
            f'read_blog_post(url, offset={next_offset})로 이어 읽으세요.'
        )
    return out


def mark_blog_posts_seen(urls: list[str]) -> str:
    """요약을 마친 포스트 URL을 seen으로 기록합니다 — 다음 get_tech_blog_posts에서 제외.

    digest 노트 저장이 성공한 뒤에만 호출하세요 (실패 시 호출하면 포스트 유실).

    Args:
        urls: 처리 완료한 포스트 URL 리스트.
    """
    added = _mark_seen(urls)
    return f"✅ seen 기록: 신규 {added}건 (누적 {len(_seen_urls())}건)"


def register(mcp) -> None:
    mcp.tool()(get_tech_blog_posts)
    mcp.tool()(read_blog_post)
    mcp.tool()(mark_blog_posts_seen)
