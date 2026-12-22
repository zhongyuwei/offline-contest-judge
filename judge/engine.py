import sys
import tempfile
from pathlib import Path
from .runner import execute, OUTPUT_LIMIT


def compare(actual, expected, mode):
    if mode == 'exact':
        return actual.replace(b'\r\n', b'\n') == expected.replace(b'\r\n', b'\n')
    if mode == 'tokens':
        return actual.split() == expected.split()
    raise ValueError('Unknown comparison mode')


def compile_cpp(compiler, source, root, name, cancel):
    src = root / (name + '.cpp')
    exe = root / (name + '.exe')
    src.write_text(source, encoding='utf-8')
    result = execute([compiler, '-std=c++17', '-O2', '-pipe', '-I', str(Path(__file__).resolve().parent / 'vendor'), '-idirafter',
                      str(Path(__file__).resolve().parent / 'compat'), str(src), '-o', str(exe)],
                     root, root / 'empty', 30, 0, cancel)
    return exe, result


def judge_one(problem, source, compiler, cancel):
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
            checker, result = compile_cpp(compiler, problem['checker'], root, 'checker', cancel)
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
            input_path = root / ('input-' + str(index))
            output_path = case_root / problem.get('output_file', problem['id'] + '.out') if file_io else None
            expected_path = root / ('expected-' + str(index))
            actual_path = root / ('actual-' + str(index))
            input_path.write_text(case['input'], encoding='utf-8')
            if file_io:
                (case_root / problem.get('input_file', problem['id'] + '.in')).write_bytes(input_path.read_bytes())
            expected = case['output'].encode('utf-8')
            expected_path.write_bytes(expected)
            result = execute([exe], case_root, root / 'empty' if file_io else input_path, problem['time_ms'] / 1000,
                             problem['memory_mb'], cancel, output_path=output_path, measure_cpu=measure_cpu)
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
                    status = 'AC' if compare(actual, expected, problem['mode']) else 'WA'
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
