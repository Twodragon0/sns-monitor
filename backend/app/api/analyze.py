"""
URL analysis API routes.
POST /api/analyze/url - Analyze content from any supported platform URL
GET  /api/platforms   - List supported platforms
"""

import logging
import threading
from flask import request, jsonify, session

from . import analyze_bp, csrf_protect
from .. import limiter
from ..config import Config

logger = logging.getLogger(__name__)

# The dashboard stops waiting for /api/analyze/summarize after 60 seconds.
# These two limits leave 10 seconds for the local summary and the response.
_ANALYSIS_SERVICE_SECONDS = 20
_LLM_SUMMARY_SECONDS = 30


# A call that passes its limit is left to end on its own, which a service that
# keeps sending a little can delay for a long time. Each service gets as many
# open calls as a gunicorn worker has request threads (docker/Dockerfile.api);
# past that the step is skipped instead of adding another thread.
_MAX_OPEN_CALLS = 4
_analysis_service_slots = threading.BoundedSemaphore(_MAX_OPEN_CALLS)
_llm_summary_slots = threading.BoundedSemaphore(_MAX_OPEN_CALLS)
# Summaries allowed to wait on those services at once, per gunicorn worker:
# one fewer than its request threads.
_summary_turns = threading.BoundedSemaphore(_MAX_OPEN_CALLS - 1)


def _run_with_deadline(fn, seconds, slots):
    """Return fn(), or raise TimeoutError once `seconds` have passed.

    A network timeout only limits the wait for the next bytes, so a server
    that keeps sending a little can hold a call open far longer. After the
    deadline the call is left to finish in a daemon thread, and it keeps its
    slot until then. Raises RuntimeError without calling fn when no slot is free.
    """
    outcome = {}
    release_lock = threading.Lock()

    def _release_slot():
        # The worker and a failed start can both get here; release only once.
        with release_lock:
            if not outcome.get("released"):
                outcome["released"] = True
                slots.release()

    def _target():
        try:
            outcome["value"] = fn()
        except Exception as e:  # handed back to the caller below
            outcome["error"] = e
        finally:
            _release_slot()

    worker = threading.Thread(target=_target, daemon=True)
    if not slots.acquire(blocking=False):
        raise RuntimeError("earlier calls are still open")
    try:
        worker.start()
    except BaseException:
        _release_slot()
        raise
    worker.join(seconds)
    if worker.is_alive():
        raise TimeoutError(f"no result after {seconds} seconds")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


# Lazy-loaded platform analyzer (thread-safe initialization)
_platform_analyzer = None
_analyzer_lock = threading.Lock()


def _get_analyzer():
    global _platform_analyzer
    if _platform_analyzer is None:
        with _analyzer_lock:
            if _platform_analyzer is None:
                from ..services.platform_analyzer import PlatformAnalyzer

                _platform_analyzer = PlatformAnalyzer(data_dir=Config.LOCAL_DATA_DIR)
    return _platform_analyzer


# Max URL length to prevent abuse and oversized payloads
MAX_ANALYZE_URL_LENGTH = 2048


