"""
Data and Crawler results API routes.

- get_data: not supported; always returns 501.
- crawler_results: saves crawler output in LOCAL_MODE; returns 501 otherwise.
"""

import json
import logging
import os
import re
import secrets
from datetime import datetime

from flask import jsonify, request

from . import data_bp
from .. import limiter
from ..config import Config

logger = logging.getLogger(__name__)

_SAFE_ID_RE = re.compile(r'^[a-zA-Z0-9_@-]{1,128}$')


# ---------------------------------------------------------------------------
# Local helpers (used when Config.LOCAL_MODE is True)
# ---------------------------------------------------------------------------

def _save_youtube_result(result: dict, timestamp: str):
    """YouTube 크롤러 결과를 로컬 파일 시스템에 저장."""
    channel_handle = result.get('channel')
    if not channel_handle:
        return False, None
    channel_clean = channel_handle.lstrip('@').lower()
    if not _SAFE_ID_RE.match(channel_clean):
        logger.warning("Invalid channel handle rejected: %s", channel_clean)
        return False, None
    save_dir = os.path.join(Config.LOCAL_DATA_DIR, 'youtube', channel_clean)
    os.makedirs(save_dir, exist_ok=True)
    filepath = os.path.join(save_dir, f"{timestamp}.json")
    with open(filepath, 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    logger.info("Saved YouTube crawler result to %s", filepath)
    return True, channel_handle


def _save_dcinside_result(result: dict, timestamp: str):
    """DCInside 크롤러 결과를 로컬 파일 시스템에 저장."""
    gallery_id = result.get('gallery_id')
    if not gallery_id or not _SAFE_ID_RE.match(gallery_id):
        return False
    save_dir = os.path.join(Config.LOCAL_DATA_DIR, 'dcinside', gallery_id)
    os.makedirs(save_dir, exist_ok=True)
    filepath = os.path.join(save_dir, f"{timestamp}.json")
    with open(filepath, 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    logger.info("Saved DCInside crawler result to %s", filepath)
    return True


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@data_bp.route('/api/data/<path:s3_key>', methods=['GET'])
@limiter.limit("60 per minute")
def get_data(s3_key):
    """S3 키로 데이터 조회 (현재 미지원)
    S3 키 또는 로컬 경로로 데이터를 조회합니다. LOCAL_MODE에서는 501을 반환합니다.
    ---
    tags:
      - 데이터
    parameters:
      - name: s3_key
        in: path
        type: string
        required: true
        description: "S3 오브젝트 키 또는 로컬 파일 경로"
    responses:
      501:
        description: "LOCAL_MODE=true 설정 필요"
    """
    return jsonify({"error": "S3 mode not supported. Set LOCAL_MODE=true"}), 501


@data_bp.route('/api/crawler/results', methods=['POST'])
@limiter.limit("10 per minute")
def crawler_results():
    """크롤러 수집 결과 저장
    DCInside 및 YouTube 크롤러가 수집한 결과를 로컬 파일 시스템에 저장합니다.
    X-Crawler-Token 헤더로 내부 인증을 수행합니다.
    ---
    tags:
      - 데이터
    parameters:
      - name: X-Crawler-Token
        in: header
        type: string
        required: false
        description: "크롤러 내부 인증 토큰 (CRAWLER_INTERNAL_TOKEN 환경변수)"
      - name: body
        in: body
        required: true
        schema:
          type: object
          properties:
            results:
              type: array
              description: "크롤러 결과 배열 (YouTube 또는 DCInside 형식)"
              items:
                type: object
    responses:
      200:
        description: "저장 성공"
        schema:
          type: object
          properties:
            message:
              type: string
            saved_count:
              type: integer
            youtube_channels:
              type: array
              items:
                type: string
      401:
        description: "인증 실패"
      501:
        description: "LOCAL_MODE=true 설정 필요"
      500:
        description: "서버 내부 오류"
    """
    token = request.headers.get('X-Crawler-Token', '')
    expected = os.environ.get('CRAWLER_INTERNAL_TOKEN', '')
    if not expected:
        return jsonify({'error': 'CRAWLER_INTERNAL_TOKEN not configured'}), 503
    if not secrets.compare_digest(token, expected):
        return jsonify({'error': 'Unauthorized'}), 401

    if not Config.LOCAL_MODE:
        return jsonify({"error": "S3 mode not supported. Set LOCAL_MODE=true"}), 501

    try:
        body = request.get_json(force=True, silent=True) or {}
        results = body.get('results', [])
        timestamp = datetime.now().strftime('%Y-%m-%d-%H-%M-%S')

        saved_count = 0
        youtube_channels_saved = []

        for result in results:
            saved, channel_handle = _save_youtube_result(result, timestamp)
            if saved:
                saved_count += 1
                youtube_channels_saved.append(channel_handle)
                continue
            if _save_dcinside_result(result, timestamp):
                saved_count += 1

        return jsonify({
            'message': f'Saved {saved_count} results',
            'saved_count': saved_count,
            'youtube_channels': youtube_channels_saved,
        }), 200
    except Exception as e:
        logger.error("Error saving crawler results: %s", e, exc_info=True)
        return jsonify({'error': 'Internal server error'}), 500
