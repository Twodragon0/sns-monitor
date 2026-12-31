"""
YouTube API v3 최적화 모듈
- Redis 캐싱으로 중복 요청 방지
- 배치 처리로 API 호출 최소화
- Search API 사용 최소화 (하루 100회 별도 한도 → Channels/Videos API는 하루 10,000 단위)
- Exponential backoff with jitter
- 쿼터 관리 및 우선순위 설정
"""

import json
import logging
import os
import time
import random
import hashlib
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from googleapiclient.errors import HttpError

logger = logging.getLogger(__name__)

# Redis 클라이언트 (선택적)
try:
    import redis
    REDIS_HOST = os.environ.get('REDIS_HOST', 'localhost')
    REDIS_PORT = int(os.environ.get('REDIS_PORT', '6379'))
    REDIS_PASSWORD = os.environ.get('REDIS_PASSWORD', None)
    redis_client = redis.Redis(
        host=REDIS_HOST,
        port=REDIS_PORT,
        password=REDIS_PASSWORD,
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=2
    )
    # Redis 연결 테스트
    redis_client.ping()
    REDIS_AVAILABLE = True
    logger.info("Redis cache enabled")
except Exception as e:
    logger.warning("Redis not available, caching disabled: %s", e)
    redis_client = None
    REDIS_AVAILABLE = False

# API 호출 통계
api_stats = {
    'search': {'calls': 0, 'quota': 0, 'errors': 0, 'cache_hits': 0},
    'videos': {'calls': 0, 'quota': 0, 'errors': 0, 'cache_hits': 0},
    'channels': {'calls': 0, 'quota': 0, 'errors': 0, 'cache_hits': 0},
    'commentThreads': {'calls': 0, 'quota': 0, 'errors': 0, 'cache_hits': 0},
    'playlistItems': {'calls': 0, 'quota': 0, 'errors': 0, 'cache_hits': 0}
}

# 쿼터 코스트 (https://developers.google.com/youtube/v3/determine_quota_cost)
# search는 하루 100회의 별도 한도를 쓰고, 나머지는 합산해 하루 10,000 단위를 쓴다.
QUOTA_COSTS = {
    'search': 1,
    'videos': 1,
    'channels': 1,
    'commentThreads': 1,
    'playlistItems': 1
}

# 하루 사용량은 백엔드(backend/app/services/rate_limiter.py)와 같은 Redis 키에 합산한다.
# 두 곳이 같은 API 키의 한도를 나눠 쓴다. YouTube 한도는 태평양 시간 자정에 초기화된다.
DAILY_COUNT_KEY = "sns:{service}:count:{day}"
DAILY_COUNT_TTL = 90000  # 25시간
_unsent_usage = {}  # Redis 오류로 더하지 못한 사용량 (날짜가 든 키별). 같은 날 다음 성공 때 함께 더한다.
PACIFIC = ZoneInfo("America/Los_Angeles")

# 캐시 TTL (초)
CACHE_TTL = {
    'search': 3600,  # 1시간
    'videos': 1800,  # 30분
    'channels': 7200,  # 2시간
    'commentThreads': 600,  # 10분 (댓글은 자주 변경될 수 있음)
    'playlistItems': 1800  # 30분
}

def get_cache_key(api_name, params):
    """캐시 키 생성 (보안 강화: SHA-256 사용)"""
    # 파라미터를 정렬하여 일관된 키 생성
    sorted_params = json.dumps(params, sort_keys=True)
    hash_value = hashlib.sha256(sorted_params.encode()).hexdigest()
    return f"youtube_api:{api_name}:{hash_value}"