@analyze_bp.route("/api/analyze/url", methods=["POST"])
@limiter.limit("30 per minute")
@csrf_protect
def analyze_url():
    """URL 콘텐츠 분석
    지원 플랫폼(YouTube, DCInside, Reddit, Telegram, Kakao, 네이버 카페)의 URL을 분석합니다.
    ---
    tags:
      - 분석
    parameters:
      - name: body
        in: body
        required: true
        schema:
          type: object
          required:
            - url
          properties:
            url:
              type: string
              description: 분석할 플랫폼 URL
              example: "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
            options:
              type: object
              description: 분석 옵션 (선택 사항)
    responses:
      200:
        description: 분석 결과
        schema:
          type: object
          properties:
            platform:
              type: string
            title:
              type: string
            analysis:
              type: object
      400:
        description: 잘못된 요청 (URL 누락 또는 형식 오류)
      500:
        description: 서버 내부 오류
    """
    data = request.get_json(silent=True)
    if not data or "url" not in data:
        return jsonify(
            {"error": "URL is required", "usage": {"url": "https://..."}}
        ), 400

    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "URL is required"}), 400
    if len(url) > MAX_ANALYZE_URL_LENGTH:
        return jsonify(
            {"error": f"URL too long (max {MAX_ANALYZE_URL_LENGTH} characters)"}
        ), 400
    if not url.startswith(("http://", "https://")):
        return jsonify({"error": "Invalid URL format"}), 400

    options = data.get("options") or {}

    try:
        result = _get_analyzer().analyze(url, options=options)
        return jsonify(result)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        logger.error("Analysis error for %s: %s", url, e, exc_info=True)
        return jsonify({"error": "Internal server error"}), 500


