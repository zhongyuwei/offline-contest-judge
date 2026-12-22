import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from judge.assets import Assets
from judge.engine import compare, compare_file
from judge.exports import csv_bytes
from judge.storage import Store, now
from judge.validation import problem as validate_problem


def problem(text='1 2\n'):
    return dict(id='sum', title='两数之和', mode='tokens', score=100,
                time_ms=1000, memory_mb=256, checker='', cases=[
                    dict(name='01', input=text, output='3\n', weight=1)])


def run(problem_data, results=None):
    return dict(id='run1', contest={'id': 'default'}, created=now(), status='DONE', finished=now(),
                problems=[problem_data], students=['student'], results=results or {},
                completed=1 if results else 0, total=1, current='', message='')


def result(source):
    return dict(status='AC', score=100, cases=[], message='', source=source, source_origin='snapshot')


class AssetTest(unittest.TestCase):
    def test_upload_and_preview(self):
        with tempfile.TemporaryDirectory() as directory:
            assets = Assets(Path(directory)/'files')
            content = '数据\n' * 300000
            raw = content.encode('utf-8')
            uploaded = assets.upload(io.BytesIO(raw), len(raw))
            self.assertEqual(uploaded['ref'], assets.put_text('testdata', content))
            self.assertEqual(assets.read_text('testdata', uploaded['ref']), content)
            self.assertEqual(uploaded['preview'], content[:512])
            self.assertNotIn('text', uploaded)
            self.assertEqual(assets.upload(io.BytesIO(b''), 0)['text'], '')
            self.assertEqual(assets.upload(io.BytesIO(b'\xef\xbb\xbfabc'), 6)['text'], 'abc')
            with self.assertRaises(ValueError):
                assets.upload(io.BytesIO(b'\xff'), 1)
            with self.assertRaises(ValueError):
                assets.upload(io.BytesIO(b'abc'), 4)
            self.assertEqual(list((assets.root/'.uploads').iterdir()), [])

    def test_streaming_comparison_matches_existing_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'answer'
            inputs = [
                (b'1 2\r\n', b'1\t2\n'), (b'1\n', b'1\r\n'),
                (b'', b' \r\n'), (b'a\r', b'a\r'), (b'abc', b'abcd'),
                (b'x'*(1024**2-1)+b'\ny', b'x'*(1024**2-1)+b'\r\ny'),
                (b'1 2', b'1'+b' '*(1024**2)+b'2'),
                (b'1', b'1'+b'2'*(2*1024**2)),
            ]
            for actual, expected in inputs:
                path.write_bytes(expected)
                for mode in ('tokens', 'exact'):
                    self.assertEqual(compare_file(actual, path, mode), compare(actual, expected, mode))


class StorageTest(unittest.TestCase):
    def test_migrate_old_records_and_snapshots(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'contest.sqlite3'
            old_problem = problem('旧输入\n' * 100000)
            old_source = 'int main(){}'
            old_result = result(old_source)
            record = run(old_problem, {'student': {'sum': old_result}})
            fallback = dict(record, id='older', results={'student': {'sum': dict(status='AC', score=100, cases=[], message='')}})
            with sqlite3.connect(path) as db:
                db.executescript('CREATE TABLE problems(id TEXT PRIMARY KEY,body TEXT NOT NULL); CREATE TABLE submissions(student TEXT,problem TEXT,source TEXT,PRIMARY KEY(student,problem)); CREATE TABLE runs(id TEXT PRIMARY KEY,body TEXT NOT NULL);')
                db.execute('INSERT INTO problems VALUES (?,?)', ('sum', json.dumps(old_problem)))
                db.execute('INSERT INTO submissions VALUES (?,?,?)', ('student', 'sum', old_source))
                db.executemany('INSERT INTO runs VALUES (?,?)', [(r['id'], json.dumps(r)) for r in (fallback, record)])
            store = Store(path)
            self.assertEqual([r['id'] for r in store.runs()], ['run1', 'older'])
            refs = store.problem('sum')['cases'][0]
            self.assertEqual(store.assets.read_text('testdata', refs['input_ref']), old_problem['cases'][0]['input'])
            self.assertEqual(store.run('run1')['problems'][0]['cases'][0], refs)
            self.assertEqual(store.result_detail('run1', 'student', 'sum'), old_result)
            self.assertEqual(store.result_detail('older','student','sum')['source_origin'],'current')
            self.assertEqual(len(list((path.parent/'legacy-v1').glob('*.sqlite3'))), 1)
            store.save_problem(problem('新的数据'))
            store.import_submissions([dict(student='student', problem='sum', source='new source')])
            self.assertEqual(store.result_detail('run1', 'student', 'sum')['source'], old_source)
            self.assertEqual(store.result_detail('older', 'student', 'sum')['source'], 'new source')
            self.assertEqual(store.run('run1')['problems'][0]['cases'][0], refs)
            self.assertEqual(csv_bytes(store.run('run1')), csv_bytes(record))
            Store(path)
            self.assertEqual(len(list((path.parent/'legacy-v1').glob('*.sqlite3'))), 1)

    def test_incremental_results_and_file_references(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'contest.sqlite3'
            store=Store(path)
            uploaded=store.assets.upload(io.BytesIO(b'1 2\n'),4)
            body=problem()
            body['cases'][0]['input']=uploaded
            store.save_problem(validate_problem(body))
            self.assertEqual(store.editor_problem('sum')['cases'][0]['input']['ref'], uploaded['ref'])
            store.import_submissions([dict(student='student',problem='sum',source='int main(){}')])
            source_ref=store.submissions()[0]['source_ref']
            store.create_run(run(store.problem('sum')) | {'status':'RUNNING','finished':None})
            store.set_current('run1','student / sum')
            store.save_result('run1','student','sum',dict(status='AC',score=100,cases=[],message='',source_ref=source_ref,source_origin='snapshot'))
            summary=store.run('run1',summary=True)
            self.assertEqual(summary['completed'],1)
            self.assertEqual(summary['results']['student']['sum'],dict(status='AC',score=100))
            self.assertEqual(set(summary['problems'][0]),{'id','title','score'})
            self.assertEqual(store.progress('run1')['completed'],1)
            self.assertEqual(store.result_detail('run1','student','sum')['source'],'int main(){}')
            with self.assertRaises(sqlite3.IntegrityError):
                store.save_result('run1','student','sum',dict(status='WA',score=0,cases=[]))
            self.assertEqual(store.progress('run1')['completed'],1)
            Store(path)
            self.assertEqual(store.progress('run1')['status'],'INTERRUPTED')


if __name__ == '__main__':
    unittest.main()
