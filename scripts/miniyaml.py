"""miniyaml -- tiny YAML-subset reader so the framework scripts need no third-party packages.

Supported (everything the framework's own config files use):
  * block mappings and block sequences (nested by indentation), sequences of mappings ("- key: v")
  * scalars: "double" / 'single' quoted, true/false/null/~, ints, floats, plain strings
  * inline collections:  []  {}  [a, b, "c d"]  {Story: 故事, "In Progress": 進行中}  (flat or nested)
  * block scalars  |  >  (returned as one string; folded style joins lines with spaces)
  * comments (#) outside quotes, blank lines, "---" start marker
NOT supported (raises ValueError rather than guessing): anchors/aliases, tags, multi-document files,
complex keys, tabs for indentation.
If PyYAML is installed it is NOT used on purpose: the same behaviour everywhere.
"""
import re


def loads(text):
    lines = _prepare(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"))
    if not lines:
        return None
    val, i = _node(lines, 0, lines[0][0])
    if i != len(lines):
        raise ValueError("unexpected content at line %d: %r" % (lines[i][2], lines[i][1]))
    return val


def load(path):
    with open(path, encoding="utf-8") as f:
        return loads(f.read())


def _strip_comment(s):
    q = None
    for i, ch in enumerate(s):
        if q:
            if ch == q and not (q == '"' and s[i - 1] == "\\"):
                q = None
        elif ch in "\"'":
            q = ch
        elif ch == "#" and (i == 0 or s[i - 1] in " \t"):
            return s[:i]
    return s


def _prepare(raw):
    """-> list of (indent, text, lineno); block-scalar bodies are folded into the key's text as ('|', [lines])."""
    out, i = [], 0
    while i < len(raw):
        ln = raw[i]
        if "\t" in ln[:len(ln) - len(ln.lstrip())]:
            raise ValueError("tab indentation at line %d" % (i + 1))
        body = _strip_comment(ln).rstrip()
        if not body.strip() or body.strip() == "---":
            i += 1
            continue
        indent = len(body) - len(body.lstrip())
        txt = body.strip()
        m = re.match(r"^(?:- )?(?:(?:\"[^\"]*\"|'[^']*'|[^\s:'\"][^:]*?)\s*:\s*)?([|>])[+-]?$", txt)
        if m and txt not in ("|", ">"):
            style = m.group(1)
            blk, j = [], i + 1
            while j < len(raw):
                nxt = raw[j]
                if nxt.strip() == "":
                    blk.append("")
                    j += 1
                    continue
                if len(nxt) - len(nxt.lstrip()) <= indent:
                    break
                blk.append(nxt)
                j += 1
            while blk and blk[-1] == "":
                blk.pop()
            base = min((len(b) - len(b.lstrip()) for b in blk if b.strip()), default=0)
            blk = [b[base:] if b.strip() else "" for b in blk]
            head = txt[:txt.rfind(style)].rstrip()
            out.append((indent, (head, style, blk), i + 1))
            i = j
            continue
        start, i = i, i + 1
        val = _value_part(txt)
        if val and val[0] in "\"'" and not _closed(val):            # multi-line quoted scalar: join until the quote closes
            while i < len(raw) and not _closed(val):
                val += " " + raw[i].strip()
                txt += " " + raw[i].strip()
                i += 1
        elif val and val[0] not in "[{|>":                   # multi-line plain scalar: deeper lines that are not entries
            while i < len(raw):
                nxt = _strip_comment(raw[i]).rstrip()
                if not nxt.strip() or len(nxt) - len(nxt.lstrip()) <= indent or nxt.strip().startswith("- ") \
                        or _split_key(nxt.strip()) is not None:
                    break
                txt += " " + nxt.strip()
                i += 1
        out.append((indent, txt, start + 1))
    return out


def _value_part(txt):
    t = txt[2:].strip() if txt.startswith("- ") else txt
    kv = _split_key(t)
    return (kv[1] if kv else t).strip()


def _closed(v):
    q = v[0]
    body = v[1:]
    if q == '"':
        return bool(re.search(r'(?<!\\)(?:\\\\)*"\s*$', body)) and len(v) > 1
    return v.count("'") % 2 == 0 and len(v) > 1


def _scalar(s):
    s = s.strip()
    if s == "" or s in ("~", "null", "Null", "NULL"):
        return None
    if s in ("true", "True", "TRUE"):
        return True
    if s in ("false", "False", "FALSE"):
        return False
    if len(s) >= 2 and s[0] == s[-1] == '"':
        return re.sub(r'\\(["\\nt])', lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), s[1:-1])
    if len(s) >= 2 and s[0] == s[-1] == "'":
        return s[1:-1].replace("''", "'")
    if s == "[]":
        return []
    if s == "{}":
        return {}
    if s.startswith("["):
        if not s.endswith("]"):
            raise ValueError("unterminated flow list: " + s)
        inner = s[1:-1].strip()
        return [_scalar(x) for x in _split_flow(inner)] if inner else []
    if s.startswith("{"):                       # flow mapping: {a: 1, "b c": two}; values are scalars or flow lists/maps
        if not s.endswith("}"):
            raise ValueError("unterminated flow mapping: " + s)
        res = {}
        for item in _split_flow(s[1:-1].strip()):
            kv = _split_key(item.strip())
            if kv is None:
                raise ValueError("bad flow mapping entry %r in %s" % (item.strip(), s))
            if kv[0] in res:
                raise ValueError("duplicate key %r in %s" % (kv[0], s))
            res[kv[0]] = _scalar(kv[1])
        return res
    if s[0] in "&*!":
        raise ValueError("unsupported YAML construct: " + s)
    if re.fullmatch(r"[-+]?\d+", s):
        return int(s)
    if re.fullmatch(r"[-+]?\d*\.\d+", s):
        return float(s)
    return s


