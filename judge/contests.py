"""Named contests, each backed by an independent database."""
import sqlite3
import uuid
from .storage import Store, now
from .validation import plain

class Contests:
    def __init__(self, data):
        self.data = data
        self.path = data / 'catalog.sqlite3'
        with self.connect() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS contests(id TEXT PRIMARY KEY, name TEXT NOT NULL, created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);''')
            db.execute('INSERT OR IGNORE INTO contests VALUES (?,?,?)', ('default', '默认比赛（原有数据）', now()))
            db.execute("INSERT OR IGNORE INTO settings VALUES ('current','default')")
        self.stores = {}
        # Recover interrupted runs in every contest only at service startup.
        for contest in self.list():
            self.stores[contest['id']] = self.open_store(contest['id'])

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def open_store(self, ident):
        if ident == 'default':
            return Store(self.data / 'contest.sqlite3')
        folder = self.data / 'contests' / ident
        folder.mkdir(parents=True, exist_ok=True)
        return Store(folder / 'contest.sqlite3')

    def list(self):
        with self.connect() as db:
            return [dict(id=r[0], name=r[1], created=r[2]) for r in db.execute('SELECT id,name,created FROM contests ORDER BY created,id')]

    def current(self):
        with self.connect() as db:
            ident = db.execute("SELECT value FROM settings WHERE key='current'").fetchone()[0]
        return next(c for c in self.list() if c['id'] == ident)

    def select(self, ident):
        if ident not in self.stores:
            raise ValueError('比赛不存在')
        with self.connect() as db:
            db.execute("UPDATE settings SET value=? WHERE key='current'", (ident,))

    def create(self, name):
        name = plain(name, '比赛名称', 100)
        ident = uuid.uuid4().hex
        store = self.open_store(ident)
        with self.connect() as db:
            db.execute('INSERT INTO contests VALUES (?,?,?)', (ident, name, now()))
        self.stores[ident] = store
        self.select(ident)
        return self.current()

    def rename(self, name):
        name = plain(name, '比赛名称', 100)
        with self.connect() as db:
            db.execute('UPDATE contests SET name=? WHERE id=?', (name, self.current()['id']))
