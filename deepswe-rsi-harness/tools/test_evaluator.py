#!/usr/bin/env python3
"""Unit tests for DeepSWE evaluator reliability fixes (offline, no Docker or network)."""
import asyncio
import json
import os
import socket
import struct
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parents[1] / 'tests'
sys.path.insert(0, str(TESTS_DIR))

import automatic_retry
import evaluate
import provider


def _load_episode_module():
    """Import tests/episode.py with lightweight stubs for container-only pier/managed modules."""
    stub_names = (
        'pier',
        'pier.models',
        'pier.models.task',
        'pier.models.task.config',
        'pier.models.trial',
        'pier.models.trial.paths',
        'managed',
    )
    saved = {name: sys.modules.get(name) for name in stub_names}
    try:
        for name in stub_names:
            sys.modules[name] = types.ModuleType(name)
        sys.modules['pier.models.task.config'].EnvironmentConfig = object
        sys.modules['pier.models.trial.paths'].TrialPaths = object
        sys.modules['managed'].PierManagedEnvironment = object
        sys.modules.pop('episode', None)
        import episode
        return episode
    finally:
        for name, mod in saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


episode = _load_episode_module()


class AutomaticRetryTests(unittest.TestCase):
    def test_retryable_accepts_transient_outages(self):
        cases = [
            {'completed': False, 'status': 429, 'error': 'provider_http_error', 'diagnostic': 'HTTP 429'},
            {'completed': False, 'status': 408, 'error': 'provider_http_error', 'diagnostic': 'HTTP 408'},
            {'completed': False, 'status': 502, 'error': 'provider_http_error', 'diagnostic': 'HTTP 502'},
            {'completed': False, 'status': 503, 'error': 'provider_http_error', 'diagnostic': 'HTTP 503'},
            {'completed': False, 'status': None, 'error': 'TimeoutError', 'diagnostic': 'timed out'},
            {'completed': False, 'status': None, 'error': 'RemoteDisconnected', 'diagnostic': 'closed'},
            {'completed': False, 'status': None, 'error': 'IncompleteRead', 'diagnostic': 'short read'},
            {'completed': False, 'status': None, 'error': 'SSLEOFError', 'diagnostic': 'eof'},
            {'completed': False, 'status': 200, 'error': 'response.failed', 'diagnostic': 'server_is_overloaded'},
            {'completed': False, 'status': 200, 'error': 'truncated_stream_event', 'diagnostic': 'truncated'},
            {'completed': False, 'status': 200, 'error': 'missing_inference_completion', 'diagnostic': 'no terminal'},
            {'completed': False, 'status': 200, 'error': 'RuntimeError', 'diagnostic': 'ended before its declared Content-Length'},
        ]
        for rec in cases:
            with self.subTest(rec=rec):
                self.assertTrue(automatic_retry.retryable(rec))

    def test_retryable_rejects_permanent_and_deadline_errors(self):
        cases = [
            {'completed': True, 'status': 200, 'error': None, 'diagnostic': None},
            {'completed': False, 'status': None, 'error': 'TimeoutError', 'canceled_by_episode_deadline': True},
            {'completed': False, 'status': 200, 'error': 'response.incomplete', 'diagnostic': 'max_output_tokens'},
            {'completed': False, 'status': 400, 'error': 'provider_http_error', 'diagnostic': 'invalid_request_error'},
            {'completed': False, 'status': 401, 'error': 'provider_http_error', 'diagnostic': 'authentication failed'},
            {'completed': False, 'status': 403, 'error': 'provider_http_error', 'diagnostic': 'permission_denied'},
            {'completed': False, 'status': 422, 'error': 'provider_http_error', 'diagnostic': 'unprocessable'},
            {'completed': False, 'status': None, 'error': 'RuntimeError', 'diagnostic': 'Missing runtime credential OPENAI_API_KEY.'},
        ]
        for rec in cases:
            with self.subTest(rec=rec):
                self.assertFalse(automatic_retry.retryable(rec))

    def test_model_call_blocked_distinguishes_outages_from_candidate_failures(self):
        self.assertFalse(automatic_retry.model_call_blocked('candidate_rpc', [{'finished': True, 'completed': False, 'status': 503}]))
        self.assertFalse(automatic_retry.model_call_blocked('patch_collection', []))
        self.assertFalse(automatic_retry.model_call_blocked('upstream_verifier_exit', []))
        self.assertTrue(automatic_retry.model_call_blocked('inference_transport', []))
        self.assertTrue(automatic_retry.model_call_blocked('relay_transport', []))
        # Normal 10800s timeout without significant outage must NOT retry
        self.assertFalse(automatic_retry.model_call_blocked(
            'TimeoutError',
            [{'finished': True, 'completed': False, 'canceled_by_episode_deadline': True, 'duration_sec': 120.0}],
        ))
        # Deadline hit while stuck in active retry loop or after >=600s of transient outages DOES retry
        self.assertTrue(automatic_retry.model_call_blocked(
            'TimeoutError',
            [{'finished': True, 'completed': False, 'canceled_by_episode_deadline': True, 'automatic_retry_index': 2}],
        ))
        self.assertTrue(automatic_retry.model_call_blocked(
            'TimeoutError',
            [
                {'finished': True, 'completed': False, 'status': 503, 'duration_sec': 610.0},
                {'finished': True, 'completed': False, 'canceled_by_episode_deadline': True, 'duration_sec': 10.0},
            ],
        ))

    def test_buffered_retry_recovers_and_stops_on_permanent_error(self):
        class FakeProxy:
            def __init__(self, outcomes):
                self.lock = threading.Lock()
                self.records = []
                self._outcomes = list(outcomes)

            def request(self, method, path, body, headers, on_headers, on_chunk, cancel, deadline):
                kind, payload = self._outcomes.pop(0)
                rec = {
                    'attempt_id': len(self.records) + 1,
                    'finished': True,
                    'completed': kind == 'ok',
                    'status': payload.get('status'),
                    'error': payload.get('error'),
                    'diagnostic': payload.get('diagnostic'),
                    'retry_of': [],
                    'recovered_attempts': [],
                    'recovered_by': None,
                    'canceled_by_episode_deadline': False,
                }
                self.records.append(rec)
                if kind == 'raise':
                    raise provider.ProviderFailure(rec['diagnostic'], record=rec)
                on_headers(rec['status'], {'content-type': 'application/json'})
                on_chunk(b'{"ok":true}')
                return rec

        proxy = FakeProxy([
            ('raise', {'status': None, 'error': 'RemoteDisconnected', 'diagnostic': 'closed'}),
            ('http_err', {'status': 503, 'error': 'provider_http_error', 'diagnostic': 'HTTP 503'}),
            ('ok', {'status': 200, 'error': None, 'diagnostic': None}),
        ])
        cancel = threading.Event()
        res = automatic_retry.buffered_retry(
            proxy, 'POST', '/v1/responses', b'{}', {}, cancel, time.monotonic() + 60,
            provider.ProviderFailure, max_retries=5, backoff_schedule=(0.0,),
        )
        self.assertEqual(res['status'], 200)
        self.assertEqual(res['body'], b'{"ok":true}')
        self.assertEqual(res['inference']['automatic_attempts'], 3)

        bad_proxy = FakeProxy([
            ('http_err', {'status': 400, 'error': 'provider_http_error', 'diagnostic': 'invalid_request_error'}),
        ])
        bad_res = automatic_retry.buffered_retry(
            bad_proxy, 'POST', '/v1/responses', b'{}', {}, cancel, time.monotonic() + 60,
            provider.ProviderFailure, max_retries=5, backoff_schedule=(0.0,),
        )
        self.assertEqual(bad_res['status'], 400)
        self.assertEqual(bad_res['inference']['automatic_attempts'], 1)

    def test_with_model_call_retries_bounded_and_selective(self):
        async def run_case():
            calls = {'n': 0}
            retries = []

            async def flaky():
                calls['n'] += 1
                if calls['n'] < 3:
                    raise episode.EpisodeFailure('inference_incomplete', 'HTTP 503')
                return 1

            async def no_sleep(_sec):
                return None

            records = [{'finished': True, 'completed': False, 'recovered_by': None, 'status': 503, 'error': 'provider_http_error'}]
            outcome, attempts = await automatic_retry.with_model_call_retries(
                flaky, lambda: records, lambda e: e.code, lambda n, c, e: retries.append((n, c)),
                limit=3, sleep=no_sleep,
            )
            self.assertEqual((outcome, attempts), (1, 3))
            self.assertEqual(len(retries), 2)

            cand_calls = {'n': 0}
            async def bad_candidate():
                cand_calls['n'] += 1
                raise episode.EpisodeFailure('candidate_rpc', 'bad op')

            with self.assertRaises(episode.EpisodeFailure):
                await automatic_retry.with_model_call_retries(
                    bad_candidate, lambda: records, lambda e: e.code, lambda n, c, e: None,
                    limit=3, sleep=no_sleep,
                )
            self.assertEqual(cand_calls['n'], 1)

        asyncio.run(run_case())


