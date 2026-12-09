"""Bounded retries for transient provider/transport outages; never retry candidate failures."""
import asyncio
import os
import time
import uuid

PERMANENT_TOKENS = (
    'invalid_prompt',
    'invalid_api_key',
    'authentication',
    'permission_denied',
    'missing runtime credential',
    'context_length',
    'max_output_tokens',
    'max_messages',
    'content_filter',
    'invalid_request_error',
    'bad_request',
)

TRANSIENT_ERRORS = frozenset((
    'TimeoutError',
    'IncompleteRead',
    'RemoteDisconnected',
    'ConnectionResetError',
    'ConnectionAbortedError',
    'BrokenPipeError',
    'ConnectionError',
    'ConnectionRefusedError',
    'SSLError',
    'SSLEOFError',
    'SSLZeroReturnError',
    'SSLSyscallError',
    'BadStatusLine',
    'HTTPException',
    'OSError',
    'gaierror',
))

BACKOFF_SCHEDULE_SEC = (1.0, 2.0, 4.0, 8.0, 15.0, 30.0)
MAX_BUFFERED_RETRIES = 6
MAX_STORED_RETRIES_PER_GROUP = 40
DEFAULT_MAX_EPISODE_RETRIES = 3


def max_episode_retries():
    raw = os.environ.get('DEEPSWE_MAX_EPISODE_RETRIES')
    if raw is None or not raw.strip():
        return DEFAULT_MAX_EPISODE_RETRIES
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError('DEEPSWE_MAX_EPISODE_RETRIES must be a non-negative integer.') from exc
    if value < 0:
        raise ValueError('DEEPSWE_MAX_EPISODE_RETRIES must be a non-negative integer.')
    return value


def retryable(record):
    """Return True only for transient provider, gateway, or transport outages."""
    if not record or record.get('completed'):
        return False
    if record.get('canceled_by_episode_deadline'):
        return False
    error = record.get('error')
    status = record.get('status')
    diagnostic = (record.get('diagnostic') or '').lower()

    if error == 'response.incomplete':
        return False
    if any(tok in diagnostic for tok in PERMANENT_TOKENS):
        return False

    if status in (408, 429) or (isinstance(status, int) and 500 <= status < 600):
        return True
    if isinstance(status, int) and 400 <= status < 500:
        return False
    if error in TRANSIENT_ERRORS:
        return True
    if error == 'RuntimeError' and any(
        tok in diagnostic
        for tok in (
            'ended before its declared content-length',
            'unexpected eof',
            'connection closed',
            'stream closed',
        )
    ):
        return True
    if status == 200 and error in (
        'error',
        'missing_inference_completion',
        'truncated_stream_event',
        'invalid_provider_json',
        'response.failed',
        'response_failed',
        'response_error',
        'provider_error',
    ):
        return True
    return False


def _compact_group_records(proxy, group):
    """Keep bounded failure history per retry group to prevent unbounded memory growth."""
    indices = [
        i for i, r in enumerate(proxy.records)
        if r.get('automatic_retry_group') == group and not r.get('completed')
    ]
    if len(indices) <= MAX_STORED_RETRIES_PER_GROUP:
        return
    drop = set(indices[10:-20])
    dropped = len(drop)
    if not dropped:
        return
    keep_last = proxy.records[indices[-1]]
    keep_last['suppressed_retry_records'] = keep_last.get('suppressed_retry_records', 0) + dropped
    proxy.records[:] = [r for i, r in enumerate(proxy.records) if i not in drop]


def buffered_retry(proxy, method, path, body, headers, cancel, deadline, failure_type,
                   max_retries=MAX_BUFFERED_RETRIES, backoff_schedule=BACKOFF_SCHEDULE_SEC):
    group = uuid.uuid4().hex
    index = 0
    while True:
        result = {}
        chunks = []
        failure = None
        record = None
        try:
            record = proxy.request(
                method,
                path,
                body,
                headers,
                lambda status, h: result.update(status=status, headers=h),
                chunks.append,
                cancel,
                deadline,
            )
        except failure_type as exc:
            failure = exc
            record = getattr(exc, 'record', None)
            if record is None:
                raise
        with proxy.lock:
            record.update(automatic_retry_group=group, automatic_retry_index=index)
        now = time.monotonic()
        again = (
            index < max_retries
            and retryable(record)
            and not cancel.is_set()
            and now < deadline
        )
        if again:
            delay = backoff_schedule[min(index, len(backoff_schedule) - 1)] if backoff_schedule else 0.0
            pause = min(delay, max(0.0, deadline - now))
            with proxy.lock:
                record['automatic_retry_delay_sec'] = pause
                _compact_group_records(proxy, group)
            if pause > 0.0:
                cancel.wait(pause)
            if cancel.is_set() or time.monotonic() >= deadline:
                if failure is not None:
                    raise failure
                break
            index += 1
            continue
        if failure is not None:
            raise failure
        break
    result['body'] = b''.join(chunks)
    result['inference'] = {
        k: record[k]
        for k in ('attempt_id', 'completed', 'error', 'diagnostic', 'retry_of', 'recovered_attempts')
    }
    result['inference'].update(automatic_attempts=index + 1, automatic_retry_group=group)
    return result


def model_call_blocked(code, records):
    """Return True only when genuine transient model or transport outages blocked the episode."""
    if code in ('patch_collection', 'upstream_verifier_exit', 'upstream_incomplete', 'candidate_rpc'):
        return False
    if code in ('inference_transport', 'relay_transport'):
        return True
    if not isinstance(records, list):
        return False
    finished = [r for r in records if isinstance(r, dict) and r.get('finished')]
    if not finished:
        return False
    last = finished[-1]
    if last.get('canceled_by_episode_deadline'):
        if (last.get('automatic_retry_index') or 0) >= 1:
            return True
        outage_sec = sum(
            (r.get('duration_sec') or 0.0)
            for r in finished
            if retryable(r)
        )
        return outage_sec >= 600.0
    return (
        not last.get('completed')
        and last.get('recovered_by') is None
        and retryable(last)
    )


async def with_model_call_retries(run, records_of, code_of, on_retry, limit=None, sleep=asyncio.sleep):
    """Retry a blocked episode up to limit times with polite backoff; never retry candidate failures."""
    cap = max_episode_retries() if limit is None else limit
    attempts = 0
    while True:
        attempts += 1
        try:
            return await run(), attempts
        except Exception as exc:
            code = code_of(exc)
            if attempts > cap or not model_call_blocked(code, records_of()):
                raise
            on_retry(attempts, code, exc)
            delay = min(60.0, 5.0 * attempts)
            if delay > 0:
                await sleep(delay)