def get_from_cache(api_name, params):
    """캐시에서 데이터 가져오기"""
    if not REDIS_AVAILABLE:
        return None

    try:
        cache_key = get_cache_key(api_name, params)
        cached_data = redis_client.get(cache_key)

        if cached_data:
            api_stats[api_name]['cache_hits'] += 1
            logger.debug("Cache hit for %s (saved %d quota)", api_name, QUOTA_COSTS.get(api_name, 1))
            return json.loads(cached_data)

        return None
    except Exception as e:
        logger.warning("Cache read error: %s", e)
        return None

def save_to_cache(api_name, params, data, ttl=None):
    """캐시에 데이터 저장 (ttl을 생략하면 CACHE_TTL 사용)"""
    if not REDIS_AVAILABLE:
        return

    try:
        cache_key = get_cache_key(api_name, params)
        if ttl is None:
            ttl = CACHE_TTL.get(api_name, 1800)
        redis_client.setex(
            cache_key,
            ttl,
            json.dumps(data, ensure_ascii=False)
        )
    except Exception as e:
        logger.warning("Cache write error: %s", e)

def _int_env(name, default):
    """정수 환경 변수. 비었거나 숫자가 아니면 기본값 (성공한 호출이 재시도되지 않도록 예외를 내지 않음)"""
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default

def get_quota_used():
    """(search 호출 수, 나머지 API가 쓴 단위 합계)를 반환"""
    other = sum(s['quota'] for name, s in api_stats.items() if name != 'search')
    return api_stats['search']['quota'], other

def _add_daily_usage(api_name, cost):
    """백엔드와 함께 쓰는 하루 사용량에 더하고 합계를 반환. Redis를 쓸 수 없으면 None"""
    if not REDIS_AVAILABLE:
        return None

    service = 'youtube_search' if api_name == 'search' else 'youtube'
    key = DAILY_COUNT_KEY.format(service=service, day=datetime.now(PACIFIC).strftime('%Y-%m-%d'))
    cost += _unsent_usage.pop(key, 0)
    try:
        pipe = redis_client.pipeline()
        pipe.incrby(key, cost)
        pipe.expire(key, DAILY_COUNT_TTL)
        return int(pipe.execute()[0])
    except Exception as e:
        _unsent_usage[key] = cost
        logger.warning("Daily quota count failed, using this run's count: %s", e)
        return None

def record_api_call(api_name):
    """
    요청을 통계와 하루 사용량에 더하고, 해당 한도의 경고 기준에 이르면 경고

    실패한 요청도 한도를 쓰므로 요청을 보내기 직전에 호출한다.
    """
    cost = QUOTA_COSTS.get(api_name, 1)
    api_stats[api_name]['calls'] += 1
    api_stats[api_name]['quota'] += cost

    search_used, other_used = get_quota_used()
    daily_used = _add_daily_usage(api_name, cost)
    if api_name == 'search':
        used = search_used
        limit = _int_env('YOUTUBE_SEARCH_DAILY_LIMIT', 100)
        threshold = _int_env('YOUTUBE_SEARCH_WARN_THRESHOLD', 80)
    else:
        used = other_used
        limit = _int_env('YOUTUBE_DAILY_QUOTA_LIMIT', 10000)
        threshold = _int_env('YOUTUBE_QUOTA_WARN_THRESHOLD', 8000)
    if daily_used is not None:
        used = daily_used
    if used >= threshold:
        logger.warning(
            "Approaching daily %s quota limit: %d / %d used. Last call: api=%s",
            'search' if api_name == 'search' else 'unit', used, limit, api_name,
        )

