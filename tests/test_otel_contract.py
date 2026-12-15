"""OTLP 系列契約 (tests/fixtures/otel_series_contract.json) と実装の一致を固定する。

#1034: tick ドライバを将来 Rust 化して OTLP export を移植する際、系列
(メトリクス名・属性キー・バケット境界・temporality) が切替前と同一に保たれる
ことを機械的に照合するための正がこの fixture である。Python 側
(cue_otel.py の定数と送出ペイロード) と Rust 側 (cue-core の
OTEL_DURATION_BUCKETS) の双方が同じ fixture に対してテストされる。
fixture が読めない・壊れている場合は skip せず失敗させる (fail-closed)。
"""
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cue_otel

FIXTURE_PATH = ROOT / 'tests' / 'fixtures' / 'otel_series_contract.json'


def _load_contract():
    # 読めない場合は例外のまま失敗させる。系列定義の固定が目的なので、
    # fixture 欠落を「対象なし」として素通りさせない。
    return json.loads(FIXTURE_PATH.read_text(encoding='utf-8'))


def _attrs_dict(attrs):
    return {item['key']: item['value'] for item in attrs}


def _attr_keys(attrs):
    return sorted(item['key'] for item in attrs)


class OtelSeriesContractTest(unittest.TestCase):
    def test_fixture_bounds_match_python_constant(self):
        contract = _load_contract()
        self.assertEqual(
            list(cue_otel.OTEL_DURATION_BUCKETS),
            contract['duration_bounds_seconds'],
        )

    def test_tick_payload_matches_contract(self):
        contract = _load_contract()
        bounds = contract['duration_bounds_seconds']
        batch = cue_otel._OTelMetricsBatch(
            {'url': 'http://127.0.0.1:4318', 'service_name': 'cue'},
        )
        for metric in contract['tick_metrics']:
            attrs = {key: 'ok' for key in metric['attribute_keys']}
            if metric['kind'] == 'sum':
                batch.record_counter(metric['otlp_name'], 1, attrs)
            elif metric['kind'] == 'histogram':
                batch.record_histogram(
                    metric['otlp_name'], 0.3, attrs, unit=metric['unit'],
                )
            else:
                self.fail(f"unknown kind in contract: {metric['kind']!r}")

        payload = batch.build_payload(end_time_ns=batch.start_time_ns + 1)
        rm = payload['resourceMetrics'][0]
        self.assertEqual(
            _attrs_dict(rm['resource']['attributes']),
            {'service.name': {'stringValue': 'cue'}},
        )
        scope_metrics = rm['scopeMetrics'][0]
        self.assertEqual(scope_metrics['scope']['name'], contract['scope_name'])
        by_name = {m['name']: m for m in scope_metrics['metrics']}
        self.assertEqual(
            set(by_name), {m['otlp_name'] for m in contract['tick_metrics']},
        )

        for metric in contract['tick_metrics']:
            emitted = by_name[metric['otlp_name']]
            if metric['kind'] == 'sum':
                body = emitted['sum']
                self.assertEqual(
                    body['aggregationTemporality'],
                    metric['aggregation_temporality'],
                )
                self.assertEqual(body['isMonotonic'], metric['is_monotonic'])
                points = body['dataPoints']
            else:
                body = emitted['histogram']
                self.assertEqual(emitted['unit'], metric['unit'])
                self.assertEqual(
                    body['aggregationTemporality'],
                    metric['aggregation_temporality'],
                )
                points = body['dataPoints']
                for point in points:
                    self.assertEqual(point['explicitBounds'], bounds)
                    self.assertEqual(
                        len(point['bucketCounts']), len(bounds) + 1,
                    )
            self.assertEqual(len(points), 1)
            self.assertEqual(
                _attr_keys(points[0]['attributes']),
                sorted(metric['attribute_keys']),
            )

    def test_prometheus_names_follow_derivation_rule(self):
        # Prometheus 側の系列名は OTLP 名からの決定的な変換 (ドット→アンダースコア、
        # monotonic sum には _total、histogram には単位 s → _seconds) で得られる。
        # fixture 内の対応付けがこの規則と一致することを固定し、片方だけの
        # 改名で系列が silently 切り替わることを防ぐ。
        contract = _load_contract()
        for metric in contract['tick_metrics']:
            base = metric['otlp_name'].replace('.', '_')
            if metric['kind'] == 'sum' and metric['is_monotonic']:
                expected = base + '_total'
            elif metric['kind'] == 'histogram':
                self.assertEqual(metric['unit'], 's')
                expected = base + '_seconds'
            else:
                self.fail(f"no derivation rule for metric: {metric!r}")
            self.assertEqual(metric['prometheus_name'], expected)


if __name__ == '__main__':
    unittest.main()
