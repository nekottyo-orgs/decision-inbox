"""Cue の OTel メトリクス収集・OTLP/HTTP JSON 送出と非同期警告機構。"""
import atexit
from collections import deque
from contextlib import suppress
import json
import math
import os
import sys
import threading
import time
import urllib.error
from urllib.parse import urlsplit
import urllib.request

OTEL_HTTP_TIMEOUT_SEC = 1.5
OTEL_EXPORT_DEADLINE_SEC = 2.0
OTEL_RESPONSE_MAX_BYTES = 65536
OTEL_DURATION_BUCKETS = (0.1, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0)
OTEL_SCOPE_NAME = 'cue'


# OTel の warning は本体処理 (check tick など) を stderr の backpressure で止めないよう、
# 上限付きキュー + daemon thread で非同期に書く。キューがあふれたら警告は落とす (fail-open)。
_OTEL_WARN_MAX_QUEUE = 64
_OTEL_WARN_QUEUE = deque()
_OTEL_WARN_COND = threading.Condition()
_OTEL_WARN_THREAD = None
_OTEL_WARN_PENDING = 0


def _otel_warn_fd(stream):
    fileno = getattr(stream, 'fileno', None)
    if not callable(fileno):
        return None
    try:
        fd = fileno()
    except (OSError, ValueError):
        return None
    if isinstance(fd, int) and not isinstance(fd, bool) and fd >= 0:
        return fd
    return None


def _write_otel_warn(stream, message):
    fd = _otel_warn_fd(stream)
    if fd is not None:
        if getattr(stream, 'closed', False):
            return
        encoding = getattr(stream, 'encoding', None) or 'utf-8'
        errors = getattr(stream, 'errors', None) or 'backslashreplace'
        data = f'warning: {message}\n'.encode(encoding, errors)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                break
            view = view[written:]
        return
    print(f'warning: {message}', file=stream)


def _otel_warn_worker():
    global _OTEL_WARN_PENDING
    while True:
        with _OTEL_WARN_COND:
            while not _OTEL_WARN_QUEUE:
                _OTEL_WARN_COND.wait()
            stream, message = _OTEL_WARN_QUEUE.popleft()
        try:
            with suppress(Exception):
                _write_otel_warn(stream, message)
        finally:
            with _OTEL_WARN_COND:
                _OTEL_WARN_PENDING -= 1
                _OTEL_WARN_COND.notify_all()


def _otel_warn(message):
    """OTel 警告をキューに積む。呼び出し側は stderr の書き込み完了を待たない。"""
    global _OTEL_WARN_THREAD, _OTEL_WARN_PENDING
    stream = sys.stderr
    if stream is None:
        return
    with _OTEL_WARN_COND:
        # キュー満杯判定より先にワーカー生存を確認・起動し、死亡時に満杯で復旧不能になるのを防ぐ。
        # キュー積込・保留加算より前に起動するため、BaseException でも状態が汚れない。
        thread = _OTEL_WARN_THREAD
        if thread is None or not thread.is_alive():
            try:
                thread = threading.Thread(target=_otel_warn_worker, name='otel-warn', daemon=True)
                thread.start()
            except Exception:
                # 警告経路の失敗で本体を止めない。
                return
            _OTEL_WARN_THREAD = thread
        if len(_OTEL_WARN_QUEUE) >= _OTEL_WARN_MAX_QUEUE:
            return
        _OTEL_WARN_QUEUE.append((stream, message))
        _OTEL_WARN_PENDING += 1
        _OTEL_WARN_COND.notify()


def _otel_warn_drain(timeout=2.0):
    """テストと終了処理用。未完了の警告が書き終わるまで待つ (timeout で打ち切る)。"""
    global _OTEL_WARN_PENDING
    end = time.monotonic() + timeout
    with _OTEL_WARN_COND:
        while _OTEL_WARN_PENDING:
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            _OTEL_WARN_COND.wait(remaining)


atexit.register(_otel_warn_drain)


