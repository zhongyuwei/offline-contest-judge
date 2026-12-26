"""Read Hydro archives into temporary, contest-local files before committing."""
import re
import stat
import tempfile
import zipfile
import zlib
from decimal import Decimal
from pathlib import Path, PurePosixPath

from . import validation
from .assets import Assets, CHUNK, MAX_SOURCE_FILE, MAX_TEST_FILE
from .vendor import yaml

MAX_ARCHIVE = 2 * 1024**3
MAX_EXPANDED = 4 * 1024**3
CONFIGS = ('config.yaml', 'config.yml')
METADATA = ('problem.yaml', 'problem.yml')
MODES = {'default': 'hydro', 'strict': 'hydro_strict', 'testlib': 'testlib', 'hustoj': 'spj'}


class ConfigLoader(yaml.SafeLoader):
    # Keep identifiers, filenames, and decimal quantities as written. YAML 1.1
    # would otherwise turn values such as "on" and "001" into bools or integers.
    yaml_implicit_resolvers = {
        key: [(tag, pattern) for tag, pattern in rules if tag == 'tag:yaml.org,2002:null']
        for key, rules in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent) or len(self.states) > 40:
            raise ValueError('配置包含 YAML 别名或嵌套过深')
        node = super().compose_node(parent, index)
        if node.tag not in ('tag:yaml.org,2002:' + name for name in ('map', 'seq', 'str', 'null')):
            raise ValueError('不支持的 YAML 标签')
        return node

    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node)
            if not isinstance(key, str) or key in result:
                raise ValueError('配置字段无效或重复：' + str(key))
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def read_config(archive, files, names):
    matches = [f for path, f in files.items() if path.lower() in names]
    if len(matches) > 1:
        raise ValueError('存在多份配置文件：' + names[0])
    if not matches:
        return {}
    info = matches[0]
    if info.file_size > MAX_SOURCE_FILE:
        raise ValueError('配置文件超过 1 MiB：' + info.filename)
    try:
        body = yaml.load(archive.read(info).decode('utf-8-sig'), Loader=ConfigLoader)
    except (yaml.YAMLError, UnicodeDecodeError, RecursionError) as exc:
        mark = getattr(exc, 'problem_mark', None)
        line = f'第 {mark.line + 1} 行' if mark else ''
        raise ValueError(f'{info.filename} {line} 不是有效的 UTF-8 YAML 配置') from exc
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise ValueError('配置文件应为键值表：' + info.filename)
    return body


def archive_files(archive):
    files = {}
    total = 0
    for entry in archive.infolist():
        name = entry.orig_filename
        parts = name.rstrip('/').split('/')
        if (any(p in ('', '.', '..') for p in parts) or '\\' in name or ':' in name
                or any(ord(c) < 32 for c in name) or stat.S_ISLNK(entry.external_attr >> 16)):
            raise ValueError('ZIP 包含不安全的路径：' + name)
        if entry.is_dir() or '__MACOSX' in parts or parts[-1] == '.DS_Store' or parts[-1].startswith('._'):
            continue
        if entry.flag_bits & 1:
            raise ValueError('不支持加密 ZIP')
        if name in files:
            raise ValueError('ZIP 内存在重复文件：' + name)
        total += entry.file_size
        if total > MAX_EXPANDED:
            raise ValueError('ZIP 解压后超过 4 GiB，请拆分题目包')
        files[name] = entry
    return files


def natural_key(name):
    return [int(part) if part.isascii() and part.isdigit() else part.lower()
            for part in re.split(r'([0-9]+)', name)]


def directories(files):
    """Yield the metadata and the testdata namespace for each problem."""
    roots = {str(PurePosixPath(path).parent) for path in files if PurePosixPath(path).name.lower() in METADATA}
    if roots:
        for folder in sorted(roots, key=natural_key):
            prefix = '' if folder == '.' else folder + '/'
            meta = {n[len(prefix):]: f for n, f in files.items() if n.startswith(prefix)}
            data = {n[len('testdata/'):]: f for n, f in meta.items() if n.startswith('testdata/')}
            if not data:
                raise ValueError(f'{folder} 缺少 testdata 目录或测试文件')
            yield folder, meta, data
        return
    configs = {str(PurePosixPath(path).parent) for path in files if PurePosixPath(path).name.lower() in CONFIGS}
    if not configs:
        inputs = [PurePosixPath(n) for n in files if re.search(r'\.in(?:\d+|\.txt)?$|input\d+\.txt$', n, re.I)]
        if not inputs:
            raise ValueError('找不到 Hydro 题目配置或 .in 测试文件')
        configs = {str(p.parent) for p in inputs}
    for folder in sorted(configs, key=natural_key):
        prefix = '' if folder == '.' else folder + '/'
        yield folder, {}, {n[len(prefix):]: f for n, f in files.items() if n.startswith(prefix)}


