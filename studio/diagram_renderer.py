"""Offline Studio views of verified static imports. No parsing/execution of project code or shell calls.

Independent renderer with a project-local Diagram Design 2.6 profile from studio/web/theme.css.
One sheet is an explicitly bounded view, not a reconstruction of runtime architecture.
"""
from hashlib import sha256
from html import escape
import re
import unicodedata

MAX_NODES, MAX_EDGES, MAX_REFS = 3000, 12000, 12000
SHEET_NODES, SHEET_EDGES, UNRESOLVED_PER_PAGE, EVIDENCE_PER_EDGE = 8, 10, 8, 4
# Studio's own design system, not the skill's default palette or third-party assets.
PAPER, PANEL, BORDER, INK, SOFT, ACCENT, LINK = "#0d111a", "#141b28", "#303c50", "#eff4fd", "#aab8cf", "#ffa26c", "#94bfff"
_SHA = re.compile(r"[a-f0-9]{64}")


def _string(s, limit):
    if (type(s) is not str or not 1 <= len(s) <= limit or
            any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} or c == "\ufffd" for c in s)):
        raise ValueError("Invalid graph label.")
    return s


def _path(s):
    s = _string(s, 1024)
    if "\\" in s or ":" in s or any(part in {"", ".", ".."} for part in s.split("/")):
        raise ValueError("Expected a repository-relative path.")
    return s


def _sha(s):
    if type(s) is not str or not _SHA.fullmatch(s):
        raise ValueError("Invalid graph fingerprint.")
    return s


def _rows(data, key, limit):
    value = data.get(key)
    if type(value) is not list or len(value) > limit or any(type(x) is not dict for x in value):
        raise ValueError("Graph data exceeds the supported schema or size.")
    return value


def _clean(graph):
    if type(graph) is not dict:
        raise ValueError("Expected a bounded graph.")
    digest = _sha(graph.get("graph_hash"))
    nodes, edges, missing = {}, {}, []
    for row in _rows(graph, "nodes", MAX_NODES):
        key = _path(row.get("path"))
        if row.get("id") != key or key in nodes:
            raise ValueError("Invalid or duplicate module identity.")
        nodes[key] = {"id": key, "language": _string(row.get("language"), 48), "sha256": _sha(row.get("sha256"))}
    ref_count = 0

    def citation(row, src):
        number = row.get("line")
        if type(number) is not int or not 1 <= number <= 2**31 - 1 or row.get("sha256") != nodes[src]["sha256"]:
            raise ValueError("Invalid or mismatched import citation.")
        return number

    for row in _rows(graph, "edges", MAX_EDGES):
        key, src, dst = _sha(row.get("id")), _path(row.get("source")), _path(row.get("target"))
        if key in edges or src not in nodes or dst not in nodes:
            raise ValueError("Invalid or duplicate relationship.")
        refs = _rows(row, "evidence", MAX_REFS - ref_count)
        planned = "planned" in row
        if (planned and (row["planned"] is not True or refs)) or (not planned and not refs):
            raise ValueError("Observed imports require evidence; a proposed edge must not claim source evidence.")
        lines = []
        for ref in refs:
            if ref.get("path") != src:
                raise ValueError("Evidence must belong to the importing module.")
            lines.append(citation(ref, src))
        ref_count += len(lines)
        edges[key] = {"id": key, "source": src, "target": dst, "kind": _string(row.get("kind"), 48),
                      "lines": tuple(sorted(lines)), "planned": planned}
    for row in _rows(graph, "unresolved", MAX_REFS):
        src = _path(row.get("source"))
        if src not in nodes:
            raise ValueError("Unresolved citation refers to an unknown module.")
        missing.append((src, citation(row, src), _string(row.get("reason"), 160),
                        _string(row["reference"],1024) if row.get("reference") else ""))
    return digest, nodes, edges, sorted(missing)


def _sheets(node_ids, edges, focus=None):
    """Expose each resolved edge on exactly one sheet. Isolates also get a sheet."""
    sheets, ns, es, used = [], set(), [], set()
    for e in sorted(edges, key=lambda x: (_group(x, focus), x["source"], x["target"], x["kind"], x["id"])):
        group = {e["source"], e["target"]}
        if es and (len(es) == SHEET_EDGES or len(ns | group) > SHEET_NODES):
            sheets.append((sorted(ns), es))
            ns, es = set(), []
        ns.update(group)
        used.update(group)
        es.append(e)
    for node in sorted(set(node_ids) - used):
        if len(ns) == SHEET_NODES:
            sheets.append((sorted(ns), es))
            ns, es = set(), []
        ns.add(node)
    if ns or not sheets:
        sheets.append((sorted(ns), es))
    return sheets


