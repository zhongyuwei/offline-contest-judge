#!/usr/bin/env python3
"""算法竞赛离线评测的本地 HTTP 服务。"""
import argparse
import fcntl
import json
import os
import secrets
import shutil
import threading
import traceback
import uuid
import webbrowser
import psutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from judge.contests import Contests
from judge import validation, hydro
from judge import APP_NAME, APP_VERSION
from judge.engine import judge_one
from judge.exports import csv_bytes, xlsx_bytes
from judge.storage import now

ROOT = Path(__file__).resolve().parent
MAX_BODY = 512 * 1024**2


class Service:
    def __init__(self, data, compiler):
        data.mkdir(parents=True, exist_ok=True)
        # An alternate port must not permit another service to migrate or
        # recover interrupted runs in the same data directory concurrently.
        self.data_lock = (data / '.service.lock').open('a+b')
        try:
            fcntl.flock(self.data_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.data_lock.close()
            raise ValueError('当前数据目录已有评测服务在运行，请先退出该服务') from None
        try:
            self.contests = Contests(data)
        except BaseException:
            self.data_lock.close()
            raise
        self.store = self.contests.stores[self.contests.current()['id']]
        self.compiler = shutil.which(compiler)
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.RLock()
        self.active = None
        self.cancel = threading.Event()
        self.worker = None
        self.hydro_drafts = {}
        try:
            psutil.Process().children(recursive=True)
            self.memory_scope = 'tree'
        except (psutil.Error, OSError):
            self.memory_scope = 'process'

    def close(self):
        self.discard_hydro(list(self.hydro_drafts))
        self.data_lock.close()

    def discard_hydro(self, tokens):
        for token in tokens:
            draft = self.hydro_drafts.pop(token, None)
            if draft:
                draft.close()

    def import_hydro(self, batches):
        if not isinstance(batches, list) or not batches:
            raise ValueError('请先选择 Hydro 题目包')
        problems, tokens = [], []
        for batch in batches:
            token = batch.get('token')
            draft = self.hydro_drafts.get(token)
            if not draft or draft.store is not self.store or token in tokens:
                raise ValueError('导入预览已失效，请重新选择 ZIP')
            tokens.append(token)
            problems.extend(draft.edited(batch.get('problems')))
        self.store.add_imported_problems(problems)
        self.discard_hydro(tokens)
        return len(problems)

    def change_contest(self, action, body):
        with self.lock:
            if self.active:
                raise ValueError('请先等待当前评测结束或停止评测，再切换或修改比赛')
            if action == 'create':
                self.contests.create(body.get('name'))
            elif action == 'rename':
                self.contests.rename(body.get('name'))
            else:
                self.contests.select(body.get('id'))
            selected = self.contests.stores[self.contests.current()['id']]
            if selected is not self.store:
                self.discard_hydro(list(self.hydro_drafts))
                self.store = selected
            return self.contests.current()

    def start(self):
        with self.lock:
            if self.active:
                raise ValueError('已有评测在运行，请等待完成或取消')
            if not self.compiler:
                raise ValueError('未找到 C++ 编译器，请安装 Xcode Command Line Tools 或使用 --compiler 指定路径后重启')
            problems, submissions = self.store.problems(), self.store.submissions()
            if not problems or not submissions:
                raise ValueError('请先配置题目并导入学生源码')
            run = dict(contest=self.contests.current(), id=uuid.uuid4().hex, created=now(), status='RUNNING', finished=None,
                       problems=problems, students=sorted(set(r['student'] for r in submissions)),
                       results={}, completed=0, total=0, current='', message='')
            run['total'] = len(run['students']) * len(problems)
            self.store.create_run(run)
            self.active = run['id']
            self.cancel.clear()
            self.worker = threading.Thread(target=self.evaluate, args=(self.store, run, submissions), daemon=True)
            self.worker.start()
            return self.store.run(run['id'], summary=True)

    def evaluate(self, store, run, submissions):
        sources = {(r['student'], r['problem']): r['source_ref'] for r in submissions}
        ident = run['id']
        status, message = 'DONE', ''
        try:
            for student in run['students']:
                for problem in run['problems']:
                    if self.cancel.is_set():
                        break
                    store.set_current(ident, student + ' / ' + problem['id'])
                    ref = sources.get((student, problem['id']))
                    source = store.assets.read_text('source', ref) if ref is not None else None
                    result = judge_one(problem, source, self.compiler, self.cancel, assets=store.assets)
                    result['source_ref'] = ref
                    result['source_origin'] = 'snapshot'
                    store.save_result(ident, student, problem['id'], result)
                if self.cancel.is_set():
                    break
            status = 'CANCELLED' if self.cancel.is_set() else 'DONE'
        except Exception as exc:
            traceback.print_exc()
            status, message = 'ERROR', str(exc)
        finally:
            try:
                store.update_run(ident, status, now(), '', message)
            finally:
                with self.lock:
                    self.active = None


class Handler(BaseHTTPRequestHandler):
    server_version = 'OfflineContestJudge/' + APP_VERSION

    @property
    def service(self):
        return self.server.service

    def send(self, data, status=200, content_type='application/json; charset=utf-8', filename=None):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; object-src 'none'; frame-ancestors 'none'")
        if filename:
            self.send_header('Content-Disposition', 'attachment; filename="' + filename + '"')
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def guard(self, mutation=False):
        expected = '127.0.0.1:' + str(self.server.server_port)
        if self.headers.get('Host') != expected:
            self.send({'error': '请使用 http://' + expected}, 403)
            return False
        origin = self.headers.get('Origin')
        if origin and origin != 'http://' + expected:
            self.send({'error': '拒绝跨站请求'}, 403)
            return False
        if mutation and self.headers.get('X-CCR-Token') != self.service.token:
            self.send({'error': '页面已过期，请刷新'}, 403)
            return False
        return True

    def do_GET(self):
        if urlsplit(self.path).path == '/api/testdata':
            return self.download_testdata()
        with self.service.lock:
            self.handle_get()

    def handle_get(self):
        if not self.guard():
            return
        url = urlsplit(self.path)
        path = url.path
        if path in ('/', '/app.js', '/style.css'):
            filename = {'/': 'index.html', '/app.js': 'app.js', '/style.css': 'style.css'}[path]
            mime = {'/': 'text/html', '/app.js': 'text/javascript', '/style.css': 'text/css'}[path]
            return self.send((ROOT / 'web' / filename).read_bytes(), content_type=mime + '; charset=utf-8')
        if path == '/api/state':
            return self.send(dict(problems=self.service.store.problem_summaries(), submissions=self.service.store.submission_summaries(),
                                  contests=self.service.contests.list(), contest=self.service.contests.current(), runs=self.service.store.runs(), active=self.service.active, compiler=self.service.compiler,
                                  token=self.service.token, platform=os.sys.platform, memory_scope=self.service.memory_scope))
        requested = [self.headers.get('X-Contest-ID'), parse_qs(url.query).get('contest', [None])[0]]
        if any(ident and ident != self.service.contests.current()['id'] for ident in requested):
            return self.send({'error': '当前比赛已切换，请刷新页面'}, 409)
        if path == '/api/problem':
            ident = parse_qs(url.query).get('id', [''])[0]
            try:
                problem = self.service.store.editor_problem(ident)
                return self.send(problem if problem else {'error': '题目不存在'}, 200 if problem else 404)
            except (ValueError, OSError) as exc:
                return self.send({'error': str(exc)}, 400)
        if path == '/api/progress':
            query = parse_qs(url.query)
            ident = query.get('run', [''])[0]
            progress = self.service.store.progress(ident) if ident else None
            changed = progress and str(progress['completed']) != query.get('completed', [''])[0]
            return self.send(dict(active=self.service.active, progress=progress,
                                  run=self.service.store.run(ident, summary=True) if changed else None))
        if path.startswith('/api/run/'):
            parts = path.split('/')
            ident = parts[3]
            if len(parts) == 5 and parts[4] == 'result':
                query = parse_qs(url.query)
                try:
                    result = self.service.store.result_detail(ident, query.get('student', [''])[0], query.get('problem', [''])[0])
                    return self.send(result if result is not None else {'error': '评测明细不存在'}, 200 if result is not None else 404)
                except (OSError, ValueError) as exc:
                    return self.send({'error': str(exc)}, 400)
            if len(parts) == 4:
                run = self.service.store.run(ident, summary=True)
                return self.send(run if run else {'error': '记录不存在'}, 200 if run else 404)
        if path == '/api/export':
            query = parse_qs(url.query)
            run = self.service.store.run(query.get('run', [''])[0])
            if not run:
                return self.send({'error': '记录不存在'}, 404)
            if query.get('format') == ['xlsx']:
                return self.send(xlsx_bytes(run), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', filename='scores.xlsx')
            return self.send(csv_bytes(run), content_type='text/csv; charset=utf-8', filename='scores.csv')
        return self.send({'error': '不存在的页面'}, 404)

    def do_POST(self):
        url = urlsplit(self.path)
        if url.path in ('/api/testdata', '/api/hydro/preview'):
            return self.upload_file(url)
        with self.service.lock:
            self.handle_post()

    def download_testdata(self):
        if not self.guard():
            return
        query = parse_qs(urlsplit(self.path).query)
        try:
            with self.service.lock:
                requested = [self.headers.get('X-Contest-ID'), query.get('contest', [None])[0]]
                if any(ident and ident != self.service.contests.current()['id'] for ident in requested):
                    return self.send({'error': '当前比赛已切换，请刷新页面'}, 409)
                file = self.service.store.assets.path('testdata', query.get('ref', [''])[0])
            return self.send_testdata(file, query.get('filename', ['testdata.txt'])[0])
        except (ValueError, OSError) as exc:
            return self.send({'error': str(exc)}, 404)

    def send_testdata(self, path, filename):
        with path.open('rb') as source:
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Length', str(path.stat().st_size))
            self.send_header('Content-Disposition', "attachment; filename=\"testdata.txt\"; filename*=UTF-8''" + quote(filename, safe=''))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            try:
                shutil.copyfileobj(source, self.wfile, length=1024**2)
            except OSError:
                self.close_connection = True

    def upload_file(self, url):
        if not self.guard(mutation=True):
            return
        try:
            length = int(self.headers.get('Content-Length', '-1'))
            contest = self.headers.get('X-Contest-ID')
            with self.service.lock:
                if contest != self.service.contests.current()['id']:
                    return self.send({'error': '当前比赛已切换，请重新导入'}, 409)
                store = self.service.store
            # Uploads are immutable. Do not hold the service lock while a
            # large file streams into the selected contest's file store.
            draft = None
            if url.path == '/api/hydro/preview':
                name = validation.plain(parse_qs(url.query).get('name', ['testdata.zip'])[0], '压缩包名称', 255)
                draft = hydro.Draft(store, self.rfile, length, name)
                result = dict(token=uuid.uuid4().hex, problems=draft.summaries)
            else:
                result = store.assets.upload(self.rfile, length)
            with self.service.lock:
                if store is not self.service.store:
                    if draft:
                        draft.close()
                    return self.send({'error': '当前比赛已切换，请重新导入'}, 409)
                if draft:
                    self.service.hydro_drafts[result['token']] = draft
            return self.send(result)
        except (ValueError, OSError) as exc:
            return self.send({'error': str(exc)}, 400)

    def handle_post(self):
        if not self.guard(mutation=True):
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= MAX_BODY:
                raise ValueError('请求为空或超过 512 MiB（含 JSON 编码开销），请减少本题数据量')
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError('请求格式错误')
            path = urlsplit(self.path).path
            if self.headers.get('X-Contest-ID') != self.service.contests.current()['id']:
                return self.send({'error': '当前比赛已切换或页面已过期，请刷新后重试'}, 409)
            if path in ('/api/contest/create', '/api/contest/switch', '/api/contest/rename'):
                return self.send(self.service.change_contest(path.rsplit('/', 1)[-1], body))
            if path == '/api/problem':
                self.service.store.save_problem(validation.problem(body))
                return self.send({'ok': True})
            if path == '/api/hydro/import':
                return self.send({'count': self.service.import_hydro(body.get('batches'))})
            if path == '/api/hydro/discard':
                tokens = body.get('tokens')
                if not isinstance(tokens, list) or not all(isinstance(t, str) for t in tokens):
                    raise ValueError('导入预览标识格式错误')
                self.service.discard_hydro(tokens)
                return self.send({'ok': True})
            if path == '/api/problem/order':
                self.service.store.reorder_problems(body.get('ids'))
                return self.send({'ok': True})
            if path == '/api/problem/delete':
                self.service.store.delete_problem(validation.plain(body.get('id'), '题目代号'))
                return self.send({'ok': True})
            if path == '/api/student/delete':
                self.service.store.delete_student(validation.plain(body.get('student'), '学生姓名'))
                return self.send({'ok': True})
            if path == '/api/submissions':
                rows = validation.submissions(body.get('files'), self.service.store.problem_ids(),
                                              body.get('layout', 'auto'), body.get('strict_unknown', True))
                self.service.store.import_submissions(rows)
                return self.send({'ok': True, 'count': len(rows)})
            if path == '/api/run':
                return self.send(self.service.start())
            if path == '/api/cancel':
                self.service.cancel.set()
                return self.send({'ok': True})
            if path == '/api/demo':
                if self.service.store.problems() or self.service.store.submissions():
                    raise ValueError('示例仅可导入空比赛，避免覆盖已有数据')
                self.service.store.save_problem(dict(id='sum', title='两数之和', mode='tokens',
                    time_ms=1000, memory_mb=256, score=100, checker='', cases=[
                        dict(name='01', input='1 2\n', output='3\n', weight=1),
                        dict(name='02', input='-9 4\n', output='-5\n', weight=1),
                        dict(name='03', input='2000000000 2000000000\n', output='4000000000\n', weight=2)]))
                self.service.store.import_submissions([
                    dict(student='张同学', problem='sum', source='#include <iostream>\nint main(){long long a,b;std::cin>>a>>b;std::cout<<a+b;}'),
                    dict(student='李同学', problem='sum', source='#include <iostream>\nint main(){int a,b;std::cin>>a>>b;std::cout<<a+b;}')])
                return self.send({'ok': True})
            return self.send({'error': '不存在的操作'}, 404)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            return self.send({'error': str(exc)}, 400)
        except Exception:
            traceback.print_exc()
            return self.send({'error': '内部错误，请查看终端日志'}, 500)

    def log_message(self, fmt, *args):
        if args and str(args[1]) not in ('200', '304'):
            super().log_message(fmt, *args)


def main():
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--data-dir', type=Path, default=ROOT / 'data')
    parser.add_argument('--compiler', default='clang++')
    parser.add_argument('--no-browser', action='store_true')
    args = parser.parse_args()
    try:
        service = Service(args.data_dir.resolve(), args.compiler)
    except ValueError as exc:
        raise SystemExit('启动失败 ' + str(exc)) from None
    server = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    server.service = service
    url = 'http://127.0.0.1:' + str(server.server_port)
    print(APP_NAME + ': ' + url, flush=True)
    print('编译器: ' + (service.compiler or '未找到，请安装 Xcode Command Line Tools'), flush=True)
    print('仅用于可信课堂代码；此版本不提供安全沙箱。Ctrl+C 退出。', flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\n正在停止评测…', flush=True)
    finally:
        service.cancel.set()
        if service.worker:
            service.worker.join(timeout=10)
        server.server_close()
        if not service.worker or not service.worker.is_alive():
            service.close()


if __name__ == '__main__':
    main()