def execute_with_retry_and_cache(api_call, api_name, params, max_retries=3, backoff_base=2.0):
    """
    캐시를 확인하고 API 호출을 재시도 로직과 함께 실행

    Args:
        api_call: 실행할 API 호출 함수 (callable)
        api_name: API 이름 (search, videos, channels 등)
        params: API 파라미터 (캐싱용)
        max_retries: 최대 재시도 횟수
        backoff_base: 지수 백오프 베이스

    Returns:
        API 응답 결과
    """
    # 1. 캐시 확인
    cached_result = get_from_cache(api_name, params)
    if cached_result:
        return cached_result

    # 2. API 호출
    last_exception = None

    for attempt in range(max_retries + 1):
        try:
            # Jitter 추가: 랜덤 지연으로 동시 요청 분산
            if attempt > 0:
                delay = (backoff_base ** attempt) + random.uniform(0, 1)
                logger.debug("Retrying %s after %.2fs (attempt %d/%d)", api_name, delay, attempt + 1, max_retries + 1)
                time.sleep(delay)
            elif attempt == 0:
                # 첫 요청 전 기본 딜레이 + jitter
                base_delay = float(os.environ.get('API_REQUEST_DELAY', '0.5'))
                jitter = random.uniform(0, 0.2)
                time.sleep(base_delay + jitter)

            # 통계 업데이트 (실패해도 한도를 쓰므로 호출 전에 기록)
            record_api_call(api_name)

            # API 호출 실행
            result = api_call()

            # 캐시에 저장
            save_to_cache(api_name, params, result)

            return result

        except HttpError as e:
            last_exception = e
            api_stats[api_name]['errors'] += 1

            error_code = e.resp.status if hasattr(e, 'resp') else None
            error_reason = None
            quota_cost = QUOTA_COSTS.get(api_name, 1)

            try:
                error_data = json.loads(e.content.decode('utf-8'))
                error_reason = error_data.get('error', {}).get('errors', [{}])[0].get('reason', '')
            except Exception:
                pass

            # 403 Forbidden — distinguish quota exhaustion from access denial
            if error_code == 403:
                if error_reason in ['quotaExceeded', 'dailyLimitExceeded']:
                    logger.warning(
                        "YouTube API daily quota exceeded (reason=%s, api=%s, quota_cost=%d). "
                        "Further calls will fail until quota resets at midnight PT.",
                        error_reason, api_name, quota_cost,
                    )
                    if attempt < max_retries:
                        # 할당량 초과 시 더 긴 대기 + jitter
                        wait_time = (backoff_base ** (attempt + 2)) * 10 + random.uniform(0, 5)
                        logger.debug("Waiting %.0f seconds before retry...", wait_time)
                        time.sleep(wait_time)
                        continue
                    else:
                        raise Exception(f"YouTube API quota exceeded after {max_retries + 1} attempts")
                elif error_reason == 'commentsDisabled':
                    logger.info("Comments disabled for this video/channel (api=%s)", api_name)
                    return None
                elif error_reason in ['forbidden', 'accessNotConfigured', 'keyInvalid']:
                    # Permanent access denial — no point retrying
                    logger.error(
                        "403 Access denied (reason=%s, api=%s). "
                        "Check API key permissions and enabled APIs.",
                        error_reason, api_name,
                    )
                    raise
                else:
                    logger.error(
                        "403 Forbidden (reason=%s, api=%s, quota_cost=%d)",
                        error_reason or 'unknown', api_name, quota_cost,
                    )
                    if attempt < max_retries:
                        continue
                    else:
                        raise

            # 429 Too Many Requests
            elif error_code == 429:
                logger.warning(
                    "Rate limit exceeded (429, api=%s, quota_cost=%d). Attempt %d/%d",
                    api_name, quota_cost, attempt + 1, max_retries + 1,
                )
                if attempt < max_retries:
                    # Rate limit 초과 시 더 긴 대기 + jitter
                    wait_time = (backoff_base ** (attempt + 1)) * 5 + random.uniform(0, 3)
                    logger.debug("Waiting %.0f seconds before retry...", wait_time)
                    time.sleep(wait_time)
                    continue
                else:
                    raise Exception(f"Rate limit exceeded after {max_retries + 1} attempts")

            # 400 Bad Request (재시도 불필요)
            elif error_code == 400:
                logger.error(
                    "400 Bad Request (reason=%s, api=%s, quota_cost=%d)",
                    error_reason or 'invalid_request', api_name, quota_cost,
                )
                raise

            # 404 Not Found (재시도 불필요)
            elif error_code == 404:
                logger.warning("404 Not Found (api=%s): resource does not exist", api_name)
                return None

            # 기타 오류: 재시도
            else:
                logger.error(
                    "YouTube API error %s (api=%s, quota_cost=%d): %s",
                    error_code, api_name, quota_cost, e,
                )
                if attempt < max_retries:
                    continue
                else:
                    raise

        except Exception as e:
            last_exception = e
            api_stats[api_name]['errors'] += 1
            logger.error("Unexpected error in %s: %s", api_name, e)
            if attempt < max_retries:
                continue
            else:
                raise

    # 모든 재시도 실패
    if last_exception:
        raise last_exception
    raise Exception(f"{api_name} API call failed after all retries")