@analyze_bp.route("/api/analyze/summarize", methods=["POST"])
@limiter.limit("10 per minute")
@csrf_protect
def summarize_analysis():
    """분석 결과 AI 요약
    분석 결과를 AI(MiroFish, LLM 또는 로컬 폴백)를 사용하여 한국어로 요약합니다.
    ---
    tags:
      - 분석
    parameters:
      - name: body
        in: body
        required: true
        schema:
          type: object
          required:
            - result
          properties:
            result:
              type: object
              description: /api/analyze/url 에서 반환된 분석 결과 객체
    responses:
      200:
        description: 요약 결과
        schema:
          type: object
          properties:
            summary:
              type: string
              description: 한국어 요약 텍스트
            source:
              type: string
              description: 요약 생성 출처 (mirofish / llm / local)
      400:
        description: 분석 결과 누락
      500:
        description: 서버 내부 오류
    """
    data = request.get_json(silent=True)
    if not data or "result" not in data:
        return jsonify({"error": "Analysis result is required"}), 400

    result = data["result"]

    # Build document text from analysis result
    lines = []
    platform = result.get("platform", "unknown")
    title = result.get(
        "title",
        result.get(
            "gallery_id", result.get("subreddit", result.get("username", "Unknown"))
        ),
    )
    lines.append(f"# {platform.upper()} Analysis: {title}")
    lines.append(f"Analyzed at: {result.get('analyzed_at', 'N/A')}")
    lines.append("")

    if result.get("description"):
        lines.append(f"## Description")
        lines.append(result["description"])
        lines.append("")

    # Stats
    stat_keys = [
        "view_count",
        "like_count",
        "comment_count",
        "subscriber_count",
        "follower_count",
        "tweet_count",
        "total_posts",
        "score",
    ]
    stats = {k: result[k] for k in stat_keys if result.get(k) is not None}
    if stats:
        lines.append("## Stats")
        for k, v in stats.items():
            lines.append(f"- {k}: {v}")
        lines.append("")

    # Naver Cafe fetch status (수집 제한 시 요약 문서에 포함)
    fetch_status = result.get("fetch_status")
    fetch_reason = result.get("fetch_reason", "")
    if fetch_status and fetch_status != "ok":
        lines.append("## 수집 상태")
        lines.append(f"- fetch_status: {fetch_status}")
        if fetch_reason:
            lines.append(f"- fetch_reason: {fetch_reason}")
        lines.append("")

    # Single post body (네이버 카페 단일글 본문 등)
    if result.get("content"):
        lines.append("## 본문")
        lines.append((result["content"] or "")[:3000])
        lines.append("")

    # Posts/Comments content
    items = result.get("comments", result.get("posts", result.get("recent_videos", [])))
    if items:
        item_type = "Comments" if "comments" in result else "Posts"
        lines.append(f"## {item_type} ({len(items)} items)")
        for i, item in enumerate(items[:30]):
            text = item.get("text", item.get("title", item.get("selftext", "")))
            if text:
                lines.append(f"{i + 1}. {text[:200]}")
        lines.append("")

    # Sentiment analysis
    analysis = result.get("analysis")
    if analysis:
        lines.append("## Sentiment Analysis")
        lines.append(f"- Overall: {analysis.get('overall', 'N/A')}")
        sentiment = analysis.get("sentiment", {})
        lines.append(
            f"- Positive: {sentiment.get('positive', 0)}, Neutral: {sentiment.get('neutral', 0)}, Negative: {sentiment.get('negative', 0)}"
        )
        top_kw = analysis.get("top_keywords", [])[:10]
        if top_kw:
            kw_str = ", ".join(f"{kw['word']}({kw['count']})" for kw in top_kw)
            lines.append(f"- Top keywords: {kw_str}")

    document = "\n".join(lines)

    def _external_summary():
        """Response from the analysis service or the LLM, or None."""
        # Try AI analysis service first, then LLM, then local fallback
        # 1) AI analysis service
        mirofish_endpoint = Config.MIROFISH_ENDPOINT
        try:
            import requests as req

            def _ask_analysis_service():
                return req.post(
                    f"{mirofish_endpoint}/api/report/generate",
                    json={
                        "documents": [{"content": document, "title": title}],
                        "prompt": f"Analyze and summarize this {platform} content in Korean. "
                        "Include: 1) Overall summary 2) Key topics/themes "
                        "3) Sentiment overview 4) Notable findings",
                        "format": "markdown",
                    },
                    timeout=(3, _ANALYSIS_SERVICE_SECONDS),
                    verify=Config.MIROFISH_SSL_VERIFY,
                )

            resp = _run_with_deadline(
                _ask_analysis_service, _ANALYSIS_SERVICE_SECONDS, _analysis_service_slots
            )
            if resp.ok:
                try:
                    report = resp.json()
                except (ValueError, Exception):
                    logger.warning("MiroFish returned non-JSON for summarize: %s", resp.text[:200])
                    report = {}
                return jsonify(
                    {
                        "summary": report.get(
                            "report", report.get("content", report.get("result", ""))
                        ),
                        "source": "mirofish",
                    }
                )
            else:
                logger.warning("AI analysis service returned %s: %s", resp.status_code, resp.text[:200])
        except Exception as e:
            logger.warning("AI analysis summarization failed: %s", e)

        # 2) Local LLM (Claude / ChatGPT via API key or OAuth token)
        try:
            from ..services.llm_analyzer import summarize_with_llm

            def _str_or_none(val):
                """Return val only if it is a non-empty string, else None."""
                return val if isinstance(val, str) and val.strip() else None

            llm_kwargs = {
                'oauth_token': _str_or_none(session.get('access_token')),
                'token_provider': _str_or_none(session.get('token_provider')),
                'session_api_key': _str_or_none(session.get('session_api_key')),
                'session_api_provider': _str_or_none(session.get('session_api_provider')),
            }
            llm_result = _run_with_deadline(
                lambda: summarize_with_llm(document, **llm_kwargs),
                _LLM_SUMMARY_SECONDS,
                _llm_summary_slots,
            )
            if llm_result and llm_result.get("summary"):
                return jsonify(llm_result)
        except Exception as e:
            logger.warning("LLM summarization failed: %s", e)
        return None

    # A summary can hold its request thread for 50 seconds. One thread per
    # worker stays free for everything else, health checks included; a summary
    # that finds no turn gets the local one at once.
    summary = None
    if _summary_turns.acquire(blocking=False):
        try:
            summary = _external_summary()
        finally:
            _summary_turns.release()
    else:
        logger.warning("Summaries in progress use every turn; returning the local summary")
    if summary is not None:
        return summary

    # Fallback: generate a readable plain-text summary in Korean (no markdown)
    def _fmt_num(v):
        if v is None:
            return "0"
        try:
            n = int(v)
            return f"{n:,}" if n >= 0 else str(n)
        except (TypeError, ValueError):
            return str(v)

    _stat_labels = {
        "view_count": "조회수",
        "like_count": "좋아요",
        "comment_count": "댓글 수",
        "subscriber_count": "구독자",
        "follower_count": "팔로워",
        "tweet_count": "트윗 수",
        "total_posts": "총 게시글",
        "score": "점수",
    }
    _platform_names = {
        "youtube": "YouTube",
        "dcinside": "DCInside",
        "naver_cafe": "네이버 카페",
        "reddit": "Reddit",
        "telegram": "Telegram",
        "kakao": "Kakao",
        "twitter": "X (Twitter)",
        "instagram": "Instagram",
        "facebook": "Facebook",
        "threads": "Threads",
    }
    platform_display = _platform_names.get(platform, platform.upper())

    summary_lines = [f"{title} 분석 요약"]
    summary_lines.append("")
    summary_lines.append(f"플랫폼: {platform_display}")

    if stats:
        stat_parts = []
        for k, v in stats.items():
            label = _stat_labels.get(k, k)
            stat_parts.append(f"{label} {_fmt_num(v)}")
        summary_lines.append("주요 지표: " + ", ".join(stat_parts))

    if analysis:
        overall = analysis.get("overall", "neutral")
        overall_kr = {
            "positive": "긍정적",
            "neutral": "중립적",
            "negative": "부정적",
        }.get(overall, overall)
        summary_lines.append(f"전체 감성: {overall_kr}")
        total = analysis.get("total", 0)
        sentiment = analysis.get("sentiment", {}) or {}
        if total and total > 0:
            pos = sentiment.get("positive", 0) or 0
            neg = sentiment.get("negative", 0) or 0
            summary_lines.append(
                f"감성 분포: 총 {_fmt_num(total)}건 중 긍정 {_fmt_num(pos)}건, 부정 {_fmt_num(neg)}건"
            )
        top_kw = (analysis.get("top_keywords") or [])[:8]
        if top_kw:
            kw_str = ", ".join(kw.get("word", "") for kw in top_kw if kw.get("word"))
            if kw_str:
                summary_lines.append(f"주요 키워드: {kw_str}")

    if items:
        summary_lines.append(f"수집된 콘텐츠: {_fmt_num(len(items))}건")

    if fetch_status and fetch_status != "ok":
        summary_lines.append("")
        summary_lines.append("⚠ 수집 상태: 콘텐츠가 정상 수집되지 않았습니다.")
        if platform == "naver_cafe":
            summary_lines.append(
                "네이버 카페는 로그인·제한 정책으로 수집이 막힐 수 있습니다. "
                ".env에 NAVER_CAFE_COOKIE(로그인 쿠키)를 설정하면 수집 가능성이 높아집니다. "
                "필요 시 NAVER_CAFE_PROXY_URL도 설정하세요."
            )
        if fetch_reason:
            summary_lines.append(f"원인: {fetch_reason}")
    elif not items and result.get("content"):
        summary_lines.append("수집된 본문이 요약에 반영되었습니다.")

    return jsonify(
        {
            "summary": "\n".join(summary_lines),
            "source": "local",
        }
    )


@analyze_bp.route("/api/platforms", methods=["GET"])
def list_platforms():
    """지원 플랫폼 목록 조회
    분석 가능한 플랫폼 목록과 예시 URL, API 사용량을 반환합니다.
    ---
    tags:
      - 분석
    responses:
      200:
        description: 지원 플랫폼 목록
        schema:
          type: object
          properties:
            platforms:
              type: array
              items:
                type: object
                properties:
                  name:
                    type: string
                  example_url:
                    type: string
            api_usage:
              type: object
    """
    analyzer = _get_analyzer()
    return jsonify({
        "platforms": analyzer.list_platforms(),
        "api_usage": analyzer.get_api_usage(),
    })