def _split_flow(s):
    parts, cur, q, depth = [], "", None, 0
    for ch in s:
        if q:
            cur += ch
            if ch == q:
                q = None
        elif ch in "\"'":
            q = ch
            cur += ch
        elif ch in "[{":
            depth += 1; cur += ch
        elif ch in "]}":
            depth -= 1; cur += ch
        elif ch == "," and depth == 0:
            parts.append(cur); cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur)
    return parts


def _block_value(entry):
    head, style, blk = entry
    if style == "|":
        return "\n".join(blk) + "\n"
    paras, cur = [], []
    for b in blk:
        if b == "":
            paras.append(" ".join(cur)); cur = []
        else:
            cur.append(b)
    paras.append(" ".join(cur))
    return "\n".join(paras) + "\n"


def _split_key(txt):
    """'key: value' -> (key, value-text) honouring quoted keys; None if not a mapping entry."""
    m = re.match(r"""^("(?:[^"\\]|\\.)*"|'[^']*'|[^\s:'"][^:]*?)\s*:(?:\s+(.*))?$""", txt)
    if not m:
        return None
    k = m.group(1)
    if k[0] in "\"'":
        k = k[1:-1]
    return k, (m.group(2) or "")


def _text(e):
    return e[0] if isinstance(e, tuple) else e


def _node(lines, i, indent):
    ind, entry, ln = lines[i]
    txt = _text(entry)
    if txt == "-" or txt.startswith("- "):
        return _seq(lines, i, ind)
    if _split_key(txt) is not None:
        return _map(lines, i, ind)
    if isinstance(entry, tuple):
        raise ValueError("unexpected block scalar at line %d" % ln)
    return _scalar(txt), i + 1


def _map(lines, i, indent):
    res = {}
    while i < len(lines) and lines[i][0] == indent:
        ind, entry, ln = lines[i]
        txt = _text(entry)
        if txt.startswith("- ") or txt == "-":
            break
        kv = _split_key(txt)
        if kv is None:
            raise ValueError("expected 'key: value' at line %d: %r" % (ln, txt))
        k, rest = kv
        if k in res:
            raise ValueError("duplicate key %r at line %d" % (k, ln))
        if isinstance(entry, tuple):
            res[k] = _block_value(entry)
            i += 1
        elif rest.strip() == "":
            if i + 1 < len(lines) and (lines[i + 1][0] > indent or (lines[i + 1][0] == indent and _text(lines[i + 1][1]).startswith("- "))):
                child = lines[i + 1][0]
                res[k], i = _node(lines, i + 1, child)
            else:
                res[k] = None
                i += 1
        else:
            res[k] = _scalar(rest)
            i += 1
    if i < len(lines) and lines[i][0] > indent:
        raise ValueError("bad indentation at line %d" % lines[i][2])
    return res, i


def _seq(lines, i, indent):
    res = []
    while i < len(lines) and lines[i][0] == indent and (_text(lines[i][1]) == "-" or _text(lines[i][1]).startswith("- ")):
        ind, entry, ln = lines[i]
        if isinstance(entry, tuple):                      # "- |" block scalar item
            res.append(_block_value(entry)); i += 1; continue
        body = entry[2:].strip() if entry != "-" else ""
        if body == "":
            if i + 1 < len(lines) and lines[i + 1][0] > indent:
                v, i = _node(lines, i + 1, lines[i + 1][0]); res.append(v)
            else:
                res.append(None); i += 1
        elif _split_key(body) is not None and not body.startswith(("[", "{", '"', "'")) or (
                _split_key(body) is not None and body[0] in "\"'" and re.match(r"""^("[^"]*"|'[^']*')\s*:(\s|$)""", body)):
            # "- key: v" starts a mapping whose further keys are indented to the column after "- "
            col = indent + 2 + (len(entry[1:]) - len(entry[1:].lstrip()) - 1)
            sub = [(col, body, ln)]
            j = i + 1
            while j < len(lines) and lines[j][0] >= col:
                sub.append(lines[j]); j += 1
            v, k = _map(sub, 0, col)
            if k != len(sub):
                raise ValueError("bad indentation near line %d" % sub[k][2])
            res.append(v)
            i = j
        else:
            res.append(_scalar(body)); i += 1
    return res, i