def _otel_endpoint_scrub_candidates(endpoint):
    if not endpoint:
        return ()
    raw_urls = {endpoint}
    parsed = urlsplit(endpoint)
    if parsed.scheme or parsed.netloc:
        raw_urls.add(parsed.geturl())
        raw_urls.add(parsed._replace(netloc=parsed.netloc.lower()).geturl())
    metrics_suffix = '/v1/metrics'
    for value in list(raw_urls):
        if value.endswith(metrics_suffix) and len(value) > len(metrics_suffix):
            raw_urls.add(value[:-len(metrics_suffix)])
    path = parsed.path
    for path_candidate in (
        path,
        path[:-len(metrics_suffix)] if path.endswith(metrics_suffix) else None,
    ):
        if path_candidate and path_candidate not in ('', '/', metrics_suffix):
            raw_urls.add(path_candidate)

    candidates = set()
    for value in raw_urls:
        if not value:
            continue
        candidates.add(value)
        candidates.add(repr(value)[1:-1])
        # 外側の repr がシングルクォートを選択した場合のエスケープ形 (' -> \') も含める
        candidates.add(repr(value + '"')[1:-1][:-1])
    return tuple(sorted((c for c in candidates if c), key=len, reverse=True))


def _scrub_otel_endpoint(text, endpoint):
    if not text or not endpoint:
        return text
    # endpoint の path にトークンを埋める運用がありうる。例外の repr や partialSuccess の
    # errorMessage に URL / path が混ざっても warning に残さないよう伏せる。
    for value in _otel_endpoint_scrub_candidates(endpoint):
        text = text.replace(value, '<endpoint>')
    return text


def _format_otel_export_error(error, endpoint=None):
    if isinstance(error, urllib.error.HTTPError):
        message = f'HTTP {error.code}: {error.reason!r}'
    else:
        message = repr(error)
    message = _scrub_otel_endpoint(message, endpoint)
    return f'failed to export OTel metrics: {message}'


def _otel_config_from_env():
    """OTEL_EXPORTER_OTLP_* 環境変数から OTLP/HTTP JSON 設定を読む。未設定・不正時は無効化する。"""
    endpoint = os.environ.get('OTEL_EXPORTER_OTLP_ENDPOINT') or ''
    if not endpoint:
        return None
    protocol = os.environ.get('OTEL_EXPORTER_OTLP_PROTOCOL')
    if protocol is not None and protocol != '' and protocol != 'http/json':
        _otel_warn(
            f'unsupported OTEL_EXPORTER_OTLP_PROTOCOL={protocol!r}; only http/json is supported, disabling OTel',
        )
        return None
    try:
        if any(ord(c) <= 0x20 or ord(c) >= 0x7f for c in endpoint):
            raise ValueError('control, whitespace, or non-ASCII characters are not allowed')
        parsed = urlsplit(endpoint)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            raise ValueError('invalid scheme or host')
        if parsed.username is not None or parsed.password is not None:
            raise ValueError('userinfo is not allowed')
        # urlsplit は '?' / '#' を query / fragment に切り出すが、末尾の裸の '?' / '#' は
        # 空の query / fragment になり parsed.query / parsed.fragment では検出できない。
        # 生文字列に区切りが含まれる時点で endpoint として不正なので、生文字列で弾く。
        # この検査は parsed.query / parsed.fragment の検査を包含する (どちらかが非空なら
        # 元の文字列に区切りがある) ため、二重の条件は置かない。
        if '?' in endpoint or '#' in endpoint:
            raise ValueError('query and fragment are not allowed')
        # 不正なポート (非数値・範囲外) は parsed.port へのアクセスで ValueError になる。
        # 値自体は使わず、この式で検証だけ行う。
        parsed.port
    except ValueError:
        # endpoint の値は warning に出さない。scheme 欠落のような malformed な値では
        # userinfo のマスクが効かず秘密が平文で残るため、値そのものを不掲載にする
        _otel_warn('invalid OTEL_EXPORTER_OTLP_ENDPOINT; disabling OTel')
        return None
    metrics_url = endpoint.rstrip('/') + '/v1/metrics'
    service_name = os.environ.get('OTEL_SERVICE_NAME') or 'cue'
    return {'url': metrics_url, 'service_name': service_name}


def _otlp_attributes(attrs):
    items = []
    for key, value in attrs.items():
        if isinstance(value, bool):
            val_obj = {'boolValue': value}
        elif isinstance(value, int):
            val_obj = {'intValue': str(value)}
        elif isinstance(value, float):
            val_obj = {'doubleValue': value}
        else:
            val_obj = {'stringValue': str(value)}
        items.append({'key': str(key), 'value': val_obj})
    return items


