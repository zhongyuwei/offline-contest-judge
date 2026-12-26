"""Contest metadata, immutable file references and incremental judging results."""
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from contextlib import closing
from pathlib import Path
from .assets import Assets

SCHEMA_VERSION = 2
PROGRESS_FIELDS = ('created', 'status', 'finished', 'completed', 'total', 'current', 'message')
SUMMARY_FIELDS = ('id', 'created', 'status', 'completed', 'total')


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def dump(body):
    return json.dumps(body, ensure_ascii=False, separators=(',', ':'))


def create_schema(db):
    # Individual statements allow the legacy conversion to be one transaction.
    db.execute('CREATE TABLE problems(id TEXT PRIMARY KEY, body TEXT NOT NULL, position INTEGER NOT NULL DEFAULT 0)')
    db.execute('CREATE TABLE submissions(student TEXT, problem TEXT, source_ref TEXT NOT NULL, PRIMARY KEY(student, problem))')
    db.execute('''CREATE TABLE runs(id TEXT PRIMARY KEY, body TEXT NOT NULL, created TEXT NOT NULL,
                status TEXT NOT NULL, finished TEXT, completed INTEGER NOT NULL, total INTEGER NOT NULL,
                current TEXT NOT NULL, message TEXT NOT NULL)''')
    db.execute('''CREATE TABLE run_results(run_id TEXT NOT NULL, student TEXT NOT NULL, problem TEXT NOT NULL,
                status TEXT NOT NULL, score REAL NOT NULL, body TEXT NOT NULL,
                PRIMARY KEY(run_id, student, problem), FOREIGN KEY(run_id) REFERENCES runs(id))''')
    db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')


