"""Bounded local source inspection. Never import or execute the inspected files."""
import ast
import heapq
import os
from pathlib import Path
import re

SKIP = {'node_modules', 'data', 'outputs', 'venv', 'vendor', 'dist', 'build', 'target',
        'coverage', '__pycache__', 'secrets', 'env'}
CODE = {'.py', '.js', '.jsx', '.mjs', '.ts', '.tsx', '.css', '.rs', '.go', '.java', '.kt', '.html', '.md'}


def _visible(path):
    return not (path.name.startswith('.') or path.name.casefold() in SKIP or path.is_symlink()
                or getattr(path, 'is_junction', lambda: False)())


def files(root, suffixes):
    if not root.is_dir():
        raise ValueError('Папка проекта недоступна. Проверьте путь.')
    total = count = 0
    for directory, dirs, names in os.walk(root):
        base = Path(directory)
        dirs[:] = sorted(d for d in dirs if _visible(base / d))
        count += len(names) + len(dirs)
        if count > 25000:
            raise ValueError('Слишком много файлов. Подключите отдельный каталог.')
        for name in sorted(names):
            path = base / name
            if path.suffix not in suffixes or not _visible(path) or not path.is_file():
                continue
            if not path.resolve().is_relative_to(root) or path.stat().st_size > 500000:
                continue
            try:
                text = path.read_text(encoding='utf-8-sig')
            except (OSError, UnicodeError):
                continue
            total += len(text)
            if total > 25_000_000:
                raise ValueError('Проект слишком большой для одного анализа. Выберите подпапку.')
            yield path.relative_to(root).as_posix(), text


def excerpts(root, query):
    terms = set(re.findall(r'\w{2,}', query.casefold()))
    if not terms:
        raise ValueError('Укажите слово или имя функции длиной от двух символов.')
    best = []
    for path, text in files(root, CODE):
        lines = text.splitlines()
        for start in range(0, len(lines), 32):
            block = '\n'.join(lines[start:start+32])
            folded = block.casefold()
            matches = [(len(term), folded.find(term)) for term in terms if term in folded]
            if not matches:
                continue
            size, pos = max(matches, key=lambda pair: (pair[0], -pair[1]))
            offset = max(0, pos - 380)
            score = sum(length ** 2 for length, _ in matches) + size
            line = start + 1 + block[:offset].count('\n')
            heapq.heappush(best, (score, path, line, block[offset:offset+1200]))
            if len(best) > 3:
                heapq.heappop(best)
    return [{'id': idx, 'path': path, 'line': line, 'text': text}
            for idx, (_, path, line, text) in enumerate(sorted(best, reverse=True), 1)]


def _references(tree, package):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                yield node.lineno, [item.name]
        if isinstance(node, ast.ImportFrom) and node.level <= len(package) + 1:
            prefix = package[:len(package)+1-node.level] if node.level else []
            base = '.'.join(prefix + ([node.module] if node.module else []))
            for item in node.names:
                yield node.lineno, ['.'.join(filter(None, (base, item.name))), base]


def architecture(root):
    modules, nodes, references, skipped = {}, {}, [], []
    for path, code in files(root, {'.py'}):
        try:
            tree = ast.parse(code)
        except (SyntaxError, RecursionError):
            skipped.append(path)
            continue
        parts = path[:-3].split('/')
        module = '.'.join(parts[:-1] if parts[-1] == '__init__' else parts)
        modules[module] = path
        nodes[path] = [{'name': item.name, 'line': item.lineno} for item in ast.walk(tree)
                       if isinstance(item, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))][:200]
        references.extend((path, line, names) for line, names in _references(tree, parts[:-1]))
        if len(nodes) > 3000 or len(references) > 50000:
            raise ValueError('Для схемы выберите меньший каталог.')
    links = {}
    for source, line, names in references:
        target = next((modules[n] for n in names if n and n in modules), None)
        if target and target != source:
            links.setdefault((source, target), {'source': source, 'target': target, 'line': line})
    return {'nodes': nodes, 'links': list(links.values()), 'skipped': skipped}