def get_videos_batch(youtube, video_ids, max_batch_size=50):
    """
    배치로 여러 비디오 정보 가져오기 (quota 효율적)

    Args:
        youtube: YouTube API 클라이언트
        video_ids: 비디오 ID 리스트
        max_batch_size: 배치 크기 (최대 50)

    Returns:
        비디오 정보 리스트
    """
    all_videos = []

    # 비디오 ID를 배치로 나누기
    for i in range(0, len(video_ids), max_batch_size):
        batch = video_ids[i:i + max_batch_size]
        batch_ids = ','.join(batch)

        params = {
            'id': batch_ids,
            'part': 'snippet,statistics,contentDetails'
        }

        def api_call():
            return youtube.videos().list(**params).execute()

        try:
            response = execute_with_retry_and_cache(api_call, 'videos', params)
            if response:
                all_videos.extend(response.get('items', []))
        except Exception as e:
            logger.error("Error fetching video batch: %s", e)
            continue

    return all_videos

def search_videos_optimized(youtube, keyword, max_results=10, channel_id=None, published_after=None, order_by='relevance', top_n_by_views=None):
    """
    최적화된 비디오 검색

    1. 채널이 지정된 경우: PlaylistItems API 사용 (quota 1)
    2. 그 외: Search API 최소화 (필요한 만큼만 호출)

    Args:
        youtube: YouTube API 클라이언트
        keyword: 검색 키워드
        max_results: 최대 결과 수
        channel_id: 채널 ID (선택)
        published_after: 이 날짜 이후 게시된 영상만 검색 (ISO 8601 형식, 예: '2025-11-01T00:00:00Z')
        order_by: 정렬 기준 ('relevance', 'date', 'viewCount', 'rating')
        top_n_by_views: 조회수 기준 상위 N개 선택 (None이면 전체 반환)

    Returns:
        비디오 정보 리스트
    """
    # 채널이 지정된 경우: PlaylistItems API 사용 (더 효율적)
    if channel_id:
        logger.info("Using PlaylistItems API for channel %s (quota: 1)", channel_id)

        try:
            # 채널의 uploads 플레이리스트 ID 가져오기
            channel_params = {
                'id': channel_id,
                'part': 'contentDetails'
            }

            def get_channel_api_call():
                return youtube.channels().list(**channel_params).execute()

            channel_response = execute_with_retry_and_cache(
                get_channel_api_call,
                'channels',
                channel_params
            )

            if not channel_response or not channel_response.get('items'):
                logger.warning("Channel not found: %s", channel_id)
                return []

            uploads_playlist_id = channel_response['items'][0]['contentDetails']['relatedPlaylists']['uploads']

            # PlaylistItems API로 비디오 ID 가져오기
            playlist_params = {
                'playlistId': uploads_playlist_id,
                'part': 'contentDetails',
                'maxResults': max_results
            }

            def get_playlist_api_call():
                return youtube.playlistItems().list(**playlist_params).execute()

            playlist_response = execute_with_retry_and_cache(
                get_playlist_api_call,
                'playlistItems',
                playlist_params
            )

            if not playlist_response:
                return []

            # 비디오 ID 추출
            video_ids = [
                item['contentDetails']['videoId']
                for item in playlist_response.get('items', [])
            ]

            # Videos API로 상세 정보 가져오기 (배치 처리)
            videos = get_videos_batch(youtube, video_ids)

            # 키워드 필터링 및 날짜 필터링
            filtered_videos = []
            keyword_lower = keyword.lower()

            for video in videos:
                snippet = video['snippet']
                title = snippet['title'].lower()
                description = snippet.get('description', '').lower()
                published_at = snippet['publishedAt']

                # 날짜 필터링
                if published_after:
                    from datetime import datetime
                    video_date = datetime.fromisoformat(published_at.replace('Z', '+00:00'))
                    filter_date = datetime.fromisoformat(published_after.replace('Z', '+00:00'))
                    if video_date < filter_date:
                        continue

                if keyword_lower in title or keyword_lower in description:
                    view_count = int(video['statistics'].get('viewCount', 0))
                    filtered_videos.append({
                        'video_id': video['id'],
                        'title': snippet['title'],
                        'channel_title': snippet['channelTitle'],
                        'channel_id': snippet['channelId'],
                        'published_at': published_at,
                        'description': snippet.get('description', ''),
                        'view_count': view_count,
                        'like_count': int(video['statistics'].get('likeCount', 0)),
                        'comment_count': int(video['statistics'].get('commentCount', 0))
                    })

            # 정렬
            if order_by == 'viewCount':
                filtered_videos.sort(key=lambda x: x['view_count'], reverse=True)
            elif order_by == 'date':
                filtered_videos.sort(key=lambda x: x['published_at'], reverse=True)

            # 조회수 기준 상위 N개 선택
            if top_n_by_views:
                filtered_videos.sort(key=lambda x: x['view_count'], reverse=True)
                filtered_videos = filtered_videos[:top_n_by_views]

            logger.info("Found %d videos matching '%s' without Search API", len(filtered_videos), keyword)
            return filtered_videos[:max_results]

        except Exception as e:
            logger.error("Error using optimized channel search: %s", e)
            logger.info("Falling back to Search API...")

    # Search API 사용 (마지막 수단)
    logger.warning("Using Search API for '%s' (daily search quota)", keyword)

    search_params = {
        'q': f'"{keyword}"',
        'part': 'id',  # snippet 제외하여 quota 절약
        'type': 'video',
        'maxResults': min(max_results * 2, 20),  # 필터링을 위해 더 많이 가져옴
        'order': order_by  # 사용자가 지정한 정렬 기준 사용
    }

    if channel_id:
        search_params['channelId'] = channel_id

    # 최신 정보 필터링
    if published_after:
        search_params['publishedAfter'] = published_after

    def search_api_call():
        return youtube.search().list(**search_params).execute()

    try:
        search_response = execute_with_retry_and_cache(
            search_api_call,
            'search',
            search_params
        )

        if not search_response:
            return []

        # 비디오 ID 추출
        video_ids = [
            item['id']['videoId']
            for item in search_response.get('items', [])
        ]

        # Videos API로 상세 정보 가져오기 (배치 처리)
        videos = get_videos_batch(youtube, video_ids)

        result = []
        for video in videos:
            snippet = video['snippet']
            view_count = int(video['statistics'].get('viewCount', 0))
            result.append({
                'video_id': video['id'],
                'title': snippet['title'],
                'channel_title': snippet['channelTitle'],
                'channel_id': snippet['channelId'],
                'published_at': snippet['publishedAt'],
                'description': snippet.get('description', ''),
                'view_count': view_count,
                'like_count': int(video['statistics'].get('likeCount', 0)),
                'comment_count': int(video['statistics'].get('commentCount', 0))
            })

        # 조회수 기준 상위 N개 선택
        if top_n_by_views:
            result.sort(key=lambda x: x['view_count'], reverse=True)
            result = result[:top_n_by_views]

        return result[:max_results]

    except Exception as e:
        logger.error("Error in search_videos_optimized: %s", e)
        return []

