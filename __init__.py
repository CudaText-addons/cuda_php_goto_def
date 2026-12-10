import os
import re
import configparser

from cudatext import *

INI_FILE = 'cuda_php_goto_def.ini'
PHP_EXTS = ('.php',)

RE_CLASS_DECL = re.compile(
    r'(?:^|\s)(?:(?:abstract|final)\s+)*(class|interface|trait|enum)\s+([A-Za-z_]\w*)',
    re.M)
RE_ANY_FUNC = re.compile(r'\bfunction\s+&?\s*([A-Za-z_]\w*)\s*\(')
RE_USE = re.compile(r'^\s*use\s+([\w\\]+)(?:\s+as\s+(\w+))?\s*;', re.M)

def _cfg(key, default):
    try:
        cp = configparser.ConfigParser()
        cp.read(os.path.join(app_path(APP_DIR_SETTINGS), INI_FILE))
        return cp.get('op', key, fallback=str(default)).strip()
    except Exception:
        return str(default)

def _subdirs():
    return _cfg('subdirs', '1').lower() in ('1', 'true', 'yes')

def _ignored():
    return set(x.strip() for x in _cfg('ignore', 'vendor,.git,node_modules').split(',') if x.strip())

def _max_files():
    try:
        return int(_cfg('max_files', '3000'))
    except ValueError:
        return 3000

def _idchar(c):
    return c == '_' or c.isalnum()

def _line_col(text, pos):
    ln = text.count('\n', 0, pos)
    col = pos - (text.rfind('\n', 0, pos) + 1)
    return ln, col

def _read(path):
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            return f.read()
    except OSError:
        return ''

def _brace_end(text, i):
    depth = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1

def _class_blocks(text):
    out = []
    for m in RE_CLASS_DECL.finditer(text):
        b = text.find('{', m.end())
        if b == -1:
            continue
        e = _brace_end(text, b)
        if e == -1:
            e = len(text)
        out.append((m.group(2), m.start(), b, e))
    return out

def _enclosing_class(text, pos):
    best = None
    for name, s, b, e in _class_blocks(text):
        if s <= pos <= e:
            best = name
    return best

def _parent_class(text, name):
    m = re.search(r'\bclass\s+' + re.escape(name) + r'\s+extends\s+([A-Za-z_]\w*)', text)
    return m.group(1) if m else None

def _guess_var_class(text, var):
    last = None
    for mm in re.finditer(re.escape(var) + r'\s*=\s*new\s+(?:static\s+)?\\?([A-Za-z_]\w*)', text):
        last = mm
    return last.group(1) if last else None

def _find_member_positions(text, cls, member):
    res = []
    for name, s, b, e in _class_blocks(text):
        if name != cls:
            continue
        seg, off = text[s:e], s
        pats = (
            ('method', re.compile(r'\bfunction\s+&?\s*' + re.escape(member) + r'\s*\(')),
            ('constant', re.compile(r'\bconst\s+' + re.escape(member) + r'\b')),
            ('property', re.compile(
                r'\b(?:public|protected|private|var|static)(?:\s+\w+)*\s+\$' + re.escape(member) + r'\b')),
        )
        for lbl, rx in pats:
            for mm in rx.finditer(seg):
                ln, col = _line_col(text, off + mm.start())
                res.append((ln, col, lbl))
    return res

def _prop_assign_positions(text, member):
    res = []
    for m in re.finditer(r'\$this\s*->\s*' + re.escape(member) + r'\s*=(?!=)', text):
        ln, col = _line_col(text, m.start())
        res.append((ln, col, 'свойство'))
    return res

def _project_root(start):
    d = start
    for _ in range(15):
        if not d or d == os.path.dirname(d):
            break
        if os.path.isfile(os.path.join(d, 'composer.json')) or \
           os.path.isdir(os.path.join(d, '.git')):
            return d
        d = os.path.dirname(d)
    return start

class _Index:
    def __init__(self):
        self.classes = {}
        self.funcs = {}
        self.cache = {}

def _collect_files(root, recursive, ignore, max_files):
    files = []
    if recursive:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in ignore and not d.startswith('.')]
            for fn in sorted(filenames):
                if fn.endswith(PHP_EXTS):
                    files.append(os.path.join(dirpath, fn))
                    if len(files) >= max_files:
                        return files
    else:
        try:
            for fn in sorted(os.listdir(root)):
                if fn.endswith(PHP_EXTS):
                    files.append(os.path.join(root, fn))
        except OSError:
            pass
    return files

