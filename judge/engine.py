import sys
import tempfile
import shutil
import re
from io import BytesIO
from itertools import zip_longest
from pathlib import Path
from .runner import execute, OUTPUT_LIMIT


def hydro_lines(stream, strict):
    # Hydro keeps internal whitespace and ignores a missing final newline.
    # In default mode, empty lines are significant only before a later line.
    empty = 0
    for line in stream:
        line = line.rstrip(b'\n').rstrip(b'\r')
        if not strict and not line:
            empty += 1
            continue
        for _ in range(empty):
            yield b''
        empty = 0
        yield line if strict else line.rstrip(b' \t\r')


def compare_hydro(actual, expected, strict):
    actual_lines = hydro_lines(BytesIO(actual), strict)
    expected_lines = hydro_lines(expected, strict)
    return all(a == b for a, b in zip_longest(actual_lines, expected_lines))


def compare(actual, expected, mode):
    if mode in ('hydro', 'hydro_strict'):
        return compare_hydro(actual, BytesIO(expected), mode == 'hydro_strict')
    if mode == 'exact':
        return actual.replace(b'\r\n', b'\n') == expected.replace(b'\r\n', b'\n')
    if mode == 'tokens':
        return actual.split() == expected.split()
    raise ValueError('Unknown comparison mode')


def compare_file(actual, expected_path, mode):
    """Compare a bounded contestant output against an on-disk answer."""
    if mode in ('hydro', 'hydro_strict'):
        with expected_path.open('rb') as expected:
            return compare_hydro(actual, expected, mode == 'hydro_strict')
    if mode == 'exact':
        actual = actual.replace(b'\r\n', b'\n')
        offset, carry = 0, b''
        with expected_path.open('rb') as expected:
            for chunk in iter(lambda: expected.read(1024**2), b''):
                chunk = carry + chunk
                carry = b'\r' if chunk.endswith(b'\r') else b''
                if carry:
                    chunk = chunk[:-1]
                normalized = chunk.replace(b'\r\n', b'\n')
                if not actual.startswith(normalized, offset):
                    return False
                offset += len(normalized)
        return actual[offset:] == carry
    if mode == 'tokens':
        tokens = (m.group() for m in re.finditer(rb'\S+', actual))
        carry = b''
        with expected_path.open('rb') as expected:
            for chunk in iter(lambda: expected.read(1024**2), b''):
                chunk = carry + chunk
                parts = chunk.split()
                carry = parts.pop() if parts and not chunk[-1:].isspace() else b''
                if any(next(tokens, None) != part for part in parts) or len(carry) > len(actual):
                    return False
        if carry and next(tokens, None) != carry:
            return False
        return next(tokens, None) is None
    raise ValueError('Unknown comparison mode')


def compile_cpp(compiler, source, root, name, cancel):
    src = root / (name + '.cpp')
    exe = root / (name + '.exe')
    src.write_text(source, encoding='utf-8')
    result = execute([compiler, '-std=c++17', '-O2', '-pipe', '-I', str(Path(__file__).resolve().parent / 'vendor'), '-idirafter',
                      str(Path(__file__).resolve().parent / 'compat'), str(src), '-o', str(exe)],
                     root, root / 'empty', 30, 0, cancel)
    return exe, result