def detect_comment_country(comment_text):
    """댓글 텍스트의 언어를 기반으로 국가 추정"""
    if not comment_text:
        return 'Unknown'

    # 한국어 문자 체크
    korean_chars = sum(1 for char in comment_text if ord(char) >= 0xAC00 and ord(char) <= 0xD7A3)
    # 일본어 문자 체크 (히라가나, 가타카나, 한자)
    japanese_chars = sum(1 for char in comment_text if (
        (ord(char) >= 0x3040 and ord(char) <= 0x309F) or  # 히라가나
        (ord(char) >= 0x30A0 and ord(char) <= 0x30FF) or  # 가타카나
        (ord(char) >= 0x4E00 and ord(char) <= 0x9FAF)     # 한자
    ))

    total_chars = len([c for c in comment_text if c.isalpha()])

    if total_chars == 0:
        return 'Unknown'

    korean_ratio = korean_chars / total_chars if total_chars > 0 else 0
    japanese_ratio = japanese_chars / total_chars if total_chars > 0 else 0

    if korean_ratio > 0.3:
        return 'KR'
    elif japanese_ratio > 0.3:
        return 'JP'
    else:
        # 영어 또는 기타 언어 (기본값은 미국)
        return 'US'

def is_vtuber_comment(author_name, author_channel_id=None):
    """댓글 작성자가 버튜버인지 판단 (간단한 휴리스틱)"""
    if not author_name:
        return False

    # 버튜버 관련 키워드 체크
    vtuber_keywords = ['버튜버', 'vtuber', '버츄얼', 'virtual', '아바타', 'avatar']
    author_lower = author_name.lower()

    # 채널명에 버튜버 관련 키워드가 있는지 확인
    for keyword in vtuber_keywords:
        if keyword in author_lower:
            return True

    return False