class _OTelNoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """OTLP 送出で 3xx リダイレクトを追従せず HTTPError として拒否する。"""

    def http_error_302(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_300 = http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _parse_otlp_partial_success_warning(raw_body, endpoint=None):
    if not raw_body:
        return None
    try:
        data = json.loads(raw_body.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    partial = data.get('partialSuccess')
    if not isinstance(partial, dict):
        return None
    rejected_raw = partial.get('rejectedDataPoints')
    if isinstance(rejected_raw, bool) or rejected_raw is None:
        return None
    try:
        rejected = int(rejected_raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if rejected <= 0:
        return None
    err_msg = partial.get('errorMessage')
    if err_msg is not None and err_msg != '':
        warning = f'OTel partial success: rejectedDataPoints={rejected}, errorMessage={err_msg!r}'
    else:
        warning = f'OTel partial success: rejectedDataPoints={rejected}'
    return _scrub_otel_endpoint(warning, endpoint)


def _post_otlp_json(metrics_url, body_bytes, *, timeout=OTEL_HTTP_TIMEOUT_SEC):
    req = urllib.request.Request(
        metrics_url,
        data=body_bytes,
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    opener = urllib.request.build_opener(_OTelNoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as response:
            if response.status >= 400:
                raise urllib.error.HTTPError(metrics_url, response.status, response.reason, response.headers, None)
            if response.status == 200:
                # 200 の場合のみ partialSuccess 検出のため上限付きで読み取る
                raw_body = response.read(OTEL_RESPONSE_MAX_BYTES)
                return _parse_otlp_partial_success_warning(raw_body, endpoint=metrics_url)
            return None
    except urllib.error.HTTPError as error:
        with suppress(Exception):
            error.close()
        raise


_OTEL_EXPORT_LOCK = threading.Lock()
_OTEL_EXPORT_IN_FLIGHT = False
_OTEL_EXPORT_SKIPPED = 0
_OTEL_EXPORT_STARTED_AT = None
_OTEL_EXPORT_DEADLINE = OTEL_EXPORT_DEADLINE_SEC
_OTEL_EXPORT_GENERATION = 0
_OTEL_EXPORT_LIVE_THREADS = 0
# export 用スレッドが DNS 解決などで永久に戻らない場合に備え、開始から先行 export 自身の
# deadline のこの倍数を超えたら stale とみなしてフラグを強制解放する。通常の deadline 超過
# (thread.join が戻るケース) では stale 扱いにしない十分大きな値にする。
OTEL_EXPORT_STALE_DEADLINE_FACTOR = 10
# stale 解放を繰り返しても滞留 export スレッドが無制限に増えないよう、同時生存数に上限を置く。
OTEL_EXPORT_MAX_LIVE_THREADS = 4


def _export_otlp_json(metrics_url, body_bytes, *, timeout=OTEL_HTTP_TIMEOUT_SEC, deadline=OTEL_EXPORT_DEADLINE_SEC):
    global _OTEL_EXPORT_IN_FLIGHT, _OTEL_EXPORT_SKIPPED, _OTEL_EXPORT_STARTED_AT
    global _OTEL_EXPORT_DEADLINE, _OTEL_EXPORT_GENERATION, _OTEL_EXPORT_LIVE_THREADS
    stale_released = False
    with _OTEL_EXPORT_LOCK:
        skipped = 0
        if _OTEL_EXPORT_IN_FLIGHT:
            # stale 判定は先行 export 自身の deadline のみから決める (非正値で即 stale 化しない)。
            stale_deadline = _OTEL_EXPORT_DEADLINE if _OTEL_EXPORT_DEADLINE > 0 else OTEL_EXPORT_DEADLINE_SEC
            stale_after = stale_deadline * OTEL_EXPORT_STALE_DEADLINE_FACTOR
            started_at = _OTEL_EXPORT_STARTED_AT
            if (
                _OTEL_EXPORT_LIVE_THREADS < OTEL_EXPORT_MAX_LIVE_THREADS
                and started_at is not None
                and time.monotonic() - started_at > stale_after
            ):
                # in-flight のまま戻らない旧スレッドを諦め、新しい export を開始できるようにする。
                _OTEL_EXPORT_IN_FLIGHT = False
                stale_released = True
            else:
                # 前の export がまだ終わっていない間、または stale 滞留スレッドが上限に達している間は
                # 新しい export を開始せず skip として数える。
                # stale 解放を含めても同時生存する export thread は最大 OTEL_EXPORT_MAX_LIVE_THREADS に制限される。
                _OTEL_EXPORT_SKIPPED += 1
                skipped = _OTEL_EXPORT_SKIPPED
        if not _OTEL_EXPORT_IN_FLIGHT:
            _OTEL_EXPORT_IN_FLIGHT = True
            # skip カウンタは export のエピソードごとに数え直す (新しい export が
            # 開始できたら、次に固まったときの「初回 skip」で改めて warning を出すため)
            _OTEL_EXPORT_SKIPPED = 0
            _OTEL_EXPORT_GENERATION += 1
            generation = _OTEL_EXPORT_GENERATION
            _OTEL_EXPORT_STARTED_AT = time.monotonic()
            _OTEL_EXPORT_DEADLINE = deadline
            _OTEL_EXPORT_LIVE_THREADS += 1
    if skipped:
        # skip が続くこと自体は運用者が気づけるよう、初回と節目だけ warning を出す
        if skipped == 1 or skipped % 100 == 0:
            _otel_warn(f'OTel export skipped: previous export still in flight (skipped in current episode: {skipped})')
        return None

    result = {}

    def _run():
        global _OTEL_EXPORT_IN_FLIGHT, _OTEL_EXPORT_LIVE_THREADS
        try:
            result['partial_warning'] = _post_otlp_json(metrics_url, body_bytes, timeout=timeout)
        except Exception as exc:
            result['error'] = exc
        finally:
            with _OTEL_EXPORT_LOCK:
                _OTEL_EXPORT_LIVE_THREADS = max(0, _OTEL_EXPORT_LIVE_THREADS - 1)
                # 旧世代のスレッドが遅れて終了しても、stale 解放後に始まった新しい
                # export のフラグを消さない。
                if _OTEL_EXPORT_GENERATION == generation:
                    _OTEL_EXPORT_IN_FLIGHT = False

    try:
        if stale_released:
            _otel_warn('OTel export in-flight flag was stale; releasing it and starting a new export')
        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
    except BaseException:
        with _OTEL_EXPORT_LOCK:
            _OTEL_EXPORT_LIVE_THREADS = max(0, _OTEL_EXPORT_LIVE_THREADS - 1)
            if _OTEL_EXPORT_GENERATION == generation:
                _OTEL_EXPORT_IN_FLIGHT = False
        raise
    thread.join(timeout=deadline)
    if thread.is_alive():
        raise TimeoutError(f'OTel export exceeded {deadline}s deadline')
    if 'error' in result:
        raise result['error']
    return result.get('partial_warning')


class _OTelMetricsBatch:
    """1 tick または単発操作分のデルタメトリクスを集約し、fail-open で OTLP/HTTP JSON 送出する。"""

    def __init__(self, config, *, timeout=OTEL_HTTP_TIMEOUT_SEC, deadline=OTEL_EXPORT_DEADLINE_SEC):
        self.enabled = config is not None
        self.url = config['url'] if config else None
        self.service_name = config['service_name'] if config else 'cue'
        self.timeout = timeout
        self.deadline = deadline
        self.start_time_ns = time.time_ns() if self.enabled else 0
        self._counters = {}
        self._histograms = {}
        self._gauges = {}

    def record_counter(self, name, value=1, attributes=None, *, unit=''):
        if not self.enabled:
            return
        try:
            attr_key = tuple(sorted((str(k), str(v)) for k, v in (attributes or {}).items()))
            key = (name, unit, attr_key)
            self._counters[key] = self._counters.get(key, 0) + int(value)
        except Exception as error:
            _otel_warn(f'failed to record OTel counter {name!r}: {error!r}')

    def record_gauge(self, name, value, attributes=None, *, unit=''):
        """Observe a gauge value; rejects booleans and non-finite floats without raising."""
        if not self.enabled:
            return
        try:
            if isinstance(value, bool):
                raise ValueError(f'boolean value is not valid for gauge {name!r}')
            if isinstance(value, int):
                stored = int(value)
            else:
                stored = float(value)
                if not math.isfinite(stored):
                    return
            attr_key = tuple(sorted((str(k), str(v)) for k, v in (attributes or {}).items()))
            key = (name, unit, attr_key)
            self._gauges[key] = stored
        except Exception as error:
            _otel_warn(f'failed to record OTel gauge {name!r}: {error!r}')

    def record_histogram(self, name, value, attributes=None, *, unit='s'):
        if not self.enabled:
            return
        try:
            val = float(value)
            if not math.isfinite(val):
                return
            if val < 0.0:
                val = 0.0
            attr_key = tuple(sorted((str(k), str(v)) for k, v in (attributes or {}).items()))
            key = (name, unit, attr_key)
            entry = self._histograms.get(key)
            if entry is None:
                entry = {
                    'count': 0,
                    'sum': 0.0,
                    'min': val,
                    'max': val,
                    'buckets': [0] * (len(OTEL_DURATION_BUCKETS) + 1),
                }
                self._histograms[key] = entry
            idx = len(OTEL_DURATION_BUCKETS)
            for bucket_i, bound in enumerate(OTEL_DURATION_BUCKETS):
                if val <= bound:
                    idx = bucket_i
                    break
            entry['buckets'][idx] += 1
            entry['count'] += 1
            entry['sum'] += val
            entry['min'] = min(entry['min'], val)
            entry['max'] = max(entry['max'], val)
        except Exception as error:
            _otel_warn(f'failed to record OTel histogram {name!r}: {error!r}')

    def build_payload(self, end_time_ns=None):
        end_ns = max(self.start_time_ns, time.time_ns() if end_time_ns is None else int(end_time_ns))
        start_str = str(self.start_time_ns)
        end_str = str(end_ns)
        metrics = []

        counter_groups = {}
        for (name, unit, attr_key), total in self._counters.items():
            counter_groups.setdefault((name, unit), []).append((attr_key, total))
        for (name, unit), points in counter_groups.items():
            metric = {
                'name': name,
                'sum': {
                    'dataPoints': [
                        {
                            'attributes': _otlp_attributes(dict(attr_key)),
                            'startTimeUnixNano': start_str,
                            'timeUnixNano': end_str,
                            'asInt': str(total),
                        }
                        for attr_key, total in points
                    ],
                    'aggregationTemporality': 1,
                    'isMonotonic': True,
                },
            }
            if unit:
                metric['unit'] = unit
            metrics.append(metric)

        hist_groups = {}
        for (name, unit, attr_key), entry in self._histograms.items():
            hist_groups.setdefault((name, unit), []).append((attr_key, entry))
        for (name, unit), points in hist_groups.items():
            metric = {
                'name': name,
                'histogram': {
                    'dataPoints': [
                        {
                            'attributes': _otlp_attributes(dict(attr_key)),
                            'startTimeUnixNano': start_str,
                            'timeUnixNano': end_str,
                            'count': str(entry['count']),
                            'sum': entry['sum'],
                            'min': entry['min'],
                            'max': entry['max'],
                            'bucketCounts': [str(c) for c in entry['buckets']],
                            'explicitBounds': list(OTEL_DURATION_BUCKETS),
                        }
                        for attr_key, entry in points
                    ],
                    'aggregationTemporality': 1,
                },
            }
            if unit:
                metric['unit'] = unit
            metrics.append(metric)

        gauge_groups = {}
        for (name, unit, attr_key), val in self._gauges.items():
            gauge_groups.setdefault((name, unit), []).append((attr_key, val))
        for (name, unit), points in sorted(gauge_groups.items()):
            data_points = []
            for attr_key, val in sorted(points, key=lambda item: item[0]):
                dp = {
                    'attributes': _otlp_attributes(dict(attr_key)),
                    'timeUnixNano': end_str,
                }
                if isinstance(val, int) and not isinstance(val, bool):
                    dp['asInt'] = str(val)
                else:
                    dp['asDouble'] = val
                data_points.append(dp)
            metric = {
                'name': name,
                'gauge': {'dataPoints': data_points},
            }
            if unit:
                metric['unit'] = unit
            metrics.append(metric)

        return {
            'resourceMetrics': [
                {
                    'resource': {
                        'attributes': _otlp_attributes({'service.name': self.service_name}),
                    },
                    'scopeMetrics': [
                        {
                            'scope': {'name': OTEL_SCOPE_NAME},
                            'metrics': metrics,
                        }
                    ],
                }
            ]
        }

    def flush(self):
        if not self.enabled or (not self._counters and not self._histograms and not self._gauges):
            return
        try:
            payload = self.build_payload()
            body = json.dumps(payload, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
            partial_warning = _export_otlp_json(
                self.url,
                body,
                timeout=self.timeout,
                deadline=self.deadline,
            )
            if partial_warning:
                _otel_warn(_scrub_otel_endpoint(partial_warning, self.url))
        except Exception as error:
            _otel_warn(_format_otel_export_error(error, endpoint=self.url))


def _otel_metrics_from_env():
    try:
        return _OTelMetricsBatch(_otel_config_from_env())
    except Exception as error:
        _otel_warn(f'failed to initialize OTel metrics: {error!r}')
        return _OTelMetricsBatch(None)


def _emit_task_created(kind, *, source='add_task'):
    batch = _otel_metrics_from_env()
    if not batch.enabled:
        return
    batch.record_counter('cue.tasks.created', 1, {'kind': kind, 'source': source})
    batch.flush()
