import json
import sqlite3
from datetime import datetime, timezone


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


class Store:
    def __init__(self, path):
        self.path = str(path)
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS problems(id TEXT PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS submissions(student TEXT, problem TEXT, source TEXT,
                    PRIMARY KEY(student, problem));
                CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, body TEXT NOT NULL);
            ''')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if 'position' not in [r[1] for r in db.execute('PRAGMA table_info(problems)')]:
                db.execute('ALTER TABLE problems ADD COLUMN position INTEGER NOT NULL DEFAULT 0')
                ids = [r[0] for r in db.execute('SELECT id FROM problems ORDER BY id')]
                db.executemany('UPDATE problems SET position=? WHERE id=?', enumerate(ids))
        # An interrupted run must never continue to look active after restart.
        for run in self.runs():
            if run['status'] in ('RUNNING', 'QUEUED'):
                run.update(status='INTERRUPTED', message='服务重启，评测已中断', finished=now())
                self.save_run(run)

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def problems(self):
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute('SELECT body FROM problems ORDER BY position, id')]

    def problem_ids(self):
        with self.connect() as db:
            return {row[0] for row in db.execute('SELECT id FROM problems')}

    def problem_summaries(self):
        # Read one problem at a time and keep test data out of the overview.
        with self.connect() as db:
            summaries = []
            for (body,) in db.execute('SELECT body FROM problems ORDER BY position, id'):
                problem = json.loads(body)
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

    def save_problem(self, problem):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = db.execute('SELECT position FROM problems WHERE id=?', (problem['id'],)).fetchone()
            position = existing[0] if existing else db.execute('SELECT COALESCE(MAX(position), -1)+1 FROM problems').fetchone()[0]
            db.execute('INSERT OR REPLACE INTO problems(id,body,position) VALUES (?,?,?)',
                       (problem['id'], json.dumps(problem, ensure_ascii=False), position))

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
            return [dict(student=r[0], problem=r[1], source=r[2]) for r in
                    db.execute('SELECT student,problem,source FROM submissions ORDER BY student,problem')]

    def import_submissions(self, rows):
        with self.connect() as db:
            db.executemany('INSERT OR REPLACE INTO submissions VALUES (?,?,?)',
                           [(r['student'], r['problem'], r['source']) for r in rows])

    def delete_student(self, student):
        with self.connect() as db:
            db.execute('DELETE FROM submissions WHERE student=?', (student,))

    def save_run(self, run):
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO runs VALUES (?,?)',
                       (run['id'], json.dumps(run, ensure_ascii=False)))

    def runs(self):
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute('SELECT body FROM runs ORDER BY rowid DESC')]

    def run(self, ident):
        with self.connect() as db:
            row = db.execute('SELECT body FROM runs WHERE id=?', (ident,)).fetchone()
            return json.loads(row[0]) if row else None
