import math
import re
from pathlib import PurePosixPath
from .assets import MAX_TEST_FILE, MAX_SOURCE_FILE


def number(value, low, high, label, integer=False):
    if isinstance(value, bool):
        raise ValueError(label + '格式错误')
    try:
        n = float(value)
    except (ValueError, TypeError):
        raise ValueError(label + '必须为数字')
    if not math.isfinite(n) or not low <= n <= high or (integer and n != int(n)):
        raise ValueError('%s范围为 %s–%s%s' % (label, low, high, '，且为整数' if integer else ''))
    return int(n) if integer else n


def plain(value, label, maximum=200):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(label + '为空或过长')
    if any(ord(c) < 32 for c in value):
        raise ValueError(label + '不能包含控制字符')
    return value.strip()


def problem_id(value):
    ident = plain(value, '题目代号', 40)
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]*', ident):
        raise ValueError('题目代号须以英文字母开头，仅使用字母、数字、下划线或连字符')
    return ident


def problem(body):
    ident = problem_id(body.get('id'))
    mode = body.get('mode', 'tokens')
    if mode not in ('tokens', 'exact', 'spj', 'testlib', 'hydro', 'hydro_strict'):
        raise ValueError('未知比对方式')
    cases = body.get('cases')
    if not isinstance(cases, list) or not 1 <= len(cases) <= 500:
        raise ValueError('每题需要 1–500 个测试点')
    out, seen = [], set()
    for case in cases:
        name = plain(case.get('name'), '测试点名称', 100)
        if name in seen:
            raise ValueError('测试点名称重复：' + name)
        seen.add(name)
        data = {}
        for key in ('input', 'output'):
            value = case.get(key)
            if isinstance(value, dict) and isinstance(value.get('ref'), str) and re.fullmatch(r'[0-9a-f]{64}', value['ref']):
                data[key] = {'ref': value['ref']}
            elif isinstance(value, str) and len(value.encode('utf-8')) <= MAX_TEST_FILE:
                data[key] = value
            else:
                raise ValueError('测试数据须为 UTF-8 文本，单文件不超过 64 MiB')
        item = dict(name=name, **data, weight=number(case.get('weight', 1), 0, 10000, '权重', True))
        if case.get('time_ms') is not None:
            item['time_ms'] = number(case['time_ms'], 100, 30000, '测试点时间限制', True)
        if case.get('memory_mb') is not None:
            item['memory_mb'] = number(case['memory_mb'], 32, 2048, '测试点内存限制', True)
        out.append(item)
    if not sum(case['weight'] for case in out):
        raise ValueError('测试点总权重须大于 0')
    checker = body.get('checker', '')
    if not isinstance(checker, str) or len(checker.encode('utf-8')) > MAX_SOURCE_FILE:
        raise ValueError('SPJ 源码过大')
    if mode in ('spj', 'testlib') and not checker.strip():
        raise ValueError('SPJ 模式需要 C++ checker 源码')
    io_mode = body.get('io_mode', 'stdio')
    if io_mode not in ('stdio', 'file'):
        raise ValueError('未知输入输出方式')
    input_file = body.get('input_file') or ident + '.in'
    output_file = body.get('output_file') or ident + '.out'
    for filename in (input_file, output_file):
        if not isinstance(filename, str) or not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}', filename):
            raise ValueError('输入输出文件名须为普通英文文件名，不能含路径')
    if input_file == output_file:
        raise ValueError('输入与输出文件名不能相同')
    return dict(io_mode=io_mode, input_file=input_file, output_file=output_file, id=ident, title=plain(body.get('title'), '题目名称', 100), mode=mode,
                score=number(body.get('score', 100), 1, 10000, '满分', True),
                time_ms=number(body.get('time_ms', 1000), 100, 30000, '时间限制', True),
                memory_mb=number(body.get('memory_mb', 256), 32, 2048, '内存限制', True),
                cases=out, checker=checker)


def submissions(files, problem_ids, layout="auto", strict_unknown=True):
    if layout not in ("auto", "csp", "legacy"):
        raise ValueError("未知提交目录格式")
    if not isinstance(strict_unknown, bool):
        raise ValueError('未配置题目检查选项格式错误')
    if not isinstance(files, list) or not 1 <= len(files) <= 2000:
        raise ValueError('每次导入 1–2000 份源码')
    rows, seen = [], set()
    for item in files:
        name = item.get('path', '').replace('\\', '/')
        path = PurePosixPath(name)
        # Extra .cpp files may appear anywhere in a student's folder.
        if path.suffix.lower() != '.cpp':
            raise ValueError('只支持 .cpp 源码：' + name)
        ident = path.stem
        if ident not in problem_ids:
            if strict_unknown:
                raise ValueError('未配置题目 ' + ident + '，请先配置题目')
            continue
        if path.is_absolute() or ':' in name or '..' in path.parts or len(path.parts) < 2:
            raise ValueError('目录应为 学生/题目.cpp：' + name)
        nested = layout == 'csp' or (layout == 'auto' and path.parent.name == ident)
        if nested:
            if len(path.parts) < 3 or path.parent.name != ident or path.suffix != '.cpp':
                raise ValueError('CSP/NOIP 目录应为 准考证号/题目/题目.cpp，名称区分大小写：' + name)
            student = plain(path.parent.parent.name, '准考证号或学生姓名', 100)
        else:
            student = plain(path.parent.name, '学生姓名', 100)
        key = (student, ident)
        if key in seen:
            raise ValueError('同一次导入存在重复提交：' + student + '/' + ident)
        seen.add(key)
        source = item.get('source')
        if not isinstance(source, str) or len(source.encode('utf-8')) > MAX_SOURCE_FILE:
            raise ValueError('源码须为 UTF-8 文本且不超过 1 MiB')
        rows.append(dict(student=student, problem=ident, source=source))
    return rows
