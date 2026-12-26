import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

from app import Handler, Service
from judge.engine import compare, compare_file


def archive(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as z:
        for path, content in files.items():
            z.writestr(path, content)
    return buffer.getvalue()


def package(folder, pid, config=''):
    return {
        folder + '/problem.yaml': f'pid: {pid}\ntitle: 示例题\n',
        folder + '/testdata/config.yaml': config,
        folder + '/testdata/01.in': '1 2\n',
        folder + '/testdata/01.out': '3\n',
    }


class HydroImportTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.service = Service(Path(directory.name), 'clang++')
        self.addCleanup(self.service.close)
        self.store = self.service.store

    def request(self, path, body=None, status=200):
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(service=self.service, server_port=8765)
        handler.path = path
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        handler.headers = {
            'Host': '127.0.0.1:8765', 'X-CCR-Token': self.service.token,
            'X-Contest-ID': self.service.contests.current()['id'], 'Content-Length': str(len(data)),
        }
        handler.rfile = io.BytesIO(data)
        responses = []
        handler.send = lambda data, status=200: responses.append((status, data))
        if body is None:
            handler.do_GET()
        else:
            handler.do_POST()
        [(code, result)] = responses
        self.assertEqual(code, status, result)
        return result

    def preview(self, files, name='testdata.zip', status=200):
        return self.request('/api/hydro/preview?' + urlencode({'name': name}), archive(files), status)

    def test_batch_conflict_retry_and_edit(self):
        first = self.preview({
            **package('export/2', 'P2', 'filename: sum\ntime: 1.5s\nmemory: 1g\n'),
            **package('export/10', 'P10', 'checker_type: strict\n'),
        })
        second = self.preview({'1.in': '1 2\n', '1.ans': '3\n'}, '10 另一题 testdata.zip')
        self.assertEqual([p['id'] for p in first['problems']], ['sum', 'P10'])
        self.assertEqual(second['problems'][0]['title'], '另一题')
        self.assertEqual(self.store.problems(), [])
        body = {'batches': [first, second]}
        self.request('/api/hydro/import', body, 400)
        self.assertEqual(self.store.problems(), [])
        self.assertFalse(self.store.assets.root.exists())
        second['problems'][0].update(id='other', title='新标题')
        self.assertEqual(self.request('/api/hydro/import', body), {'count': 3})
        self.assertEqual([p['id'] for p in self.store.problems()], ['sum', 'P10', 'other'])
        self.assertEqual(self.store.problem('other')['title'], '新标题')
        self.assertEqual(self.store.problem('P10')['mode'], 'hydro_strict')
        p = self.store.problem('sum')
        self.assertEqual((p['input_file'], p['output_file']), ('sum.in', 'sum.out'))
        self.assertEqual((p['time_ms'], p['memory_mb']), (1500, 1024))
        self.assertEqual(p['cases'][0]['input_ref'], self.store.problem('other')['cases'][0]['input_ref'])
        self.assertEqual(self.service.hydro_drafts, {})
        self.request('/api/hydro/import', body, 400)
        another = self.preview(package('1', 'P10', 'time: 3s'))
        self.request('/api/hydro/import', {'batches': [another]}, 400)
        self.assertEqual(self.store.problem('P10')['time_ms'], 1000)

    def test_failed_insert_rolls_back_entire_batch(self):
        batch = self.preview({**package('a', 'A'), **package('b', 'B')})
        with self.store.connect() as db:
            db.execute("""CREATE TRIGGER reject_b BEFORE INSERT ON problems WHEN NEW.id='B'
                          BEGIN SELECT RAISE(ABORT, 'test failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.service.import_hydro([batch])
        self.assertEqual(self.store.problems(), [])
        with self.store.connect() as db:
            db.execute('DROP TRIGGER reject_b')
        self.assertEqual(self.service.import_hydro([batch]), 2)
        self.assertEqual(self.store.problem_ids(), {'A', 'B'})

    def test_scores_limits_and_editor_round_trip(self):
        config = """time: 2s
memory: 512MB
subtasks:
  - id: 2
    score: 80
    type: sum
    time: 1s
    cases:
      - {input: 01.in, output: 01.out, score: 15}
      - {input: 02.in, output: 02.ans, memory: 128m}
      - {input: 03.in, output: 03.ans, time: 500ms}
  - id: 1
    type: min
    cases: [{input: 04.in, output: 04.ans}]
"""
        files = package('a', 'A', config)
        for n in ('02', '03', '04'):
            files['a/testdata/' + n + '.in'] = '1 2\n'
            files['a/testdata/' + n + '.ans'] = '3\n'
        batch = self.preview(files)
        self.assertEqual(batch['problems'][0]['overrides'], 3)
        self.request('/api/hydro/import', {'batches': [batch]})
        p = self.request('/api/problem?id=A')
        self.assertEqual([c['weight'] for c in p['cases']], [20, 15, 32, 33])
        self.assertEqual([c.get('time_ms') for c in p['cases']], [None, 1000, 1000, 500])
        self.assertEqual(p['cases'][2]['memory_mb'], 128)
        for case in p['cases']:
            for key in ('input', 'output'):
                case[key] = {'ref': case[key]['ref']}
        original = self.store.problem('A')
        self.request('/api/problem', p)
        self.assertEqual(self.store.problem('A'), original)

    def test_explicit_cases_and_automatic_filenames(self):
        explicit = self.preview({
            'testdata/config.yml': 'cases: [{input: a.txt, output: b.txt, score: 25}]\nsubtasks: [{type: min}]',
            'testdata/a.txt': '1', 'testdata/b.txt': '2', 'testdata/3.in': 'ignored',
        }, 'scores.zip')
        self.assertEqual(explicit['problems'][0]['score'], 25)
        automatic = self.preview({
            '10.in': '3', '10.ans': '3', '2.in': '2', '2.out': '2',
            '1.in': '1', '1.out': '1', '__MACOSX/._1.in': b'\xff',
        }, '123 示例 testdata.zip')
        self.request('/api/hydro/import', {'batches': [explicit, automatic]})
        cases = self.store.problem('P123')['cases']
        self.assertEqual([c['name'] for c in cases], ['1', '2', '10'])
        self.assertEqual([c['weight'] for c in cases], [33, 33, 34])

    def test_checker_and_cancel(self):
        files = {'config.yaml': 'checker_type: testlib\nchecker: {file: check.cpp, lang: cc.cc17}\n'
                 'noOutputFile: true\n', '1.in': '3', 'check.cpp': '#include "testlib.h"\n'}
        batch = self.preview(files)
        self.assertEqual(batch['problems'][0]['checker'], 'check.cpp')
        self.request('/api/hydro/import', {'batches': [batch]})
        self.assertEqual(self.store.editor_problem('problem_1')['checker'], files['check.cpp'])
        batch = self.preview(package('x', 'P1'))
        self.request('/api/hydro/discard', {'tokens': [batch['token']]})
        self.request('/api/hydro/import', {'batches': [batch]}, 400)
        batch = self.preview(package('x', 'P1'))
        self.request('/api/contest/create', {'name': '新比赛'})
        self.request('/api/hydro/import', {'batches': [batch]}, 400)
        self.assertEqual(self.service.store.problems(), [])
        self.assertEqual(self.service.hydro_drafts, {})

    def test_invalid_packages_leave_no_drafts(self):
        invalid = [
            {'../bad': '', '1.in': '', '1.out': ''},
            {'1.in': b'\xff', '1.out': ''}, {'1.in': 'a'}, {'1.in': '', '1.out': '', '1.ans': ''},
            {'1-1.in': 'a', '1-1.out': 'b'}, {'problem.yaml': 'title: 题目'},
            {'1.in': '', '1.out': '', 'config.yaml': 'time: 1s\ntime: 2s'},
            {'1.in': '', '1.out': '', 'config.yaml': 'time: [1s'},
            {'1.in': '', '1.out': '', 'config.yaml': 'a: &a [1]\nb: *a'},
            {'1.in': '', '1.out': '', 'config.yaml': 'type: interactive'},
            {'1.in': '', '1.out': '', 'config.yaml': 'checker_type: testlib\nchecker: missing.cpp'},
            {'1.in': '', '1.out': '', 'config.yaml': 'subtasks: [{if: [2], cases: [{input: 1.in, output: 1.out}]}]'},
            {**package('a', 'A'), **package('b', 'B', 'subtasks: [{type: min, cases: [{}, {}]}]')},
        ]
        for files in invalid:
            with self.subTest(files=list(files)):
                self.preview(files, status=400)
        self.request('/api/hydro/preview', b'bad zip', 400)
        self.assertEqual(self.service.hydro_drafts, {})
        self.assertEqual(self.store.problems(), [])
        self.assertFalse(list(Path(self.store.path).parent.glob('.hydro-*')))


class HydroComparisonTest(unittest.TestCase):
    def test_default_and_strict(self):
        with tempfile.TemporaryDirectory() as directory:
            expected = Path(directory) / 'expected'
            for actual, answer, default, strict in [
                (b'1 2\n', b'1  2\n', False, False),
                (b'1 2', b'1\n2', False, False),
                (b'1 \t\r\n2\n\n', b'1\n2', True, False),
                (b'1\r\n2', b'1\n2\n', True, True),
                (b'1\n\n2', b'1\n2', False, False),
                (b'1\n \n', b'1\n', False, False),
            ]:
                expected.write_bytes(answer)
                for mode, ok in [('hydro', default), ('hydro_strict', strict)]:
                    self.assertEqual(compare(actual, answer, mode), ok)
                    self.assertEqual(compare_file(actual, expected, mode), ok)
