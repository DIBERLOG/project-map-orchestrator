"""Independent, bounded local context packing. Never execute or import repository files.

Uses an ephemeral in-memory FTS5 index, or a deterministic lexical ranker if
FTS5 is not installed. No network, external process, embeddings, or disk index.
Text has complete UTF-8 lines with normalized LF separators, no trailing LF.
File hashes cover original bytes, including BOM and CRLF.
"""
from contextlib import closing
from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat


VERSION = "studio-context-1"
MAX_ENTRIES, MAX_FILE, MAX_TOTAL, MAX_CHUNKS = 25000, 500000, 24_000_000, 30000
CODE = frozenset(".py .js .jsx .cjs .mjs .ts .tsx .css .rs .go .java .kt .html .md .c .h .cpp .hpp .cs .swift .rb .php .sql .toml .yaml .yml".split())
SKIP = frozenset("""
data outputs out build dist vendor target coverage venv env node_modules __pycache__
secrets credentials keys certs certificates logs backups backup private fixtures-private
tmp temp cache caches artifacts generated site-packages packages-cache
""".split())
PRIVATE_NAME = re.compile(r"(?:^|[._\- ])(?:secrets?|credentials?|tokens?|passwords?|passwd|api[_\-]?keys?|private[_\-]?keys?|id_(?:rsa|ed25519)|service[_\-]?account|keyring|kubeconfig|keystore)(?:[._\- ]|$)", re.I)
PRIVATE_TEXT = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]*PRIVATE KEY|OPENSSH PRIVATE KEY)-----"
    r"|(?:gh[pousr]_|github_pat_|sk-(?:proj-|ant-)?|AKIA|ASIA|xox[baprs]-)[A-Za-z0-9_\-]{12,}"
    r"|\bBearer[ \t]+[A-Za-z0-9+/_.=\-]{12,}"
    r"|\beyJ[A-Za-z0-9_-]{9,}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{8,}"
    r"|\b[a-z][a-z0-9+.-]{0,20}://[^\s/:@]{1,120}:[^\s/@]{1,500}@"
    r"|(?:^|[\s'\"{,])(?:[\w.-]{0,64}[_\-.])?(?:pass(?:word|wd)?|secret|secret[_\-]?key|"
    r"api[_\-]?key|private[_\-]?key|(?:access|refresh|auth)[_\-]?token|token)"
    r"\s*['\"]?\s*[:=]\s*(?:['\"][^'\"\r\n]{3,}|[A-Za-z0-9+/_.=\-]{8,})",
    re.I | re.M)
FIELDS = ("id", "path", "line", "end_line", "sha256")
TOP = {"version","query","inventory_hash","source_hash","budget","metrics","sources"}


def sensitive_text(text):
    """Conservative local detector for common credential shapes; not a universal DLP."""
    return type(text) is not str or "\x00" in text or PRIVATE_TEXT.search(text) is not None


def _digest(obj):
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _anchor(root):
    root = Path(root)
    if (not root.is_absolute() or ".." in root.parts or str(root).startswith(("\\\\", "//"))
            or root == root.parent or root == Path.home()):
        raise ValueError("Выберите отдельную локальную папку проекта.")
    for p in (*reversed(root.parents), root):
        if _is_link(p.lstat()):
            raise ValueError("Ссылки на каталоги не индексируются.")
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise ValueError("Папка проекта недоступна.")
    return root


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _inside(root, path):
    rel = path.relative_to(root)
    current = root
    if _is_link(root.lstat()):
        return False
    for part in rel.parts:
        current = current / part
        if _is_link(current.lstat()):
            return False
    return True


def _read(root, path, limit, *, control=False):
    """Check all ancestors and opened file identity before reading any bytes."""
    a = path.lstat()
    if (_is_link(a) or not stat.S_ISREG(a.st_mode) or a.st_nlink != 1
            or a.st_size > limit or not _inside(root, path)):
        if control:
            raise ValueError("Невозможно безопасно прочитать правила исключения.")
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as f:
        opened = os.fstat(f.fileno())
        # Windows may report a different ctime through a handle vs a pathname.
        # Compare identity/size/mtime across views; compare ctime within each view.
        if _stamp(a)[:4] != _stamp(opened)[:4] or not _inside(root, path):
            raise ValueError("Файл изменился во время чтения.")
        raw = f.read(limit + 1)
        if (len(raw) != a.st_size or _stamp(os.fstat(f.fileno())) != _stamp(opened)
                or not _inside(root, path) or _stamp(path.lstat()) != _stamp(a)):
            raise ValueError("Файл изменился во время чтения.")
    return raw