def get_video_comments_optimized(youtube, video_id, max_results=100):
    """
    최적화된 댓글 가져오기

    Args:
        youtube: YouTube API 클라이언트
        video_id: 비디오 ID
        max_results: 최대 댓글 수

    Returns:
        dict: {
            'comments': 댓글 리스트,
            'vtuber_stats': 버튜버 통계,
            'country_stats': 국가별 통계
        }
    """
    params = {
        'videoId': video_id,
        'part': 'snippet',  # replies 제외하여 quota 절약
        'maxResults': min(max_results, 100),
        'textFormat': 'plainText',
        'order': 'time'  # 최신 댓글 우선 (최근 작성된 댓글부터)
    }

    def api_call():
        return youtube.commentThreads().list(**params).execute()

    try:
        response = execute_with_retry_and_cache(
            api_call,
            'commentThreads',
            params
        )

        if not response:
            return {
                'comments': [],
                'vtuber_stats': None,
                'country_stats': {'KR': {'comments': 0, 'likes': 0}, 'US': {'comments': 0, 'likes': 0}, 'JP': {'comments': 0, 'likes': 0}, 'Other': {'comments': 0, 'likes': 0}}
            }

        comments = []
        vtuber_comments = []
        vtuber_total_likes = 0
        country_stats = {'KR': {'comments': 0, 'likes': 0}, 'US': {'comments': 0, 'likes': 0}, 'JP': {'comments': 0, 'likes': 0}, 'Other': {'comments': 0, 'likes': 0}}

        for item in response.get('items', []):
            top_comment = item['snippet']['topLevelComment']['snippet']
            author_name = top_comment['authorDisplayName']
            author_channel_id = top_comment.get('authorChannelId', {}).get('value')
            comment_text = top_comment['textDisplay']

            # 국가 추정
            detected_country = detect_comment_country(comment_text)
            if detected_country not in ['KR', 'US', 'JP']:
                detected_country = 'Other'

            # 버튜버 여부 확인
            is_vtuber = is_vtuber_comment(author_name, author_channel_id)

            comment_data = {
                'comment_id': item['id'],
                'author': author_name,
                'author_channel_id': author_channel_id,
                'text': comment_text,
                'like_count': top_comment['likeCount'],
                'published_at': top_comment['publishedAt'],
                'reply_count': item['snippet']['totalReplyCount'],
                'is_vtuber': is_vtuber,
                'country': detected_country,
                'replies': []  # replies는 quota 절약을 위해 빈 배열로
            }

            comments.append(comment_data)

            # 국가별 통계 업데이트
            country_stats[detected_country]['comments'] += 1
            country_stats[detected_country]['likes'] += top_comment['likeCount']

            # 버튜버 통계 업데이트
            if is_vtuber:
                vtuber_comments.append(comment_data)
                vtuber_total_likes += top_comment['likeCount']

        return {
            'comments': comments,
            'vtuber_stats': {
                'total_vtuber_comments': len(vtuber_comments),
                'vtuber_total_likes': vtuber_total_likes,
                'vtuber_comments': vtuber_comments
            },
            'country_stats': country_stats
        }

    except Exception as e:
        logger.error("Error fetching comments for %s: %s", video_id, e)
        return {
            'comments': [],
            'vtuber_stats': None,
            'country_stats': {'KR': {'comments': 0, 'likes': 0}, 'US': {'comments': 0, 'likes': 0}, 'JP': {'comments': 0, 'likes': 0}, 'Other': {'comments': 0, 'likes': 0}}
        }

