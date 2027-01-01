"""Tests for data.py Blueprint - crawler results routes."""

import os
import tempfile
from unittest.mock import patch

import pytest


class TestSaveYoutubeResult:
    def test_missing_channel_returns_false(self):
        from app.api.data import _save_youtube_result
        ok, handle = _save_youtube_result({}, '2024-01-01')
        assert ok is False
        assert handle is None

    def test_invalid_channel_handle_rejected(self):
        from app.api.data import _save_youtube_result
        result = {'channel': '../../../etc/passwd'}
        ok, handle = _save_youtube_result(result, '2024-01-01')
        assert ok is False

    def test_valid_channel_saves_file(self):
        from app.api.data import _save_youtube_result
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch('app.api.data.Config') as mock_cfg:
                mock_cfg.LOCAL_DATA_DIR = tmpdir
                result = {'channel': '@testchannel', 'data': 'some content'}
                ok, handle = _save_youtube_result(result, '2024-01-01-00-00-00')
                assert ok is True
                assert handle == '@testchannel'
                saved_path = os.path.join(tmpdir, 'youtube', 'testchannel', '2024-01-01-00-00-00.json')
                assert os.path.exists(saved_path)

    def test_channel_strip_at_sign(self):
        from app.api.data import _save_youtube_result
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch('app.api.data.Config') as mock_cfg:
                mock_cfg.LOCAL_DATA_DIR = tmpdir
                result = {'channel': '@MyChannel'}
                ok, handle = _save_youtube_result(result, 'ts')
                assert ok is True
                # directory uses lowercase without @
                channel_dir = os.path.join(tmpdir, 'youtube', 'mychannel')
                assert os.path.exists(channel_dir)


class TestSaveDcinsideResult:
    def test_missing_gallery_id_returns_false(self):
        from app.api.data import _save_dcinside_result
        assert _save_dcinside_result({}, '2024-01-01') is False

    def test_invalid_gallery_id_rejected(self):
        from app.api.data import _save_dcinside_result
        result = {'gallery_id': '../../../evil'}
        assert _save_dcinside_result(result, '2024-01-01') is False

    def test_valid_gallery_id_saves_file(self):
        from app.api.data import _save_dcinside_result
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch('app.api.data.Config') as mock_cfg:
                mock_cfg.LOCAL_DATA_DIR = tmpdir
                result = {'gallery_id': 'test-gallery', 'posts': []}
                ok = _save_dcinside_result(result, '2024-01-01-00-00-00')
                assert ok is True
                saved_path = os.path.join(tmpdir, 'dcinside', 'test-gallery', '2024-01-01-00-00-00.json')
                assert os.path.exists(saved_path)


class TestGetDataRoute:
    def test_get_data_returns_501(self, client):
        resp = client.get('/api/data/some/path.json')
        assert resp.status_code == 501
        assert 'error' in resp.get_json()

    def test_get_data_any_path_returns_501(self, client):
        resp = client.get('/api/data/nested/deep/path.json')
        assert resp.status_code == 501


class TestCrawlerResultsRoute:
    _TOKEN_HEADER = {'X-Crawler-Token': 'test-crawler-token'}

    def test_local_mode_empty_results_saved(self, client):
        resp = client.post('/api/crawler/results', json={'results': []}, headers=self._TOKEN_HEADER)
        assert resp.status_code == 200
        data = resp.get_json()
        assert data['saved_count'] == 0

    def test_local_mode_with_youtube_result(self, client):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch('app.api.data.Config') as mock_cfg:
                mock_cfg.LOCAL_MODE = True
                mock_cfg.LOCAL_DATA_DIR = tmpdir
                resp = client.post('/api/crawler/results', json={
                    'results': [{'channel': '@testch', 'videos': []}]
                }, headers=self._TOKEN_HEADER)
                assert resp.status_code == 200
                data = resp.get_json()
                assert data['saved_count'] == 1

    @patch('app.api.data.Config')
    def test_s3_mode_returns_501(self, mock_cfg, client):
        mock_cfg.LOCAL_MODE = False
        resp = client.post('/api/crawler/results', json={'results': []}, headers=self._TOKEN_HEADER)
        assert resp.status_code == 501

    def test_no_json_body_returns_200_with_zero(self, client):
        resp = client.post('/api/crawler/results', data='not json', content_type='text/plain', headers=self._TOKEN_HEADER)
        assert resp.status_code == 200
        assert resp.get_json()['saved_count'] == 0

    def test_response_includes_youtube_channels(self, client):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch('app.api.data.Config') as mock_cfg:
                mock_cfg.LOCAL_MODE = True
                mock_cfg.LOCAL_DATA_DIR = tmpdir
                resp = client.post('/api/crawler/results', json={
                    'results': [{'channel': '@chan1'}, {'channel': '@chan2'}]
                }, headers=self._TOKEN_HEADER)
                data = resp.get_json()
                assert 'youtube_channels' in data
                assert len(data['youtube_channels']) == 2

    def test_missing_token_returns_401(self, client):
        resp = client.post('/api/crawler/results', json={'results': []})
        assert resp.status_code == 401

    def test_unconfigured_token_returns_503(self, client):
        with patch.dict(os.environ, {'CRAWLER_INTERNAL_TOKEN': ''}):
            resp = client.post('/api/crawler/results', json={'results': []})
            assert resp.status_code == 503


class TestSaveDcinsideResultException:
    def test_write_error_raises(self, tmp_path):
        from app.api.data import _save_dcinside_result
        with patch('app.api.data.Config') as mock_cfg:
            mock_cfg.LOCAL_DATA_DIR = str(tmp_path)
            with patch('builtins.open', side_effect=OSError('disk full')):
                with pytest.raises(OSError):
                    _save_dcinside_result({'gallery_id': 'test-gallery'}, '2026-03-27')


class TestCrawlerResultsException:
    _TOKEN_HEADER = {'X-Crawler-Token': 'test-crawler-token'}

    def test_unexpected_exception_returns_500(self, client):
        with patch('app.api.data._save_youtube_result', side_effect=RuntimeError('boom')):
            resp = client.post('/api/crawler/results', json={
                'results': [{'channel': '@chan'}]
            }, headers=self._TOKEN_HEADER)
            assert resp.status_code == 500
            assert 'error' in resp.get_json()