def quantity(value, kind):
    units = {'time': {'': 1, 'ms': 1, 's': 1000}, 'memory': {
        '': 1, 'm': 1, 'mb': 1, 'mib': 1, 'g': 1024, 'gb': 1024, 'gib': 1024,
        'k': Decimal(1) / 1024, 'kb': Decimal(1) / 1024, 'kib': Decimal(1) / 1024}}
    match = re.fullmatch(r'([0-9]+(?:\.[0-9]+)?|\.[0-9]+)\s*([a-z]*)', str(value).strip().lower())
    if not match or match[2] not in units[kind]:
        raise ValueError(f'无法识别 {kind} 限制：{value}')
    amount = Decimal(match[1]) * units[kind][match[2]]
    if amount != amount.to_integral_value() or amount > 30000:
        raise ValueError(f'{kind} 无法转换成有效的整数毫秒或 MiB：{value}')
    return int(amount)


def limits(config, defaults):
    result = dict(defaults)
    for field, key in [('time', 'time_ms'), ('memory', 'memory_mb')]:
        if config.get(field) is not None:
            result[key] = quantity(config[field], field)
    return result


def automatic_cases(files, no_output):
    pairs = []
    for path in sorted(files, key=natural_key):
        match = re.fullmatch(r'(.*[0-9])\.in(\.txt)?', path, re.I)
        numbered = re.fullmatch(r'(.*)\.in(\d+)', path, re.I)
        if match:
            base, txt = match.groups()
            if re.search(r'\d+[-_]\d+$', base):
                raise ValueError(f'{path} 可能属于捆绑子任务，请在配置中明确列出测试点')
            options = [f'{base}.{ext}{txt or ""}' for ext in ('out', 'ans', 'OUT', 'ANS')]
        elif numbered:
            base, number = numbered.groups()
            options = [f'{base}.{ext}{number}' for ext in ('out', 'ou', 'OUT', 'OU')]
        elif re.fullmatch(r'input\d+\.txt', path, re.I):
            options = ['output' + path[5:], 'OUTPUT' + path[5:]]
        else:
            continue
        outputs = ['/dev/null'] if no_output else [name for name in options if name in files]
        if len(outputs) != 1:
            raise ValueError(f'{path} 缺少对应答案或存在多个候选答案')
        pairs.append(dict(input=path, output=outputs[0]))
    if not pairs:
        raise ValueError('找不到可配对的编号测试点，请检查 config.yaml 和输入、答案文件')
    return pairs


def assign_scores(items, total):
    """Fill omitted scores in order, giving the remainder to the last points."""
    scores = [validation.number(item.get('score') or 0, 0, 10000, '分值', True) for item in items]
    missing = scores.count(0)
    if missing:
        remaining = total - sum(scores)
        if remaining < 0:
            raise ValueError('已配置分值超过总分')
        base, extra = divmod(remaining, missing)
        for index, value in enumerate(scores):
            if not value:
                scores[index] = base + int(missing <= extra)
                missing -= 1
    return scores


def mappings(value, label):
    if not isinstance(value, list) or not value or not all(isinstance(item, dict) for item in value):
        raise ValueError(label + ' 应为非空列表')
    return value