def print_api_stats():
    """API 호출 통계 출력"""
    logger.info("=" * 60)
    logger.info("YouTube API Usage Statistics")
    logger.info("=" * 60)

    total_calls = 0
    total_errors = 0
    total_cache_hits = 0

    for api_name, stats in api_stats.items():
        if stats['calls'] > 0 or stats['cache_hits'] > 0:
            logger.info("%s: API Calls=%d, Cache Hits=%d, Quota Used=%d, Errors=%d",
                        api_name, stats['calls'], stats['cache_hits'], stats['quota'], stats['errors'])
            if stats['calls'] > 0:
                error_rate = (stats['errors'] / stats['calls']) * 100
                logger.info("  Error Rate: %.2f%%", error_rate)

            total_calls += stats['calls']
            total_errors += stats['errors']
            total_cache_hits += stats['cache_hits']

    logger.info("-" * 60)
    search_used, other_used = get_quota_used()
    logger.info("Total API Calls: %d, Cache Hits: %d, Search Quota: %d, Other Quota: %d, Errors: %d",
                total_calls, total_cache_hits, search_used, other_used, total_errors)

    if total_calls > 0:
        overall_error_rate = (total_errors / total_calls) * 100
        cache_hit_rate = (total_cache_hits / (total_calls + total_cache_hits)) * 100 if (total_calls + total_cache_hits) > 0 else 0
        logger.info("Overall Error Rate: %.2f%%, Cache Hit Rate: %.2f%%", overall_error_rate, cache_hit_rate)

    logger.info("=" * 60)

def reset_api_stats():
    """API 통계 초기화"""
    global api_stats
    api_stats = {
        'search': {'calls': 0, 'quota': 0, 'errors': 0, 'cache_hits': 0},
        'videos': {'calls': 0, 'quota': 0, 'errors': 0, 'cache_hits': 0},
        'channels': {'calls': 0, 'quota': 0, 'errors': 0, 'cache_hits': 0},
        'commentThreads': {'calls': 0, 'quota': 0, 'errors': 0, 'cache_hits': 0},
        'playlistItems': {'calls': 0, 'quota': 0, 'errors': 0, 'cache_hits': 0}
    }