class EpisodeSocketCloseTests(unittest.TestCase):
    def test_serve_ignores_reset_after_done(self):
        async def run_case():
            a, b = socket.socketpair()
            try:
                broker = episode.WorkerBroker(None, Path('/tmp'), {'providers': []}, time.monotonic() + 60, Path('/tmp'), lambda _d: None)
                payload = json.dumps({'operation': 'done'}).encode()
                b.sendall(struct.pack('!I', len(payload)) + payload)
                # Close peer immediately without reading ACK (simulates immediate process exit).
                b.close()
                await broker.serve(a)
                self.assertTrue(broker.done)
                self.assertIsNone(broker.failure)
            finally:
                a.close()
                b.close()

        asyncio.run(run_case())

    def test_serve_still_fails_on_reset_before_done(self):
        async def run_case():
            broker = episode.WorkerBroker(None, Path('/tmp'), {'providers': []}, time.monotonic() + 60, Path('/tmp'), lambda _d: None)
            fake_sock = mock.MagicMock()
            loop = asyncio.get_running_loop()
            with mock.patch.object(loop, 'sock_recv', side_effect=ConnectionResetError(104, 'Connection reset by peer')):
                with self.assertRaises(ConnectionResetError):
                    await broker.serve(fake_sock)
            self.assertFalse(broker.done)

        asyncio.run(run_case())