class Store:
    def __init__(self, path):
        self.path = str(path)
        self.assets = Assets(Path(path).parent / 'files')
        with self.connect() as db:
            version = db.execute('PRAGMA user_version').fetchone()[0]
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if version == 0 and not tables:
                db.execute('BEGIN IMMEDIATE')
                create_schema(db)
            elif version == 0 and {'problems', 'submissions', 'runs'} <= tables:
                self.migrate_legacy(db)
            elif version != SCHEMA_VERSION:
                raise ValueError('不支持的比赛数据库格式：' + str(version))
        with self.connect() as db:
            db.execute("UPDATE runs SET status='INTERRUPTED', message='服务重启，评测已中断', finished=?, current='' WHERE status IN ('RUNNING','QUEUED')", (now(),))

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.execute('PRAGMA foreign_keys=ON')
        return db

    def freeze_problem(self, problem):
        frozen = dict(problem)
        frozen['cases'] = []
        for case in problem.get('cases', []):
            item = dict(case)
            for field in ('input', 'output'):
                if field in item:
                    item[field + '_ref'] = self.assets.data_ref(item.pop(field))
                else:
                    self.assets.path('testdata', item[field + '_ref'])
            frozen['cases'].append(item)
        if 'checker' in frozen:
            checker = frozen.pop('checker')
            frozen['checker_ref'] = self.assets.put_text('checker', checker) if checker else None
        return frozen

    def freeze_result(self, result):
        result = dict(result)
        if 'source' in result:
            source = result.pop('source')
            result['source_ref'] = self.assets.put_text('source', source) if source is not None else None
        return result

    def migrate_legacy(self, db):
        """Keep an independent SQLite backup and convert inside one transaction."""
        path = Path(self.path)
        backup_dir = path.parent / 'legacy-v1'
        backup_dir.mkdir(exist_ok=True)
        backup = backup_dir / (uuid.uuid4().hex + '.sqlite3')
        pending = backup.with_suffix('.tmp')
        try:
            with closing(sqlite3.connect(pending)) as saved:
                db.backup(saved)
                if saved.execute('PRAGMA quick_check').fetchone() != ('ok',):
                    raise ValueError('旧数据库备份校验失败')
            pending.rename(backup)
        finally:
            pending.unlink(missing_ok=True)
        print('正在迁移比赛数据，旧数据库已备份：' + str(backup), flush=True)
        with db:
            db.execute('BEGIN IMMEDIATE')
            position = 'position' in [r[1] for r in db.execute('PRAGMA table_info(problems)')]
            for table in ('problems', 'submissions', 'runs'):
                db.execute(f'ALTER TABLE {table} RENAME TO legacy_{table}')
            create_schema(db)
            order = 'position, id' if position else 'id'
            for index, (ident, body) in enumerate(db.execute(f'SELECT id,body FROM legacy_problems ORDER BY {order}')):
                problem = self.freeze_problem(json.loads(body))
                db.execute('INSERT INTO problems VALUES (?,?,?)', (ident, dump(problem), index))
            for student, problem, source in db.execute('SELECT student,problem,source FROM legacy_submissions'):
                db.execute('INSERT INTO submissions VALUES (?,?,?)', (student, problem, self.assets.put_text('source', source)))
            for ident, body in db.execute('SELECT id,body FROM legacy_runs ORDER BY rowid'):
                run = json.loads(body)
                run['problems'] = [self.freeze_problem(p) for p in run['problems']]
                self.insert_run(db, run)
                for student, results in run.get('results', {}).items():
                    for problem, result in results.items():
                        self.insert_result(db, ident, student, problem, self.freeze_result(result))
            for table in ('legacy_problems', 'legacy_submissions', 'legacy_runs'):
                db.execute(f'DROP TABLE {table}')
        # Release pages used by the old large JSON records. The backup is kept
        # separately; a failed compaction leaves the converted database usable.
        try:
            db.execute('VACUUM')
        except sqlite3.Error as exc:
            print('数据库迁移完成，压缩数据库失败：' + str(exc), flush=True)
        print('比赛数据库迁移完成：' + self.path, flush=True)

    def problems(self):
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute('SELECT body FROM problems ORDER BY position,id')]

    def problem_ids(self):
        with self.connect() as db:
            return {row[0] for row in db.execute('SELECT id FROM problems')}

    def problem_summaries(self):
        summaries = []
        for problem in self.problems():
            summary = {key: problem[key] for key in ('id', 'title', 'score', 'time_ms', 'memory_mb', 'mode')}
            for key in ('io_mode', 'input_file', 'output_file'):
                if key in problem:
                    summary[key] = problem[key]
            summary['case_count'] = len(problem['cases'])
            summaries.append(summary)
        return summaries

    def problem(self, ident):
        with self.connect() as db:
            row = db.execute('SELECT body FROM problems WHERE id=?', (ident,)).fetchone()
            return json.loads(row[0]) if row else None

    def editor_problem(self, ident):
        problem = self.problem(ident)
        if problem is None:
            return None
        for case in problem['cases']:
            for field in ('input', 'output'):
                case[field] = self.assets.describe(case.pop(field + '_ref'))
        checker_ref = problem.pop('checker_ref', None)
        problem['checker'] = self.assets.read_text('checker', checker_ref) if checker_ref else ''
        return problem

    def save_problem(self, problem):
        frozen = self.freeze_problem(problem)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = db.execute('SELECT position FROM problems WHERE id=?', (problem['id'],)).fetchone()
            position = existing[0] if existing else db.execute('SELECT COALESCE(MAX(position), -1)+1 FROM problems').fetchone()[0]
            db.execute('INSERT OR REPLACE INTO problems(id,body,position) VALUES (?,?,?)', (problem['id'], dump(frozen), position))

    def add_imported_problems(self, batch):
        """Append all validated problems or none. Never replace existing submissions."""
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            ids = {row[0] for row in db.execute('SELECT id FROM problems')}
            for problem, _ in batch:
                if problem['id'] in ids:
                    raise ValueError('题目代号重复，请更换代号：' + problem['id'])
                ids.add(problem['id'])
            position = db.execute('SELECT COALESCE(MAX(position), -1)+1 FROM problems').fetchone()[0]
            for offset, (problem, staged) in enumerate(batch):
                refs = {value['ref'] for case in problem['cases'] for value in (case['input'], case['output'])
                        if isinstance(value, dict)}
                for ref in refs:
                    self.assets.install(staged, ref)
                frozen = self.freeze_problem(problem)
                db.execute('INSERT INTO problems(id,body,position) VALUES (?,?,?)',
                           (problem['id'], dump(frozen), position + offset))

    def reorder_problems(self, ids):
        if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
            raise ValueError('题目顺序格式错误')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current = {r[0] for r in db.execute('SELECT id FROM problems')}
            if len(ids) != len(set(ids)) or set(ids) != current:
                raise ValueError('题目列表已变化，请刷新后重试')
            db.executemany('UPDATE problems SET position=? WHERE id=?', enumerate(ids))

    def delete_problem(self, ident):
        with self.connect() as db:
            db.execute('DELETE FROM problems WHERE id=?', (ident,))
            db.execute('DELETE FROM submissions WHERE problem=?', (ident,))

    def submissions(self):
        with self.connect() as db:
            return [dict(student=r[0], problem=r[1], source_ref=r[2]) for r in
                    db.execute('SELECT student,problem,source_ref FROM submissions ORDER BY student,problem')]

    def submission_summaries(self):
        with self.connect() as db:
            return [dict(student=r[0], problem=r[1]) for r in db.execute('SELECT student,problem FROM submissions ORDER BY student,problem')]

    def import_submissions(self, rows):
        frozen = [(r['student'], r['problem'], self.assets.put_text('source', r['source'])) for r in rows]
        with self.connect() as db:
            db.executemany('INSERT OR REPLACE INTO submissions VALUES (?,?,?)', frozen)

    def delete_student(self, student):
        with self.connect() as db:
            db.execute('DELETE FROM submissions WHERE student=?', (student,))

    def insert_run(self, db, run):
        body = {k: v for k, v in run.items() if k not in ('id', 'results', *PROGRESS_FIELDS)}
        db.execute('INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?)', (run['id'], dump(body), *[run[k] for k in PROGRESS_FIELDS]))

    def create_run(self, run):
        with self.connect() as db:
            self.insert_run(db, run)

    def update_run(self, ident, status, finished, current, message):
        with self.connect() as db:
            db.execute('UPDATE runs SET status=?,finished=?,current=?,message=? WHERE id=?', (status, finished, current, message, ident))

    def set_current(self, ident, current):
        with self.connect() as db:
            db.execute('UPDATE runs SET current=? WHERE id=?', (current, ident))

    def insert_result(self, db, ident, student, problem, result):
        db.execute('INSERT INTO run_results VALUES (?,?,?,?,?,?)', (ident, student, problem, result['status'], result['score'], dump(result)))

    def save_result(self, ident, student, problem, result):
        # Result and completed count commit together, so readers never see a
        # progress value that includes an uncommitted result.
        with self.connect() as db:
            self.insert_result(db, ident, student, problem, result)
            db.execute('UPDATE runs SET completed=completed+1 WHERE id=?', (ident,))

    def runs(self):
        with self.connect() as db:
            return [dict(zip(SUMMARY_FIELDS, row)) for row in db.execute('SELECT id,created,status,completed,total FROM runs ORDER BY rowid DESC')]

    def progress(self, ident):
        with self.connect() as db:
            row = db.execute('SELECT ' + ','.join(PROGRESS_FIELDS) + ' FROM runs WHERE id=?', (ident,)).fetchone()
            return dict(zip(PROGRESS_FIELDS, row)) if row else None

    def run(self, ident, summary=False):
        with self.connect() as db:
            db.execute('BEGIN')
            row = db.execute('SELECT body,' + ','.join(PROGRESS_FIELDS) + ' FROM runs WHERE id=?', (ident,)).fetchone()
            if row is None:
                return None
            run = dict(json.loads(row[0]), id=ident, **dict(zip(PROGRESS_FIELDS, row[1:])), results={})
            if summary:
                run['problems'] = [{k: p[k] for k in ('id', 'title', 'score')} for p in run['problems']]
                for student, problem, status, score in db.execute('SELECT student,problem,status,score FROM run_results WHERE run_id=?', (ident,)):
                    run['results'].setdefault(student, {})[problem] = dict(status=status, score=score)
            else:
                for student, problem, body in db.execute('SELECT student,problem,body FROM run_results WHERE run_id=? ORDER BY rowid', (ident,)):
                    run['results'].setdefault(student, {})[problem] = json.loads(body)
            return run

    def result_detail(self, ident, student, problem):
        with self.connect() as db:
            row = db.execute('SELECT body FROM run_results WHERE run_id=? AND student=? AND problem=?', (ident, student, problem)).fetchone()
            if not row:
                return None
            result = json.loads(row[0])
            if 'source_ref' in result:
                ref = result.pop('source_ref')
            else:
                current = db.execute('SELECT source_ref FROM submissions WHERE student=? AND problem=?', (student, problem)).fetchone()
                ref = current[0] if current and result['status'] != 'MISSING' else None
                result['source_origin'] = 'current' if ref is not None else 'unavailable'
            result['source'] = self.assets.read_text('source', ref) if ref is not None else None
            return result
