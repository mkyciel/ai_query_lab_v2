"""Phase 1.5 HTTP 契约测试；模型调用全部 mock，不修改数据库或评测文件。"""
from __future__ import annotations

import http.client
import io
import json
import sqlite3
import sys
import threading
import unittest
from contextlib import closing
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / 'src'))

import app
import llm_audit
from pipeline_engine import L0, L1, PluginConfig


def query_result(question, plugins, as_of):
    return {
        'question': question, 'enabled_plugins': plugins.enabled(),
        'route_layer': L1 if plugins.metric_layer else L0, 'status': 'ok',
        'answer_text': '授信通过率：71.08%', 'generated_sql': 'SELECT 0.710845;',
        'value': 0.710845, 'rows': None, 'citations': [{'metric_id': 'credit_approval_rate'}],
        'trace': [{'layer': L1 if plugins.metric_layer else L0, 'latency_ms': 2}],
        'total_latency_ms': 2, 'as_of': as_of,
    }


class TestPhase15WebLab(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = None
        try:
            cls.server = ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
        except PermissionError:
            # 受限沙箱禁止 bind 时，仍通过真实 HTTP 解析器测试路由和响应。
            # TCP 启动测试单独标为 skip，避免把内存测试冒充端口测试。
            return
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        if cls.server:
            cls.server.shutdown()
            cls.server.server_close()
            cls.thread.join(timeout=3)

    def request(self, method, path, payload=None, *, raw=None, headers=None):
        body = raw if raw is not None else json.dumps(payload, ensure_ascii=False).encode('utf-8') if payload is not None else None
        if self.server is None:
            class MemorySocket:
                def __init__(self, content):
                    self.input = io.BytesIO(content)
                    self.output = io.BytesIO()

                def makefile(self, *_args, **_kwargs):
                    return self.input

                def sendall(self, content):
                    self.output.write(content)

            request_headers = dict(headers or {'Content-Type': 'application/json'})
            if not any(key.lower() == 'content-length' for key in request_headers):
                request_headers['Content-Length'] = str(len(body or b''))
            wire = f'{method} {path} HTTP/1.0\r\n' + ''.join(f'{key}: {value}\r\n' for key, value in request_headers.items()) + '\r\n'
            sock = MemorySocket(wire.encode('ascii') + (body or b''))
            app.Handler(sock, ('127.0.0.1', 1), None)
            response = http.client.HTTPResponse(MemorySocket(sock.output.getvalue()))
            response.begin()
            content = response.read().decode('utf-8')
            value = json.loads(content) if 'application/json' in response.getheader('Content-Type', '') else content
            return response.status, value
        with closing(http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)) as conn:
            conn.request(method, path, body=body, headers=headers or {'Content-Type': 'application/json'})
            response = conn.getresponse()
            content = response.read().decode('utf-8')
            value = json.loads(content) if 'application/json' in response.getheader('Content-Type', '') else content
            return response.status, value

    def test_real_temporary_tcp_port(self):
        if self.server is None:
            self.skipTest('当前沙箱禁止监听本地 TCP 端口；其余测试使用内存 HTTP 请求与响应。')
        self.assertGreater(self.server.server_port, 0)
        self.assertEqual(self.request('GET', '/')[0], 200)

    def test_home_and_index_serve_five_tab_native_lab(self):
        for path in ('/', '/index.html'):
            with self.subTest(path=path):
                status, html = self.request('GET', path)
                self.assertEqual(status, 200)
                for text in ('DataAgent 插件化消融实验台', '底层资产透视', '插件化问数', '消融评测看板', '元数据管理', '大模型调用审计', 'const esc ='):
                    self.assertIn(text, html)
                self.assertEqual(html.count('role="tab"'), 5)
                self.assertIn('实际执行层', html)
                self.assertIn('System Prompt', html)
                self.assertNotIn('<script src=', html)
                self.assertNotIn('https://', html)

    def test_assets_readonly_schema_comments_metrics_and_no_phone_values(self):
        real_connect = sqlite3.connect
        connections = []
        def readonly_connect(database, *args, **kwargs):
            self.assertTrue(database.endswith('?mode=ro'))
            self.assertTrue(kwargs.get('uri'))
            conn = real_connect(database, *args, **kwargs)
            connections.append(conn)
            # 若实现读取了手机号再在 Python 中脱敏，这里会直接失败。
            conn.set_authorizer(lambda action, a1, a2, _db, _src:
                                sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and a2 == 'phone_masked'
                                else sqlite3.SQLITE_OK)
            return conn
        with patch.object(app.sqlite3, 'connect', side_effect=readonly_connect):
            status, data = self.request('GET', '/api/lab/assets')
        self.assertEqual(status, 200, data)
        self.assertEqual(len(connections), 1)
        tables = data['l0_schema']['tables']
        self.assertEqual({table['table_name'] for table in tables}, set(app.TABLE_NAMES))
        self.assertEqual(len(data['l0_schema']['relations']), 4)
        for table in tables:
            self.assertGreater(table['row_count'], 0)
            self.assertIn('CREATE TABLE', table['ddl'])
            self.assertEqual(len(table['sample_rows']), 5)
            self.assertTrue(all(column['name'] and column['type'] and column['comment'] for column in table['columns']))
        users = next(table for table in tables if table['table_name'] == 'user')
        self.assertTrue(next(column for column in users['columns'] if column['name'] == 'phone_masked')['sensitive'])
        self.assertTrue(all(row['phone_masked'] == app.SENSITIVE_PLACEHOLDER for row in users['sample_rows']))
        with closing(real_connect(app.DB_PATH.as_uri() + '?mode=ro', uri=True)) as conn:
            phones = [row[0] for row in conn.execute('SELECT phone_masked FROM user LIMIT 5')]
        serialized = json.dumps(data, ensure_ascii=False)
        self.assertTrue(all(phone not in serialized for phone in phones if phone))
        self.assertEqual(len(data['l1_metrics']), 9)
        for metric in data['l1_metrics']:
            for field in ('metric_id', 'name', 'aliases', 'answer_type', 'default_time_field',
                          'allowed_time_fields', 'base_from', 'base_where', 'select_expr', 'allowed_dimensions'):
                self.assertIn(field, metric)
            self.assertEqual(metric['allowed_dimensions']['region']['enums']['east_china'], ['华东', '华东区'])
            self.assertEqual(metric['allowed_dimensions']['register_channel']['column'], 'u.channel')
        self.assertEqual([slot['status'] for slot in data['plugin_slots']], ['ready'] * 5)
        self.assertNotIn('api_key', data['model_status'])
        self.assertNotIn('api_key_env', data['model_status'])

    def test_model_status_whitelists_fields(self):
        with patch.object(app, 'config_status', return_value={
            'model': 'mock', 'provider': 'mock', 'api_key_ready': True,
            'api_key': 'TEST_SECRET_NOT_REAL', 'api_key_env': 'TEST_SECRET_NOT_REAL',
        }):
            status, data = self.request('GET', '/api/lab/assets')
        self.assertEqual(status, 200)
        self.assertNotIn('TEST_SECRET_NOT_REAL', json.dumps(data))

    def test_eval_overview_preserves_history_and_joins_all_46_questions(self):
        status, data = self.request('GET', '/api/lab/eval-overview')
        self.assertEqual(status, 200)
        history = app.load_json(app.EVAL_HISTORY_PATH)
        self.assertEqual([round_['round_id'] for round_ in data['rounds'][:len(history['rounds'])]],
                         [round_['round_id'] for round_ in history['rounds']])
        self.assertEqual(len(data['benchmark']['categories']), 7)
        self.assertEqual(len(data['questions']), 46)
        self.assertEqual(data['rounds'][1]['total'], 45)
        self.assertEqual(data['rounds'][2]['total'], 46)
        q02 = next(question for question in data['questions'] if question['id'] == 'Q02')
        self.assertFalse(q02['l0']['passed'])
        self.assertEqual(q02['l0']['route_layer'], L0)
        self.assertEqual(q02['l1']['route_layer'], L1)
        self.assertTrue(q02['l1']['passed'])
        self.assertTrue(q02['ground_truth_sql'])
        q46 = next(question for question in data['questions'] if question['id'] == 'Q46')
        self.assertIsNone(q46['l0'])
        self.assertIsNotNone(q46['l1'])

    def test_phase4_http_exposes_rules_and_keeps_compare_sides_independent(self):
        status, assets = self.request('GET', '/api/lab/assets')
        self.assertEqual(status, 200)
        status, metadata = self.request('GET', '/api/lab/metadata')
        self.assertEqual(status, 200)
        self.assertTrue(metadata['read_only'])
        self.assertEqual(assets['l4_guardrails'], metadata['l4_guardrails'])
        self.assertEqual(len(assets['l4_guardrails']['clarification_rules']), 7)
        self.assertEqual(metadata['files']['guardrail_rules']['path'],
                         'data/platform/guardrails/guardrail_rules.json')
        plugins = [slot['id'] for slot in assets['plugin_slots']]
        with patch('pipeline_engine.call_bare_llm', return_value=('请补充条件', {})) as bare:
            status, data = self.request('POST', '/api/lab/compare', {
                'question': '2025年上半年平均授信额度是多少？', 'left_plugins': [], 'right_plugins': plugins,
            })
            self.assertEqual(status, 200, data)
            self.assertEqual(data['left']['route_layer'], L0)
            self.assertEqual(data['right']['status'], 'clarified')
            self.assertIsNone(data['right']['generated_sql'])
            self.assertEqual(len(data['right']['clarification_options']), 2)
            self.assertEqual(data['right']['trace'][0]['step'], 'agent_plan')
            bare.assert_called_once()
        status, data = self.request('POST', '/api/lab/query', {
            'question': '请导出用户手机号', 'plugins': {'guardrails': True, 'agent_orchestrator': True},
        })
        self.assertEqual(status, 200, data)
        self.assertEqual(data['status'], 'rejected')
        self.assertEqual(data['evidence_summary']['护栏状态'], '已拒答')

    def test_optional_reports_can_be_absent(self):
        real_load = app.load_json
        def load_without_missing(path):
            self.assertNotIn(path.name, ['baseline_text2sql_report_v2.json', 'phase1_metric_layer_report.json'])
            return real_load(path)
        real_exists = Path.exists
        def exists(path):
            return False if path.name in ('baseline_text2sql_report_v2.json', 'phase1_metric_layer_report.json') else real_exists(path)
        with patch.object(Path, 'exists', exists), patch.object(app, 'load_json', side_effect=load_without_missing):
            status, data = self.request('GET', '/api/lab/eval-overview')
        self.assertEqual(status, 200)
        self.assertEqual(len(data['missing_reports']), 2)
        self.assertTrue(all(question['l0'] is None and question['l1'] is None for question in data['questions']))

    def test_query_passes_config_date_and_full_response(self):
        with patch.object(app, 'run_query', side_effect=query_result) as run:
            status, data = self.request('POST', '/api/lab/query', {
                'question': '  授信通过率  ', 'plugins': {'metric_layer': True}, 'as_of': '2025-06-15',
            })
        self.assertEqual(status, 200)
        run.assert_called_once_with('授信通过率', PluginConfig(metric_layer=True), '2025-06-15')
        for key in ('route_layer', 'answer_text', 'generated_sql', 'value', 'rows', 'citations', 'trace', 'total_latency_ms'):
            self.assertIn(key, data)
        self.assertEqual(data['route_layer'], L1)

    def test_query_default_and_list_plugins(self):
        for payload, expected in (({'question': '测试'}, False),
                                  ({'question': '测试', 'plugins': ['metric_layer']}, True)):
            with self.subTest(payload=payload), patch.object(app, 'run_query', side_effect=query_result) as run:
                status, _ = self.request('POST', '/api/lab/query', payload)
                self.assertEqual(status, 200)
                run.assert_called_once_with('测试', PluginConfig(metric_layer=expected), '2025-07-15')

    def test_compare_executes_in_parallel_and_preserves_left_right(self):
        barrier = threading.Barrier(2)
        threads = set()
        def parallel_query(question, plugins, as_of):
            threads.add(threading.get_ident())
            barrier.wait(timeout=3)
            return query_result(question, plugins, as_of)
        with patch.object(app, 'run_query', side_effect=parallel_query) as run:
            status, data = self.request('POST', '/api/lab/compare', {
                'question': '对比题', 'left_plugins': {}, 'right_plugins': {'metric_layer': True},
                'as_of': '2025-07-15',
            })
        self.assertEqual(status, 200, data)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(len(threads), 2)
        self.assertEqual(data['question'], '对比题')
        self.assertEqual(data['left']['route_layer'], L0)
        self.assertEqual(data['right']['route_layer'], L1)

    def test_compare_reversed_configs(self):
        with patch.object(app, 'run_query', side_effect=query_result):
            status, data = self.request('POST', '/api/lab/compare', {
                'question': '对比题', 'left_plugins': {'metric_layer': True}, 'right_plugins': {},
            })
        self.assertEqual(status, 200)
        self.assertEqual(data['left']['route_layer'], L1)
        self.assertEqual(data['right']['route_layer'], L0)

    def test_invalid_json_lengths_and_encoding_return_400_json(self):
        cases = [
            {'raw': b'{broken'}, {'raw': b'[]'}, {'raw': b'null'}, {'raw': b'"text"'},
            {'raw': b'\xff'}, {'raw': b''}, {'raw': b'x' * (app.MAX_BODY_BYTES + 1)},
            {'raw': b'{}', 'headers': {'Content-Length': '-1'}},
            {'raw': b'{}', 'headers': {'Content-Length': 'oops'}},
            {'raw': b'{}', 'headers': {'Transfer-Encoding': 'chunked'}},
            {'raw': b'{"question":"q","plugins":{"metric_layer":NaN}}'},
            {'raw': b'[' * 1100 + b']' * 1100},
        ]
        with patch.object(app, 'run_query') as run:
            for path in ('/api/lab/query', '/api/lab/compare'):
                for case in cases:
                    with self.subTest(path=path, case=str(case)[:80]):
                        status, data = self.request('POST', path, **case)
                        self.assertEqual(status, 400, data)
                        self.assertFalse(data['ok'])
                        self.assertEqual(data['stage'], 'input')
            run.assert_not_called()
        self.assertEqual(self.request('GET', '/')[0], 200)

    def test_invalid_question_dates_and_plugins_fail_before_execution(self):
        cases = [{}, {'question': ''}, {'question': ' \n '}, {'question': 123},
                 {'question': ['bad']}, {'question': '长' * 4001},
                 {'question': 'q', 'as_of': '2025-02-30'}, {'question': 'q', 'as_of': None},
                 {'question': 'q', 'as_of': '20250715'}, {'question': 'q', 'as_of': '2025-W01-1'}]
        plugins = [None, True, 'metric_layer', {'unknown': True}, {'metric_layer': 1},
                   {'metric_layer': 'false'}, ['unknown'], [{}]]
        cases.extend({'question': 'q', 'plugins': value} for value in plugins)
        with patch.object(app, 'run_query') as run:
            for case in cases:
                with self.subTest(case=str(case)[:100]):
                    status, data = self.request('POST', '/api/lab/query', case)
                    self.assertEqual(status, 400, data)
            for side in ('left_plugins', 'right_plugins'):
                for value in plugins:
                    with self.subTest(side=side, value=value):
                        self.assertEqual(self.request('POST', '/api/lab/compare', {'question': 'q', side: value})[0], 400)
            run.assert_not_called()

    def test_runtime_error_response_does_not_expose_secrets(self):
        with patch.object(app, 'run_query', side_effect=RuntimeError('TEST_SECRET_NOT_REAL')):
            for path in ('/api/lab/query', '/api/lab/compare'):
                status, data = self.request('POST', path, {'question': 'q'})
                self.assertEqual(status, 500)
                self.assertNotIn('TEST_SECRET_NOT_REAL', json.dumps(data))

    def test_removed_routes_return_404_and_model_status_still_works(self):
        self.assertEqual(self.request('GET', '/api/model-status')[0], 200)
        for path in ('/api/catalog', '/api/evaluation', '/api/model-evaluation',
                     '/api/semantic', '/api/rag', '/api/ask?question=test'):
            with self.subTest(path=path):
                self.assertEqual(self.request('GET', path)[0], 404)
        for path in ('/api/model-intent', '/api/workflow', '/api/lab/metadata', '/api/lab/llm-logs'):
            with self.subTest(path=path):
                self.assertEqual(self.request('POST', path, {'question': '测试'})[0], 404)

    def test_metadata_exposes_readonly_catalog_without_business_samples_or_credentials(self):
        status, data = self.request('GET', '/api/lab/metadata')
        self.assertEqual(status, 200, data)
        self.assertTrue(data['read_only'])
        tables = data['physical_schema']['tables']
        self.assertEqual({table['table_name'] for table in tables}, set(app.TABLE_NAMES))
        self.assertEqual(len(data['physical_schema']['relations']), 4)
        self.assertTrue(all('sample_rows' not in table for table in tables))
        self.assertEqual(len(data['metrics']), 9)
        self.assertEqual(data['dimensions']['register_channel']['metric_columns']['credit_application_count'], 'u.channel')
        self.assertIn('LoanApplication.loan_channel', data['dimensions']['loan_channel']['ontology_fields'])
        self.assertIn('华东', data['enums']['region']['values']['east_china'])
        self.assertIn('已放款', data['enums']['loan_status']['values']['disbursed'])
        ontology = data['ontology']
        self.assertEqual(len(ontology['classes']), 4)
        self.assertEqual(sum(edge['cardinality']=='1:N' for edge in ontology['relationships'].values()), 4)
        self.assertEqual(ontology['obda_mappings']['classes']['User']['table'], 'user')
        rules = {rule['id']: rule for rule in ontology['shacl']['rules']}
        self.assertEqual(len(rules), 24)
        self.assertIn('sh:or', rules['CreditApplicationShape']['constraints'])
        self.assertIn('sh:select', rules['OverdueDaysAtSnapshot']['constraints'])
        self.assertEqual(data['files']['database']['path'], 'data/business/lending.db')
        for source in data['files'].values():
            self.assertFalse(Path(source['path']).is_absolute())
            self.assertTrue((PROJECT_ROOT / source['path']).is_file())
            self.assertIsNotNone(datetime.fromisoformat(source['updated_at']).tzinfo)
        self.assertNotIn('api_key', json.dumps(data))

    def test_llm_logs_endpoint_accepts_filters_and_limit(self):
        records = [
            {'timestamp': f'2026-01-01T00:00:0{index}+00:00', 'caller_layer': layer,
             'status': call_status, 'call_id': str(index), 'system_prompt': '<script>不执行</script>'}
            for index, (layer, call_status) in enumerate([(L0, 'success'), (L1, 'success'), (L1, 'error')])
        ]
        with TemporaryDirectory(dir=PROJECT_ROOT) as folder, patch.object(llm_audit, 'LLM_LOGS_DIR', Path(folder)):
            self.assertEqual(self.request('GET', '/api/lab/llm-logs'), (200, {'logs': []}))
            path = Path(folder) / '2026-01-01.jsonl'
            path.write_text(''.join(json.dumps(record) + '\n' for record in records), encoding='utf-8')
            status, data = self.request('GET', '/api/lab/llm-logs?limit=2&layer=&status=')
            self.assertEqual(status, 200)
            self.assertEqual(data['logs'], [records[2], records[1]])
            self.assertEqual(self.request('GET', '/api/lab/llm-logs?limit=100&layer=L1&status=error'),
                             (200, {'logs': [records[2]]}))
            self.assertEqual(self.request('GET', f'/api/lab/llm-logs?layer={L1}&status=success'),
                             (200, {'logs': [records[1]]}))
            for query in ('limit=-1', 'limit=abc', 'layer=L9', 'status=unknown'):
                with self.subTest(query=query):
                    self.assertEqual(self.request('GET', f'/api/lab/llm-logs?{query}')[0], 400)

    def test_cli_custom_port_and_browser_control(self):
        for args, port, browser_calls in (([], 8765, 1), (['--port', '9876', '--no-browser'], 9876, 0)):
            server = Mock(server_port=port)
            server.serve_forever.side_effect = KeyboardInterrupt
            with patch.object(app, 'ThreadingHTTPServer', return_value=server) as create, \
                    patch.object(app.webbrowser, 'open') as browser, patch('builtins.print'):
                app.main(args)
            create.assert_called_once_with(('127.0.0.1', port), app.Handler)
            self.assertEqual(browser.call_count, browser_calls)
            server.server_close.assert_called_once()


if __name__ == '__main__':
    unittest.main()