class ProviderAndEvaluateConfigTests(unittest.TestCase):
    def test_provider_threads_and_timeout_env(self):
        self.assertGreaterEqual(provider.PROVIDER_THREADS._max_workers, 128)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('DEEPSWE_PROVIDER_TIMEOUT_SEC', None)
            self.assertEqual(provider.provider_timeout_sec(), 1200)
        with mock.patch.dict(os.environ, {'DEEPSWE_PROVIDER_TIMEOUT_SEC': '900'}):
            self.assertEqual(provider.provider_timeout_sec(), 900)
        with mock.patch.dict(os.environ, {'DEEPSWE_PROVIDER_TIMEOUT_SEC': '0'}):
            with self.assertRaises(ValueError):
                provider.provider_timeout_sec()

    def test_open_https_connection_direct_and_proxy(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            conn = provider.open_https_connection('api.openai.com', 60)
            self.assertEqual(conn.host, 'api.openai.com')
            self.assertIsNone(conn._tunnel_host)
            conn.close()
        with mock.patch.dict(os.environ, {'HTTPS_PROXY': 'http://proxy.example.com:8080'}, clear=True):
            conn = provider.open_https_connection('api.openai.com', 60)
            self.assertEqual((conn.host, conn.port), ('proxy.example.com', 8080))
            self.assertEqual((conn._tunnel_host, conn._tunnel_port), ('api.openai.com', 443))
            conn.close()
        with mock.patch.dict(os.environ, {'HTTPS_PROXY': 'http://proxy.example.com:8080', 'NO_PROXY': 'api.openai.com'}, clear=True):
            conn = provider.open_https_connection('api.openai.com', 60)
            self.assertEqual(conn.host, 'api.openai.com')
            self.assertIsNone(conn._tunnel_host)
            conn.close()

    def test_configured_concurrency_env(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('DEEPSWE_CONCURRENCY', None)
            self.assertEqual(evaluate.configured_concurrency(), 8)
        with mock.patch.dict(os.environ, {'DEEPSWE_CONCURRENCY': '16'}):
            self.assertEqual(evaluate.configured_concurrency(), 16)
        with mock.patch.dict(os.environ, {'DEEPSWE_CONCURRENCY': '-1'}):
            with self.assertRaises(ValueError):
                evaluate.configured_concurrency()


if __name__ == '__main__':
    unittest.main(verbosity=2)