def _control(root, path, base):
    raw = _read(root, path, 65536, control=True)
    rules = []
    for line in raw.decode("utf-8-sig").splitlines():
        # Negative rules never re-include a conservatively excluded source.
        if not line or line.startswith(("#", "!")):
            continue
        if len(line) > 512 or len(rules) >= 500 or "\0" in line:
            raise ValueError("Слишком большие правила исключения.")
        if line.startswith((r"\#", r"\!")):
            line = line[1:]
        # Keep escaped literal spaces; ambiguous escaped glob syntax fails closed.
        line = line.replace(r"\ ", "\x01").rstrip(" ").replace("\x01", " ")
        if "\\" in line:
            raise ValueError("Неоднозначное правило исключения; контекст не создан.")
        if "[[:" in line:
            raise ValueError("POSIX-класс в правиле исключения не поддерживается.")
        anchored = line.startswith("/")
        pattern = line.strip("/").casefold()
        if not pattern:
            continue
        # fnmatch treats slash conservatively; **/ can consume zero directories.
        pieces = pattern.split("**/")
        if len(pieces) > 5:
            raise ValueError("Слишком сложное правило исключения.")
        variants = {pieces[0]}
        for piece in pieces[1:]:
            variants = {prefix + optional + piece for prefix in variants for optional in ("", "**/")}
        rules.append((base, anchored or "/" in pattern, sorted(variants)))
    return rules


def _excluded(rel, name, rules):
    if (name.startswith(".") or name.casefold() in SKIP or PRIVATE_NAME.search(name)
            or name.casefold().endswith((".min.js", ".min.css", ".lock", ".bundle.js"))):
        return True
    for base, anchored, patterns in rules:
        local = rel[len(base):].lstrip("/").casefold()
        test = local if anchored else name.casefold()
        if any(fnmatchcase(test, pattern) for pattern in patterns):
            return True
    return False