def _cells(s, budget):
    width, built = 0, []
    for ch in s:
        width += (0 if unicodedata.combining(ch) else 2 if unicodedata.east_asian_width(ch) in "WF" else 1)
        if width > budget:
            return "".join(built) + "…"
        built.append(ch)
    return "".join(built)


def _group(e, focus):
    if not focus:
        return 0
    if e["source"] == e["target"] == focus:
        return 2
    return 0 if e["target"] == focus else 1


def _relation(e):
    if e["planned"]:
        return "планирует"
    return {"python_import": "импортирует", "js_import": "импортирует",
            "js_export": "реэкспортирует", "js_require": "require"}.get(e["kind"], "ссылается на")


def _text(x, y, value, size=13, fill=SOFT, extra=""):
    return f'<text x="{x}" y="{y}" fill="{fill}" font-size="{size}" {extra}>{escape(value)}</text>'


# Every real edge gets a distinct source/target pair of role cards. Repeating the
# module ID is intentional: it avoids crossing, bundling and serial-flow illusions.
_W, _LEFT, _RIGHT, _CARD, _H = 784, 24, 510, 250, 64


def _geometry(ids, edges, focus):
    top, sections, cards, tracks = 146, [], [], []
    last = None
    for i, e in enumerate(edges):
        category = _group(e, focus)
        if focus and category != last:
            sections.append((top+14, ("Входящие · кто зависит от выбранного модуля",
                                      "Исходящие · от чего зависит выбранный модуль",
                                      "Самоссылка · обе роли у выбранного модуля")[category]))
            top += 32
        last = category
        cards.extend(((e["source"], _LEFT, top), (e["target"], _RIGHT, top)))
        tracks.append((i, _LEFT+_CARD, top+_H//2, _RIGHT))
        top += _H+12
    attached = {card[0] for card in cards}
    isolates = [name for name in ids if name not in attached]
    if isolates:
        sections.append((top+14,"Модули без разрешённых связей"))
        top += 31
        for i,name in enumerate(isolates):
            cards.append((name, (_LEFT, _RIGHT)[i%2], top))
            if i%2 == 1 or i == len(isolates)-1:
                top += _H+12
    height = max(204,top+9)
    bounds = [(x,y,x+_CARD,y+_H) for _,x,y in cards]
    for i,(l,t,r,b) in enumerate(bounds):
        if not (0 < l < r < _W and 0 < t < b < height):
            raise ValueError("Diagram role card is clipped.")
        if any(l < dx and ax < r and t < dy and ay < b for ax,ay,dx,dy in bounds[i+1:]):
            raise ValueError("Diagram role cards overlap.")
    if len({tr[2] for tr in tracks}) != len(tracks):
        raise ValueError("Dependency lanes overlap.")
    for i,sx,cy,tx in tracks:
        a,b = cards[2*i:2*i+2]
        if not (a[0]==edges[i]["source"] and b[0]==edges[i]["target"] and
                sx==a[1]+_CARD < tx==b[1] and cy==a[2]+_H//2==b[2]+_H//2):
            raise ValueError("Invalid source or target port.")
    return height, sections, cards, tracks


def _svg(ids, edges, nodes, focus, page, pages, digest, proposed):
    h,sections,cards,tracks = _geometry(ids, edges, focus)
    prefix = "studio-"+sha256(f"{digest}:{page}:{focus or ''}".encode()).hexdigest()[:14]
    title = ("План зависимостей" if proposed else "Карта зависимостей") + f" · {page}/{pages}"
    legend = "A → B означает: A импортирует B. Это зависимость в коде, не порядок исполнения."
    note = "Одна стрелка — одна связь. Одинаковый M-код — тот же модуль в другой строке или роли."
    header = ("Фокус: "+_cells(focus,38)) if focus else ("Предложенные зависимости" if proposed else "Кто от кого зависит")
    start = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {_W} {h}" role="img" '
             f'aria-labelledby="{prefix}-title {prefix}-desc" font-family="Segoe UI, sans-serif">',
             f'<title id="{prefix}-title">{title}</title><desc id="{prefix}-desc">{legend} {note} '
             f'На листе {len(ids)} модулей, {len(edges)} связей. '
             'Плановая связь показана пунктиром и не подтверждена строкой кода.</desc>',
             f'<defs><marker id="{prefix}-arrow" markerUnits="userSpaceOnUse" markerWidth="12" markerHeight="12" '
             f'refX="10" refY="6" orient="auto"><path d="M 0 0 L 10 6 L 0 12 Z" fill="{LINK}"/></marker>'
             f'<marker id="{prefix}-planned" markerUnits="userSpaceOnUse" markerWidth="12" markerHeight="12" '
             f'refX="10" refY="6" orient="auto"><path d="M 0 0 L 10 6 L 0 12 Z" fill="{ACCENT}"/></marker></defs>',
             f'<rect x="0" y="0" width="{_W}" height="{h}" fill="{PAPER}"/>',
             _text(_LEFT,23,f"INTELLIGENCE STUDIO   /   КАРТА ИМПОРТОВ   /   {page:02} · {pages:02}",11,ACCENT),
             _text(_LEFT,53,header,24,INK,'font-weight="600"'),
             _text(_LEFT,77,legend,14,INK),_text(_LEFT,99,note,13,SOFT),
             _text(_LEFT,130,"ОТКУДА · ИСТОЧНИК",12,LINK),
             _text((_LEFT+_CARD+_RIGHT)//2,130,"СВЯЗЬ В КОДЕ",12,SOFT,'text-anchor="middle"'),
             _text(_RIGHT,130,"КУДА · ЗАВИСИМОСТЬ",12,LINK)]
    for y,section in sections:
        start.append(_text(_LEFT,y,section,14,ACCENT,'font-weight="600"'))
    short_labels = {name:f"M{i:02}" for i,name in enumerate(ids,1)}
    for i,sx,y,tx in tracks:
        e=edges[i]
        verb = _relation(e)
        color,mark,dash = (ACCENT,"planned",'stroke-dasharray="6 4" ') if e["planned"] else (LINK,"arrow","")
        loc = "без строки кода" if e["planned"] else f'строка {e["lines"][0]}' + (f' · ещё {len(e["lines"])-1}' if len(e["lines"])>1 else "")
        label = f'E{i+1:02}: {e["source"]} {verb} {e["target"]}; {loc}'
        center = (sx+tx)//2
        start.extend([f'<path d="M {sx} {y} H {tx}" fill="none" stroke="{color}" stroke-width="2" '
                      f'{dash}marker-end="url(#{prefix}-{mark})" data-edge="{e["id"]}" aria-label="{escape(label,quote=True)}"/>',
                      _text(center,y-9,f"E{i+1:02} · {verb}",15,color,'text-anchor="middle" font-weight="600"'),
                      _text(center,y+20,loc,12,SOFT,'text-anchor="middle"')])
    for name,x,y in cards:
        selected = name == focus
        color = ACCENT if selected else BORDER
        short = short_labels[name]
        folder,_,base = name.rpartition("/")
        start.extend([f'<g data-module="{escape(name,quote=True)}"><title>{escape(name)} · {short}</title>',
                      f'<rect x="{x}" y="{y}" width="{_CARD}" height="{_H}" rx="7" stroke="{color}" stroke-width="1.5" fill="{PANEL}"/>',
                      _text(x+12,y+16,short+" · "+("В ФОКУСЕ" if selected else _cells(nodes[name]["language"],15)),11,ACCENT if selected else SOFT),
                      _text(x+12,y+39,_cells(base,23),16,INK,'font-family="Consolas, monospace" font-weight="600"'),
                      _text(x+12,y+56,_cells(folder or "(корень)",28),12,SOFT,'font-family="Consolas, monospace"'),'</g>'])
    if not ids:
        start.append(_text(_LEFT,173,"На этом листе нет разрешённых связей или модулей.",14))
    start.append("</svg>")
    return "\n".join(start), {"ok":True,"width":_W,"height":h,"crossings":0,
                               "node_overlap":False,"clipped_nodes":0,"exclusive_ports":True,
                               "profile":"studio-dark-system-fonts","validator":"studio-directional-lanes-v2",
                               "direction":"left-to-right","role_instances":len(cards)}, short_labels


_CSS = (f":root{{color-scheme:dark;--base:{PAPER};--panel:{PANEL};--ink:{INK};--soft:{SOFT};--line:{BORDER};--hot:{ACCENT}}}"
        "*{box-sizing:border-box}body{margin:0;background:var(--base);color:var(--ink);font:16px/1.5 'Segoe UI',system-ui,sans-serif}"
        "main{max-width:980px;margin:auto;padding:28px 20px 56px}h1{font-size:clamp(25px,4vw,36px);line-height:1.15}"
        "h2{font-size:20px;margin-top:26px}p,small{color:var(--soft)}.kicker{color:var(--hot);font:12px Consolas,monospace}"
        "figure{overflow:auto;margin:22px 0;background:var(--panel);border:1px solid var(--line);border-radius:8px}"
        "svg{display:block;width:100%;min-width:680px;height:auto}figcaption{padding:10px 14px;color:var(--soft)}"
        "table{width:100%;border-collapse:collapse}th,td{text-align:left;vertical-align:top;padding:7px;border-bottom:1px solid var(--line)}"
        "code{font:13px/1.5 Consolas,monospace;overflow-wrap:anywhere}li{margin:6px 0}details{margin-top:16px}"
        "@media print{body{print-color-adjust:exact}main{max-width:none;padding:0}figure{overflow:visible}svg{min-width:0}}")


def render_diagram(graph, *, focus=None, page=1, snapshot_kind=None, unresolved_page=1):
    """Render a trusted-schema snapshot in bounded sheets. Does not verify freshness or call a model."""
    digest,nodes,edges,missing = _clean(graph)
    metrics = graph.get("metrics", {})
    planned_total = sum(e["planned"] for e in edges.values())
    proposal_metadata = type(metrics) is dict and ("planned_additions" in metrics or "planned_removals" in metrics)
    if snapshot_kind is None:
        snapshot_kind = "proposed" if planned_total or proposal_metadata else "current"
    if snapshot_kind not in ("live","current","actual","proposed") or ((planned_total or proposal_metadata) and snapshot_kind != "proposed"):
        raise ValueError("Snapshot type does not match the observed/planned edges.")
    proposed = snapshot_kind == "proposed"
    if focus is not None and (type(focus) is not str or focus not in nodes):
        raise ValueError("Unknown focus module.")
    if type(page) is not int or page < 1:
        raise ValueError("Expected a positive sheet number.")
    scoped = [e for e in edges.values() if focus is None or focus in (e["source"],e["target"])]
    scope_ids = set(nodes) if focus is None else {focus} | {e[k] for e in scoped for k in ("source","target")}
    scoped_u = missing if focus is None else [x for x in missing if x[0]==focus]
    sheets = _sheets(scope_ids,scoped,focus)
    pages = len(sheets)
    unresolved_pages = max(1,(len(scoped_u)+UNRESOLVED_PER_PAGE-1)//UNRESOLVED_PER_PAGE)
    if type(unresolved_page) is not int or not 1<=unresolved_page<=unresolved_pages:
        raise ValueError("Unresolved-reference page outside this view.")
    if page>pages:
        raise ValueError("Sheet number outside this view.")
    ids,drawn = sheets[page-1]
    shown_u=scoped_u[(unresolved_page-1)*UNRESOLVED_PER_PAGE:unresolved_page*UNRESOLVED_PER_PAGE]
    shown_u_rows=[{"source":src,"line":n,"sha256":nodes[src]["sha256"],"reason":reason,"reference":ref}
                  for src,n,reason,ref in shown_u]
    counts={"total_nodes":len(nodes),"total_edges":len(edges),"scoped_nodes":len(scope_ids),"scoped_edges":len(scoped),
            "shown_nodes":len(ids),"shown_edges":len(drawn),"unresolved":len(missing),"scoped_unresolved":len(scoped_u),
            "relationship_pages":pages,"shown_unresolved":len(shown_u),"planned_edges":planned_total,"observed_edges":len(edges)-planned_total,
            "shown_planned_edges":sum(e["planned"] for e in drawn),"shown_evidence":sum(min(len(e["lines"]),EVIDENCE_PER_EDGE) for e in drawn)}
    omitted={"nodes_outside_scope":len(nodes)-len(scope_ids),"edges_outside_scope":len(edges)-len(scoped),
             "nodes_other_sheets":len(scope_ids)-len(ids),"edges_other_sheets":len(scoped)-len(drawn),
             "unresolved_other_sheets":len(scoped_u)-len(shown_u),"unresolved_outside_scope":len(missing)-len(scoped_u),
             "extra_evidence_locations":sum(max(0,len(e["lines"])-EVIDENCE_PER_EDGE) for e in drawn)}
    svg,layout,labels = _svg(ids,drawn,nodes,focus,page,pages,digest,proposed)
    summary = (f'Показано модулей: {len(ids)} из {len(scope_ids)}; связей: {len(drawn)} из {len(scoped)}. '
               f'Вне фокуса модулей: {omitted["nodes_outside_scope"]}, связей: {omitted["edges_outside_scope"]}. '
               f'Неразрешённых ссылок: {len(scoped_u)} в области, {len(missing)} во всём графе.')
    title="Проект карты зависимостей" if proposed else "Карта статических зависимостей"
    body=['<!doctype html><html lang="ru"><head><meta charset="utf-8">',
          '<meta name="viewport" content="width=device-width, initial-scale=1">',
          '<meta http-equiv="Content-Security-Policy" content="default-src &#39;none&#39;; style-src &#39;unsafe-inline&#39;; base-uri &#39;none&#39;; form-action &#39;none&#39;">',
          f'<title>{title}</title><style>{_CSS}</style></head><body><main>',
          f'<div class="kicker">INTELLIGENCE STUDIO  /  ЛИСТ {page} ИЗ {pages}</div><h1>{title}</h1>',
          f'<p>{summary}</p>']
    if proposed:
        body.append('<p><strong>Предложение, не изменение репозитория.</strong> Оранжевый пунктир обозначает '
                    'плановую связь без исходной строки; сплошные линии ссылаются на свидетельства базового снимка.</p>')
    if focus:
        body.append(f'<p>Фокус: <code>{escape(focus)}</code>. Только прямые входящие и исходящие импорты.</p>')
    body.extend([f'<figure>{svg}<figcaption>Читайте слева направо: исходный модуль → его зависимость. '
                 'Код E на каждой стрелке ведёт к соответствующей записи ниже. Одинаковый M-код всегда обозначает тот же модуль на этом листе.</figcaption></figure>',
                 '<h2>Модули на листе</h2><ul>'])
    for name in ids:
        body.append(f'<li><strong>{labels[name]}</strong> <code>{escape(name)}</code> · {escape(nodes[name]["language"])}</li>')
    body.extend(['</ul>','<h2>Связи и места в исходниках</h2>'])
    if drawn:
        body.append('<table><thead><tr><th>Код</th><th>Связь</th><th>Где видно</th></tr></thead><tbody>')
        for i,e in enumerate(drawn,1):
            evidence="<br>".join(f'<code>{escape(e["source"])}:{n}</code>' for n in e["lines"][:EVIDENCE_PER_EDGE])
            if e["planned"]: evidence="<strong>Плановая связь</strong>: в исходниках не подтверждена."
            extra=len(e["lines"])-EVIDENCE_PER_EDGE
            if extra>0: evidence+=f'<br><small>Ещё {extra} в исходном графе.</small>'
            body.append(f'<tr><th>E{i:02}</th><td><code>{escape(e["source"])}</code> {_relation(e)} <code>{escape(e["target"])}</code><br>'
                        f'<code>{escape(e["kind"])}</code></td><td>{evidence}</td></tr>')
        body.append('</tbody></table>')
    else:
        body.append('<p>На этом листе подтверждённых импортов нет.</p>')
    if scoped_u:
        body.append(f'<h2>Неразрешённые ссылки</h2><p>Журнал · страница {unresolved_page} из {unresolved_pages}. Показано {len(shown_u)} из {len(scoped_u)} в области. Без подтверждённой цели стрелка не рисуется.</p><ul>')
        for src,n,reason,ref in shown_u:
            detail = f" · <code>{escape(ref)}</code>" if ref else ""
            body.append(f'<li><code>{escape(src)}:{n}</code>{detail} · {escape(reason)}</li>')
        body.append('</ul>')
    body.append(f'<p>Это статическая модель, не трассировка исполнения. На каждом листе не больше {SHEET_NODES} модулей и {SHEET_EDGES} связей. '
                'Каждая разрешённая связь входит ровно в один лист; модуль может появиться на нескольких. '
                f'На других листах схемы: {omitted["edges_other_sheets"]} связей. На других страницах журнала: {omitted["unresolved_other_sheets"]} ссылок.</p>'
                f'<small>Снимок <code>{digest[:16]}</code></small></main></body></html>')
    return {"svg":svg,"html":"\n".join(body),"layout":layout,"counts":counts,"omissions":omitted,
            "page":page,"pages":pages,"unresolved_page":unresolved_page,"unresolved_pages":unresolved_pages,
            "shown_unresolved_rows":shown_u_rows,"focus":focus,"snapshot_kind":snapshot_kind,"shown_node_ids":ids,"shown_edge_ids":[e["id"] for e in drawn]}