def case_specs(config, files, defaults):
    for key in ('cases', 'subtasks'):
        if config.get(key) is not None and not isinstance(config[key], list):
            raise ValueError(key + ' 应为列表')
    if config.get('cases'):
        groups = [dict(type='sum', cases=config['cases'])]
    elif config.get('subtasks'):
        groups = mappings(config['subtasks'], 'subtasks')
    else:
        groups = [dict(type='sum', cases=automatic_cases(files, config.get('noOutputFile') == 'true'))]
    if all('id' in group for group in groups):
        groups = sorted(groups, key=lambda group: validation.number(group['id'], 0, 1000000, '子任务编号', True))
    specs = []
    for group, score in zip(groups, assign_scores(groups, 100)):
        cases = mappings(group.get('cases'), 'cases')
        mode = group.get('type', 'min')
        if group.get('if') or mode not in ('sum', 'min', 'max') or (mode != 'sum' and len(cases) != 1):
            raise ValueError('暂不支持有依赖或捆绑计分的子任务，请使用独立测试点或 sum 分组')
        if len(specs) + len(cases) > 500:
            raise ValueError('每题最多 500 个测试点')
        if all('id' in case for case in cases):
            cases = sorted(cases, key=lambda case: validation.number(case['id'], 0, 1000000, '测试点编号', True))
        weights = assign_scores(cases, score)
        if group.get('score') and sum(weights) != score:
            raise ValueError('测试点分值之和与分组分值不一致')
        group_limits = limits(group, defaults)
        for case, weight in zip(cases, weights):
            if case.get('if'):
                raise ValueError('暂不支持有依赖的测试点')
            overrides = {k: v for k, v in limits(case, group_limits).items() if v != defaults[k]}
            specs.append(dict(input=case.get('input'), output=case.get('output'), weight=weight, **overrides))
    return specs


def checker_source(archive, files, config):
    kind = config.get('checker_type') or 'default'
    if not isinstance(kind, str) or kind not in MODES:
        raise ValueError('暂不支持此 checker_type：' + str(kind))
    checker = config.get('checker')
    if kind in ('default', 'strict'):
        if checker:
            raise ValueError('配置了 checker，但未指定支持的 checker_type')
        return MODES[kind], '', ''
    if isinstance(checker, dict):
        lang = checker.get('lang') or 'auto'
        if lang not in ('auto', 'cc', 'cpp', 'c++', 'cc.cc17', 'cpp17', 'cc.cc14', 'cc.cc20'):
            raise ValueError('只支持 C++ checker')
        checker = checker.get('file')
    if not isinstance(checker, str) or not checker.lower().endswith(('.cc', '.cpp', '.cxx')):
        raise ValueError('请提供包内的 C++ checker 源码（.cc 或 .cpp）')
    if checker not in files:
        raise ValueError('缺少 checker 文件：' + checker)
    info = files[checker]
    if info.file_size > MAX_SOURCE_FILE:
        raise ValueError('checker 超过 1 MiB')
    try:
        source = archive.read(info).decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise ValueError('checker 源码须为 UTF-8 文本：' + checker) from exc
    if kind == 'testlib' and re.search(r'\bquitp\s*\(', source):
        raise ValueError('暂不支持 testlib 的 quitp 部分分')
    if re.search(r'^\s*#\s*include\s*"(?!testlib\.h")', source, re.M):
        raise ValueError('checker 依赖额外的本地头文件，请使用独立的 C++ 源码')
    return MODES[kind], source, checker


def local_name(meta, filename, archive_name, folder, index):
    name = re.sub(r'(?i)\s*testdata(?:\s*\(\d+\))?$', '', Path(archive_name).stem).strip()
    if folder not in ('.', 'testdata') and not meta:
        name = PurePosixPath(folder).name if not folder.endswith('/testdata') else PurePosixPath(folder).parent.name
    pid = meta.get('pid') or ''
    title = meta.get('title') or meta.get('name') or re.sub(r'^\d+\s+', '', name) or filename
    if not title:
        title = '题目 ' + str(index)
    for suggestion in (filename, pid, name.split(' ', 1)[0], folder):
        if not isinstance(suggestion, str) or not suggestion:
            continue
        if suggestion.isascii() and suggestion.isdigit():
            suggestion = 'P' + suggestion
        if re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,39}', suggestion):
            return suggestion, title
    return 'problem_' + str(index), title