def judge_one(problem, source, compiler, cancel, assets=None):
    if source is None:
        return dict(status='MISSING', score=0, cases=[], message='未提交源码')
    with tempfile.TemporaryDirectory(prefix='offline-contest-judge-') as folder:
        root = Path(folder)
        (root / 'empty').write_bytes(b'')
        exe, compilation = compile_cpp(compiler, source, root, 'solution', cancel)
        if compilation['status'] != 'OK':
            return dict(status='CANCELLED' if cancel.is_set() else 'CE', score=0, cases=[],
                        message=(compilation['stderr'].decode('utf-8', errors='replace')[:16000]
                                 or '编译失败：' + compilation['status']))
        checker = None
        if problem['mode'] in ('spj', 'testlib'):
            checker_source = assets.read_text('checker', problem['checker_ref']) if assets else problem['checker']
            checker, result = compile_cpp(compiler, checker_source, root, 'checker', cancel)
            if result['status'] != 'OK':
                return dict(status='CANCELLED' if cancel.is_set() else 'JE', score=0,
                            cases=[], message='SPJ 编译失败：' + result['stderr'].decode('utf-8', 'replace')[:16000])
        details = []
        total_weight = sum(case['weight'] for case in problem['cases'])
        accepted_weight = 0
        measure_cpu = sys.platform == 'darwin'
        for index, case in enumerate(problem['cases']):
            if cancel.is_set():
                break
            case_root = root / str(index)
            case_root.mkdir()
            file_io = problem.get('io_mode', 'stdio') == 'file'
            output_path = case_root / problem.get('output_file', problem['id'] + '.out') if file_io else None
            actual_path = root / ('actual-' + str(index))
            if assets:
                input_path = assets.path('testdata', case['input_ref'])
                expected_path = assets.path('testdata', case['output_ref'])
            else:
                input_path = root / ('input-' + str(index))
                expected_path = root / ('expected-' + str(index))
                input_path.write_text(case['input'], encoding='utf-8')
                expected_path.write_text(case['output'], encoding='utf-8')
            if file_io:
                shutil.copyfile(input_path, case_root / problem.get('input_file', problem['id'] + '.in'))
            time_ms = case.get('time_ms', problem['time_ms'])
            memory_mb = case.get('memory_mb', problem['memory_mb'])
            result = execute([exe], case_root, root / 'empty' if file_io else input_path, time_ms / 1000,
                             memory_mb, cancel, output_path=output_path, measure_cpu=measure_cpu)
            status = result['status']
            message = result['stderr'].decode('utf-8', 'replace')[:2000]
            if status == 'TLE' and measure_cpu and result['timeout_reason'] == 'wall':
                message = ('超过实际耗时保护上限（程序可能阻塞或睡眠）。' + message)
            actual = result['stdout']
            if status == 'OK' and file_io:
                if output_path.is_symlink() or not output_path.is_file():
                    status, message = 'WA', '未生成规定的输出文件：' + output_path.name
                else:
                    try:
                        with output_path.open('rb') as output:
                            actual = output.read(OUTPUT_LIMIT + 1)
                        if len(actual) > OUTPUT_LIMIT:
                            status, message = 'OLE', '输出文件超过 4 MiB'
                    except OSError as exc:
                        status, message = 'JE', '无法读取输出文件：' + str(exc)
            if status == 'OK':
                if checker:
                    actual_path.write_bytes(actual)
                    checker_args = [checker, input_path, actual_path, expected_path] if problem['mode'] == 'testlib' else [checker, input_path, expected_path, actual_path]
                    checked = execute(checker_args,
                                      root, root / 'empty', 3, 256, cancel, measure_cpu=measure_cpu)
                    if checked['status'] == 'CANCELLED':
                        status = 'CANCELLED'
                    elif checked['status'] == 'OK':
                        status = 'AC'
                    elif checked['status'] == 'RE' and checked['exit_code'] in ((1, 2) if problem['mode'] == 'testlib' else (1,)):
                        status = 'WA'
                    else:
                        status = 'JE'
                    message = checked['stderr'].decode('utf-8', 'replace')[:2000]
                    if checked['status'] == 'TLE' and measure_cpu and checked['timeout_reason'] == 'wall':
                        message = 'SPJ 超过实际耗时保护上限。' + message
                    if problem['mode'] == 'testlib' and checked['exit_code'] == 7:
                        message = '此版本暂不支持 testlib 部分分数（quitp），请使用通过/不通过 checker。 ' + message
                else:
                    status = 'AC' if compare_file(actual, expected_path, problem['mode']) else 'WA'
            if status == 'AC':
                accepted_weight += case['weight']
            details.append(dict(name=case['name'], status=status, time_ms=result['time_ms'],
                                time_basis=result['time_basis'], wall_time_ms=result['wall_time_ms'],
                                memory_mb=result['memory_mb'], memory_scope=result['memory_scope'], message=message,
                                weight=case['weight']))
        status = ('CANCELLED' if cancel.is_set() else
                  ('AC' if all(x['status'] == 'AC' for x in details) else
                   ('JE' if any(x['status'] == 'JE' for x in details) else 'PARTIAL')))
        return dict(status=status, score=round(problem['score'] * accepted_weight / total_weight, 2),
                    cases=details, message='')