def _words(text):
    # Preserve full identifiers as well as snake_case/camelCase pieces; unicode incl. Cyrillic.
    whole = re.findall(r"\w+", text)
    parts = re.findall(r"[^\W_]+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text))
    return {t.casefold() for t in whole + parts if 1 < len(t) <= 100}


def _documents(root, wanted=None):
    seen = total = 0
    controls = (".gitignore", ".ignore", ".studioignore")
    def visit(directory, inherited):
        nonlocal seen, total
        if not _inside(root, directory):
            raise ValueError("Папка изменилась во время поиска.")
        names = []
        with os.scandir(directory) as it:
            for ent in it:
                seen += 1
                if seen > MAX_ENTRIES:
                    raise ValueError("Слишком много объектов; выберите меньший проект.")
                names.append(ent.name)
        name_map = {name.casefold(): name for name in names}
        if directory != root and ".git" in name_map:
            return  # nested repositories define their own privacy boundary
        base = directory.relative_to(root).as_posix() if directory != root else ""
        rules = list(inherited)
        if directory == root and ".git" in name_map:
            git = directory / name_map[".git"]
            if not _inside(root, git) or not git.is_dir():
                raise ValueError("Внешние правила связанного Git worktree не читаются. Выберите отдельную копию.")
            info = git / "info"
            if os.path.lexists(info):
                if not _inside(root, info):
                    raise ValueError("Не удалось проверить исключения Git.")
                exclude = info / "exclude"
                if os.path.lexists(exclude):
                    rules.extend(_control(root, exclude, base))
        for filename in controls:
            if filename in name_map:
                rules.extend(_control(root, directory / name_map[filename], base))
        if len(rules) > 1000:
            raise ValueError("Слишком много правил исключения.")
        for name in sorted(names):
            rel = (base + "/" + name) if base else name
            if (len(rel) > 2048 or any(ord(char) < 32 or char in ":\\" for char in name)
                    or _excluded(rel, name, rules)):
                continue
            if wanted is not None and not any(p == rel or p.startswith(rel + "/") for p in wanted):
                continue
            path = directory / name
            info = path.lstat()
            if _is_link(info):
                continue
            if stat.S_ISDIR(info.st_mode):
                yield from visit(path, rules)
            elif stat.S_ISREG(info.st_mode) and path.suffix.casefold() in CODE and info.st_size <= MAX_FILE:
                # The read budget includes skipped binary and sensitive candidates.
                total += info.st_size
                if total > MAX_TOTAL:
                    raise ValueError("Контекст проекта слишком велик; выберите подпапку.")
                raw = _read(root, path, MAX_FILE)
                if raw is None:
                    continue
                try:
                    text = raw.decode("utf-8-sig")
                except UnicodeDecodeError:
                    continue
                if not sensitive_text(text):
                    yield rel, hashlib.sha256(raw).hexdigest(), text
    yield from visit(root, ())


def _lines(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.removesuffix("\n").split("\n") if text else []


def _chunks(lines):
    block, size, start = [], 0, 0
    for n, line in enumerate(lines, 1):
        if block and (len(block) >= 18 or size + 1 + len(line) > 1600):
            yield start, block
            block, size = [], 0
        if len(line) > 1600:
            continue  # never make up a partial source line
        if not block:
            start = n
        block.append(line)
        size += len(line) + 1
    if block:
        yield start, block


def _fts(db):
    try:
        db.execute("CREATE VIRTUAL TABLE idx USING fts5(words, filename, tokenize='unicode61')")
        return True
    except sqlite3.OperationalError as err:
        if "no such module" not in str(err).lower():
            raise
        return False


def _fit(block, terms, available):
    if len("\n".join(block)) <= available:
        return 0, len(block)
    # Choose the best complete-line window that fits, preferring lines with query hits.
    best = None
    ids = [_words(line) & terms for line in block]
    for i in range(len(block)):
        used, hits = 0, set()
        for j in range(i, len(block)):
            used += len(block[j]) + (j > i)
            if used > available:
                break
            hits.update(ids[j])
            key = (len(hits), used, -i, j + 1)
            if used > 0 and (best is None or key > best):
                best = key
    if best is None or (not best[0] and any(ids)):
        return None
    return -best[2], best[3]

def build_context(root, query, *, max_chars=6000, limit=8):
    """Build a reproducible snapshot; budgets measure only packed source characters."""
    if (type(query) is not str or not 1 <= len(query) <= 300 or sensitive_text(query)
            or not (terms := _words(query)) or len(terms) > 40):
        raise ValueError("Нужен безопасный запрос длиной до 300 символов.")
    if type(max_chars) is not int or not 1 <= max_chars <= 24000 or type(limit) is not int or not 1 <= limit <= 24:
        raise ValueError("Недопустимый бюджет контекста.")
    try:
        root = _anchor(root)
        inventory, chunks, docs, source_chars = [], 0, [], 0
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("PRAGMA temp_store=MEMORY")
            fts = _fts(db)
            for path, digest, text in _documents(root):
                inventory.append((path, digest))
                source_chars += len(text)
                path_terms = _words(path)
                path_matches = len(path_terms & terms)
                for start, block in _chunks(_lines(text)):
                    chunks += 1
                    if chunks > MAX_CHUNKS:
                        raise ValueError("Слишком много фрагментов; выберите меньший проект.")
                    words = _words("\n".join(block))
                    hits = len(words & terms)
                    if not (hits or path_matches):
                        continue
                    docs.append((path, digest, start, block, hits, path_matches, len((words | path_terms) & terms)))
                    if fts:
                        db.execute("INSERT INTO idx(rowid,words,filename) VALUES(?,?,?)",
                                   (len(docs), " ".join(sorted(words)), " ".join(sorted(path_terms))))
            ranks = {}
            if fts:
                match = " OR ".join('"' + word + '"' for word in sorted(terms))
                for rowid, rank in db.execute("SELECT rowid, bm25(idx,1.0,1.5) FROM idx WHERE idx MATCH ?", (match,)):
                    ranks[rowid - 1] = -rank
            order = sorted(range(len(docs)), key=lambda i: (
                -docs[i][6],
                -docs[i][4], -ranks.get(i, 0), -docs[i][5], docs[i][0], docs[i][2]))
        sources, packed = [], 0
        for i in order:
            path, digest, start, block, _, _, _ = docs[i]
            window = _fit(block, terms, max_chars - packed)
            if window is None:
                continue
            left, right = window
            text = "\n".join(block[left:right])
            if not text.strip():
                continue
            sources.append({"id": len(sources) + 1, "path": path, "line": start + left,
                            "end_line": start + right - 1, "sha256": digest, "text": text})
            packed += len(text)
            if len(sources) >= limit or packed >= max_chars:
                break
        inventory_hash = _digest([str(root), inventory])
        budget = {"max_chars": max_chars, "limit": limit}
        metrics = {"method": "fts5" if fts else "keyword", "files": len(inventory),
                   "chunks": chunks, "candidates": len(docs), "source_chars": source_chars,
                   "packed_chars": packed}
        source_hash = _digest([VERSION, query, budget, inventory_hash, sources])
        return {"version": VERSION, "query": query, "sources": sources, "source_hash": source_hash,
                "inventory_hash": inventory_hash, "budget": budget, "metrics": metrics}
    except (OSError, sqlite3.Error, UnicodeError, RecursionError):
        raise ValueError("Не удалось безопасно собрать текущий контекст.") from None


def citation_manifest(pack):
    """Return a fresh JSON-compatible metadata-only copy; reject opaque extra fields."""
    if type(pack) is not dict or set(pack) != TOP or type(pack["sources"]) is not list:
        raise ValueError("Неподдерживаемый манифест контекста.")
    if (type(pack["metrics"]) is not dict or set(pack["metrics"]) != {
            "method", "files", "chunks", "candidates", "source_chars", "packed_chars"}
            or type(pack["budget"]) is not dict or set(pack["budget"]) != {"max_chars", "limit"}):
        raise ValueError("Некорректные метрики контекста.")
    rows = []
    for row in pack["sources"]:
        if type(row) is not dict or set(row) not in (set(FIELDS), set(FIELDS) | {"text"}):
            raise ValueError("Некорректная ссылка на фрагмент.")
        rows.append({k: row[k] for k in FIELDS})
    return {**pack, "metrics": dict(pack["metrics"]), "budget": dict(pack["budget"]), "sources": rows}


def verify_context(root, pack):
    """Verify a full pack OR its metadata-only citation_manifest; False means do not release."""
    try:
        if type(pack) is not dict or type(pack.get("sources")) is not list or len(pack["sources"]) > 24:
            return False
        stored = citation_manifest(pack)
        if stored["version"] != VERSION:
            return False
        rebuilt = build_context(root, stored["query"], **stored["budget"])
        # Canonical serialization distinguishes True from 1, unlike Python dict equality.
        if _digest(stored) != _digest(citation_manifest(rebuilt)):
            return False
        return all("text" not in row or row["text"] == fresh["text"]
                   for row, fresh in zip(pack["sources"], rebuilt["sources"]))
    except (KeyError, OSError, TypeError, ValueError, RecursionError):
        return False


def verify_sources(root, rows):
    """Validate only these file citations, not inventory/ranking freshness. No model needed."""
    try:
        if type(rows) is not list or len(rows) > 24:
            return False
        wanted, ids = set(), set()
        for row in rows:
            if type(row) is not dict or set(row) not in (set(FIELDS), set(FIELDS) | {"text"}):
                return False
            ident, path, start, end, digest = (row[k] for k in FIELDS)
            if (type(path) is not str or not 1 <= len(path) <= 2048 or any(x in path for x in ("\\",":","\0"))
                    or any(p in ("",".","..") for p in path.split("/"))
                    or type(ident) is not int or not 1 <= ident <= 24 or ident in ids
                    or type(start) is not int or type(end) is not int or not 1 <= start <= end <= MAX_FILE+1
                    or end-start >= 18 or type(digest) is not str or not re.fullmatch(r"[a-f0-9]{64}", digest)):
                return False
            wanted.add(path)
            ids.add(ident)
        docs = {p: (digest, _lines(text)) for p, digest, text in _documents(_anchor(root), wanted)}
        for row in rows:
            digest, lines = docs[row["path"]]
            if digest != row["sha256"] or row["end_line"] > len(lines):
                return False
            text = "\n".join(lines[row["line"]-1:row["end_line"]])
            if not text.strip() or len(text) > 1600 or ("text" in row and row["text"] != text):
                return False
        return True
    except (KeyError, OSError, TypeError, ValueError, RecursionError):
        return False
