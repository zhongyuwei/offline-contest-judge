"""Local-only launcher. No package manager, remote resources or downloads."""
import os
import sys
import shutil
import platform
import argparse
import tempfile
import sqlite3
import threading
import socket
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
sys.dont_write_bytecode = True

def fail(message):
    raise SystemExit("启动失败 "+message)

if sys.version_info < (3,9) or sys.implementation.name != 'cpython':
    fail("请使用 CPython 3.9 或更高版本。")
if sys.platform != 'darwin':
    fail("本版本面向 macOS，请在 Mac 上运行。")
arch = platform.machine().lower()
arch = {'arm64':'arm64','aarch64':'arm64','amd64':'x64','x86_64':'x64'}.get(arch, arch)
deps = ROOT / 'runtime' / ('mac-'+arch)
if not deps.is_dir():
    fail("找不到对应的离线依赖 "+str(deps)+"，请确认系统及处理器架构，并完整解压。")
sys.path[:0] = [str(ROOT), str(deps)]
try:
    import psutil
    if deps not in Path(psutil.__file__).resolve().parents:
        fail("未加载包内依赖。")
except (ImportError, OSError) as err:
    fail("无法载入 psutil，请核对系统、Python 版本和解压完整性。"+str(err))

from judge import APP_NAME, APP_VERSION

parser = argparse.ArgumentParser(description=APP_NAME)
parser.add_argument('--compiler',default='clang++')
parser.add_argument('--check',action='store_true')
parser.add_argument('--port',type=int,default=8765)
parser.add_argument('--data-dir',type=Path,default=ROOT/'data')
parser.add_argument('--no-browser',action='store_true')
args = parser.parse_args()
compiler = shutil.which(args.compiler)
if not compiler:
    fail("未找到 C++17 编译器 "+args.compiler+"。请参阅使用说明。")
compiler = os.path.abspath(compiler)
os.environ['PATH'] = str(Path(compiler).parent)+os.pathsep+os.environ.get('PATH','')
print(APP_NAME, APP_VERSION, ' |  Python',platform.python_version(),' |  psutil',psutil.__version__,' |  SQLite',sqlite3.sqlite_version)
print('编译器',compiler,flush=True)
if args.check:
    from judge.engine import judge_one
    from judge.storage import Store
    print('正在测试临时数据库、C++17 编译和两组文件输入输出…',flush=True)
    with tempfile.TemporaryDirectory(dir=ROOT) as d:
        store = Store(Path(d)/'check.sqlite3')
        store.save_problem(dict(id='sum',title='测试'))
        if not store.problems():
            fail('数据库自检失败')
    source=(ROOT/'examples/csp-submissions/ZJ-S00001/sum/sum.cpp').read_text(encoding='utf-8')
    cases=[dict(name='1',input='3 4\n',output='7\n',weight=1),dict(name='2',input='7 -10\n',output='-3\n',weight=1)]
    result=judge_one(dict(id='sum',mode='tokens',io_mode='file',time_ms=5000,memory_mb=256,score=100,cases=cases),
                     '#include <bits/stdc++.h>\n'+source, compiler, threading.Event())
    if result['status']!='AC':
        fail("自检未通过，请检查编译器及临时目录执行权限。"+str(result)[:1800])
    print("自检通过  2 / 2 AC   100 分。未写入比赛数据。")
else:
    if not 1<=args.port<=65535:
        fail("端口应为 1–65535。")
    with socket.socket() as probe:
        try:
            probe.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
            probe.bind(('127.0.0.1',args.port))
        except OSError:
            fail("本机端口 %s 不可用。请关闭之前的服务，或用 --port 指定其他端口。"%args.port)
    import app
    print('数据目录',args.data_dir.resolve(),flush=True)
    sys.argv=[str(ROOT/'app.py'),'--compiler',compiler,'--port',str(args.port),'--data-dir',str(args.data_dir.resolve())]
    if args.no_browser:
        sys.argv.append('--no-browser')
    app.main()
