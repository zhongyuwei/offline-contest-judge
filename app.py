#!/usr/bin/env python3
"""算法竞赛离线评测的本地 HTTP 服务。"""
import argparse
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
from urllib.parse import parse_qs, urlsplit

from judge.contests import Contests
from judge import validation
from judge import APP_NAME, APP_VERSION
from judge.engine import judge_one
from judge.exports import csv_bytes, xlsx_bytes
from judge.storage import Store, now

ROOT = Path(__file__).resolve().parent
MAX_BODY = 512 * 1024**2


class Service:
    def __init__(self, data, compiler):
        data.mkdir(parents=True, exist_ok=True)
        self.contests = Contests(data)
        self.store = self.contests.stores[self.contests.current()['id']]
        self.compiler = shutil.which(compiler)
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.RLock()
        self.active = None
        self.cancel = threading.Event()
        self.worker = None
        try:
            psutil.Process().children(recursive=True)
            self.memory_scope = 'tree'
        except (psutil.Error, OSError):
            self.memory_scope = 'process'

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
            self.store = self.contests.stores[self.contests.current()['id']]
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
            self.active = run['id']
            self.cancel.clear()
            self.store.save_run(run)
            self.worker = threading.Thread(target=self.evaluate, args=(run, submissions), daemon=True)
            self.worker.start()
            return run

    def evaluate(self, run, submissions):
        sources = {(r['student'], r['problem']): r['source'] for r in submissions}
        try:
            for student in run['students']:
                for problem in run['problems']:
                    if self.cancel.is_set():
                        break
                    run['current'] = student + ' / ' + problem['id']
                    self.store.save_run(run)
                    result = judge_one(problem, sources.get((student, problem['id'])),
                                       self.compiler, self.cancel)
                    result['source'] = sources.get((student, problem['id']))
                    result['source_origin'] = 'snapshot'
                    run['results'].setdefault(student, {})[problem['id']] = result
                    run['completed'] += 1
                    self.store.save_run(run)
                if self.cancel.is_set():
                    break
            run['status'] = 'CANCELLED' if self.cancel.is_set() else 'DONE'
        except Exception as exc:
            traceback.print_exc()
            run.update(status='ERROR', message=str(exc))
        finally:
            run.update(finished=now(), current='')
            self.store.save_run(run)
            with self.lock:
                self.active = None


def public_run(run, store=None):
    if store is not None:
        current = {(r['student'], r['problem']): r['source'] for r in store.submissions()}
        for student, results in run['results'].items():
            for ident, result in results.items():
                if 'source' not in result:
                    result['source'] = None if result['status'] == 'MISSING' else current.get((student, ident))
                    result['source_origin'] = 'current' if result['source'] is not None else 'unavailable'
    return {**run, 'problems': [{k: p[k] for k in ('id', 'title', 'score')} for p in run['problems']]}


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
            runs = [{k: run[k] for k in ('id', 'created', 'status', 'completed', 'total')}
                    for run in self.service.store.runs()]
            submissions = [{k: row[k] for k in ('student', 'problem')}
                           for row in self.service.store.submissions()]
            return self.send(dict(problems=self.service.store.problem_summaries(), submissions=submissions,
                                  contests=self.service.contests.list(), contest=self.service.contests.current(), runs=runs, active=self.service.active, compiler=self.service.compiler,
                                  token=self.service.token, platform=os.sys.platform, memory_scope=self.service.memory_scope))
        requested = [self.headers.get('X-Contest-ID'), parse_qs(url.query).get('contest', [None])[0]]
        if any(ident and ident != self.service.contests.current()['id'] for ident in requested):
            return self.send({'error': '当前比赛已切换，请刷新页面'}, 409)
        if path == '/api/problem':
            ident = parse_qs(url.query).get('id', [''])[0]
            problem = self.service.store.problem(ident)
            return self.send(problem if problem else {'error': '题目不存在'}, 200 if problem else 404)
        if path.startswith('/api/run/'):
            run = self.service.store.run(path.rsplit('/', 1)[-1])
            return self.send(public_run(run, self.service.store) if run else {'error': '记录不存在'}, 200 if run else 404)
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
        with self.service.lock:
            self.handle_post()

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
                return self.send(public_run(self.service.start()))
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
    service = Service(args.data_dir.resolve(), args.compiler)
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


if __name__ == '__main__':
    main()