def read_problem(archive, folder, meta_files, files, archive_name, index, assets):
    meta = read_config(archive, meta_files, METADATA)
    config = read_config(archive, files, CONFIGS)
    if (config.get('type') or 'default') != 'default':
        raise ValueError('暂不支持此题型：' + str(config['type']))
    for key in ('interactor', 'manager', 'multi_pass', 'user_extra_files', 'judge_extra_files',
                'time_limit_rate', 'memory_limit_rate', 'redirect', 'answers', 'num_processes'):
        if config.get(key) and config[key] not in ('false', 'False', '0'):
            raise ValueError('暂不支持评测配置：' + key)
    if any(n.lower() == 'config.ini' for n in files) and not config:
        raise ValueError('请将 config.ini 转为 config.yaml 后导入')
    filename = config.get('filename') or ''
    if not isinstance(filename, str):
        raise ValueError('filename 应为文件名')
    ident, title = local_name(meta, filename, archive_name, folder, index)
    defaults = limits(config, dict(time_ms=1000, memory_mb=256))
    mode, checker, checker_name = checker_source(archive, files, config)
    if config.get('noOutputFile') == 'true' and mode != 'testlib':
        raise ValueError('noOutputFile 仅支持 testlib checker')
    specs = case_specs(config, files, defaults)
    refs = {}
    cases = []
    names = set()
    for case_number, spec in enumerate(specs, 1):
        source = spec['input']
        if not isinstance(source, str) or source not in files:
            raise ValueError('缺少输入文件：' + str(source))
        name = re.sub(r'\.in(?:\.txt)?$', '', PurePosixPath(source).name, flags=re.I)
        if name in names:
            name = f'{name}_{case_number}'
        names.add(name)
        case = dict(spec, name=name)
        for field in ('input', 'output'):
            name = spec[field]
            if field == 'output' and mode == 'testlib' and (name == '/dev/null' or (
                    not name and config.get('noOutputFile') == 'true')):
                case[field] = ''
                continue
            if not isinstance(name, str) or name not in files:
                raise ValueError(f'{source} 缺少{("输入" if field == "input" else "答案")}文件：{name}')
            if name not in refs:
                entry = files[name]
                if entry.file_size > MAX_TEST_FILE:
                    raise ValueError(f'{name} 超过 64 MiB')
                with archive.open(entry) as stream:
                    refs[name] = assets.upload(stream, entry.file_size)['ref']
                    if stream.read(1):
                        raise ValueError(f'{name} 的文件长度不符')
            case[field] = {'ref': refs[name]}
        cases.append(case)
    body = dict(id=ident, title=title, mode=mode, checker=checker, score=sum(c['weight'] for c in cases),
                io_mode='file' if filename else 'stdio', cases=cases, **defaults)
    if filename:
        body.update(input_file=filename + '.in', output_file=filename + '.out')
    problem = validation.problem(body)
    summary = {k: problem[k] for k in ('id', 'title', 'mode', 'score', 'time_ms', 'memory_mb', 'io_mode')}
    summary.update(pid=meta.get('pid') or '', filename=filename, checker=checker_name, case_count=len(cases),
                   overrides=sum('time_ms' in c or 'memory_mb' in c for c in cases))
    return problem, summary


class Draft:
    """A fully validated archive. Only its summary is returned to the browser."""

    def __init__(self, store, stream, length, name):
        if not 0 < length <= MAX_ARCHIVE:
            raise ValueError('请选择非空 ZIP 文件，单包不超过 2 GiB')
        self.store = store
        self.temp = tempfile.TemporaryDirectory(prefix='.hydro-', dir=Path(store.path).parent)
        self.assets = Assets(Path(self.temp.name) / 'files')
        self.problems, self.summaries = [], []
        try:
            with tempfile.TemporaryFile(dir=self.temp.name) as raw:
                remaining = length
                while remaining:
                    chunk = stream.read(min(remaining, CHUNK))
                    if not chunk:
                        raise ValueError('ZIP 上传中断，请重新选择文件')
                    raw.write(chunk)
                    remaining -= len(chunk)
                with zipfile.ZipFile(raw) as archive:
                    for index, (folder, meta, files) in enumerate(directories(archive_files(archive)), 1):
                        try:
                            problem, summary = read_problem(archive, folder, meta, files, name, index, self.assets)
                        except ValueError as exc:
                            raise ValueError(f'{folder if folder != "." else name} · {exc}') from exc
                        self.problems.append(problem)
                        self.summaries.append(summary)
        except BaseException as exc:
            self.close()
            if isinstance(exc, (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, zlib.error)):
                raise ValueError('ZIP 损坏、校验失败或压缩格式不受支持') from exc
            raise

    def close(self):
        self.temp.cleanup()

    def edited(self, rows):
        if not isinstance(rows, list) or len(rows) != len(self.problems):
            raise ValueError('题目列表已变化，请重新选择 ZIP')
        result = []
        for problem, row in zip(self.problems, rows):
            ident = validation.problem_id(row.get('id'))
            title = validation.plain(row.get('title'), '题目名称', 100)
            result.append((dict(problem, id=ident, title=title), self.assets))
        return result