def _build_index(root):
    idx = _Index()
    maxsize = 2 * 1024 * 1024
    try:
        maxsize = int(_cfg('max_file_size', str(maxsize)))
    except ValueError:
        pass
    for path in _collect_files(root, _subdirs(), _ignored(), _max_files()):
        try:
            if os.path.getsize(path) > maxsize:
                continue
        except OSError:
            continue
        text = _read(path)
        idx.cache[path] = text
        for m in RE_CLASS_DECL.finditer(text):
            ln, col = _line_col(text, m.start(2))
            idx.classes.setdefault(m.group(2), []).append((path, ln, col))
        for m in RE_ANY_FUNC.finditer(text):
            ln, col = _line_col(text, m.start(1))
            idx.funcs.setdefault(m.group(1), []).append((path, ln, col))
    return idx

class Command:
    def on_goto_def(self, ed_self):
        return self._do(ed_self)

    def run(self):
        return self._do(ed)

    def config(self):
        fn = os.path.join(app_path(APP_DIR_SETTINGS), INI_FILE)
        if not os.path.isfile(fn):
            with open(fn, 'w', encoding='utf-8') as f:
                f.write('[op]\n'
                        '; look for definitions in subdirectories (1/0)\n'
                        'subdirs=1\n'
                        '; directories that cannot be scanned\n'
                        'ignore=vendor,.git,node_modules\n'
                        '; maximum files in index\n'
                        'max_files=3000\n')
        file_open(fn)

    def _word_at_caret(self, ed):
        carets = ed.get_carets()
        if not carets:
            raise ValueError('no caret')
        x, y = carets[0][0], carets[0][1]
        line = ed.get_text_line(y)
        if line is None:
            raise ValueError('no line')
        if x >= len(line):
            x = len(line) - 1
        if x < 0 or not _idchar(line[x]):
            if x > 0 and _idchar(line[x - 1]):
                x -= 1
            else:
                raise ValueError('not on word')
        a = x
        while a > 0 and _idchar(line[a - 1]):
            a -= 1
        b = x
        while b + 1 < len(line) and _idchar(line[b + 1]):
            b += 1
        return line[a:b + 1], a, y

    def _context(self, ed_self, x, y, cur_text):
        lines = cur_text.split('\n')
        line = lines[y] if y < len(lines) else ''
        before = line[:x]
        pos = sum(len(l) + 1 for l in lines[:y]) + x
        enc = _enclosing_class(cur_text, pos)

        if re.search(r'(?:\?->|->)\s*$', before):
            m = re.search(r'(\$?\w+)\s*(?:\?->|->)\s*$', before)
            var = m.group(1) if m else ''
            if var == '$this' or var == '':
                return 'member', enc
            guessed = _guess_var_class(cur_text, var)
            return 'member', guessed  # None -> фолбэк на глобальный поиск

        m2 = re.search(r'([A-Za-z_]\w*)\s*::\s*$', before)
        if m2:
            cls = m2.group(1)
            if cls in ('self', 'static'):
                cls = enc
            elif cls == 'parent' and enc:
                cls = _parent_class(cur_text, enc)
            return 'static', cls

        if re.search(r'\bnew\s+(?:class\s*)?$', before) or \
           re.search(r'\b(?:extends|implements)\s*$', before) or \
           re.search(r'\bimplements\b.*,?[^,]*,\s*$', before) or \
           re.match(r'\s*use\s+', before):
            return 'class', None

        return 'func', None

    def _resolve(self, word, kind, cls, cur_path, idx):
        def prio(p):
            return 0 if (p and cur_path and
                         os.path.normcase(os.path.abspath(p)) ==
                         os.path.normcase(cur_path)) else 1

        hits = []

        if kind in ('member', 'static'):
            if cls:
                for p, ln, col in idx.classes.get(cls, []):
                    text = idx.cache.get(p) or _read(p)
                    for ln2, col2, lbl in _find_member_positions(text, cls, word):
                        hits.append((prio(p), p, ln2, col2, lbl))
                if not hits:  # класс есть, члена не нашли — ведём к классу
                    for p, ln, col in idx.classes.get(cls, []):
                        hits.append((prio(p), p, ln, col, 'класс ' + cls))
            if not hits:
                for p, ln, col in idx.funcs.get(word, []):
                    hits.append((prio(p), p, ln, col, 'функция'))
                if cur_path and idx.cache.get(cur_path):
                    for ln, col, lbl in _prop_assign_positions(idx.cache[cur_path], word):
                        hits.append((0, cur_path, ln, col, lbl))

        elif kind == 'class':
            for p, ln, col in idx.classes.get(word, []):
                hits.append((prio(p), p, ln, col, 'класс'))
            if not hits:
                for p, ln, col in idx.funcs.get(word, []):
                    hits.append((prio(p), p, ln, col, 'функция'))

        else:  # func
            for p, ln, col in idx.funcs.get(word, []):
                hits.append((prio(p), p, ln, col, 'функция'))
            if not hits:
                for p, ln, col in idx.classes.get(word, []):
                    hits.append((prio(p), p, ln, col, 'класс'))

        hits.sort(key=lambda t: (t[0], t[2]))
        out, seen = [], set()
        for h in hits:
            key = (h[1], h[2], h[3])
            if key not in seen:
                seen.add(key)
                out.append(h)
        return out

    def _jump(self, ed, path, ln, col, word):
        target = ed
        if path:
            cur = ed.get_prop(PROP_FN, '')
            if not cur or os.path.normcase(os.path.abspath(cur)) != \
                    os.path.normcase(os.path.abspath(path)):
                file_open(path)
                target = None
                try:
                    for h in ed_handles():
                        e = Editor(h)
                        fn = e.get_prop(PROP_FN, '')
                        if fn and os.path.normcase(os.path.abspath(fn)) == \
                                os.path.normcase(os.path.abspath(path)):
                            target = e
                            break
                except Exception:
                    pass
                if target is None:
                    target = ed
        if word:
            target.set_caret(col, ln, col + len(word), ln)
        else:
            target.set_caret(col, ln)
        target.focus()

    def _do(self, ed):
        try:
            word, x, y = self._word_at_caret(ed)
        except ValueError:
            msg_status('PHP Go to Definition: no identifier under the carriage')
            return False

        fname = ed.get_prop(PROP_FN, '')
        cur_text = ed.get_text_all()
        cur_path = os.path.abspath(fname) if fname else None

        idx = _Index()
        idx.cache[cur_path] = cur_text
        for m in RE_CLASS_DECL.finditer(cur_text):
            ln, col = _line_col(cur_text, m.start(2))
            idx.classes.setdefault(m.group(2), []).append((cur_path, ln, col))
        for m in RE_ANY_FUNC.finditer(cur_text):
            ln, col = _line_col(cur_text, m.start(1))
            idx.funcs.setdefault(m.group(1), []).append((cur_path, ln, col))

        kind, cls = self._context(ed, x, y, cur_text)
        hits = self._resolve(word, kind, cls, cur_path, idx)

        if not hits and cur_path:
            root = _project_root(os.path.dirname(cur_path))
            idx = _build_index(root)
            if cur_path not in idx.cache:
                idx.cache[cur_path] = cur_text
                for m in RE_CLASS_DECL.finditer(cur_text):
                    ln, col = _line_col(cur_text, m.start(2))
                    idx.classes.setdefault(m.group(2), []).append((cur_path, ln, col))
                for m in RE_ANY_FUNC.finditer(cur_text):
                    ln, col = _line_col(cur_text, m.start(1))
                    idx.funcs.setdefault(m.group(1), []).append((cur_path, ln, col))
            hits = self._resolve(word, kind, cls, cur_path, idx)

        if not hits:
            msg_status('PHP Go to Definition: definition "%s" not found' % word)
            return True

        if len(hits) == 1:
            _, p, ln, col, lbl = hits[0]
            self._jump(ed, p, ln, col, word)
            return True

        items = ['%s   [%s, строка %d]' % (lbl, os.path.basename(p), ln + 1)
                 for (_, p, ln, col, lbl) in hits]
        r = dlg_menu(DMENU_LIST, items, caption='PHP Go to Definition: %s' % word)
        if r is None or r < 0:
            return True
        _, p, ln, col, lbl = hits[r]
        self._jump(ed, p, ln, col, word)
        return True
