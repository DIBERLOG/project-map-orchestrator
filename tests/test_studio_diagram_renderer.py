"""Synthetic fixtures only. Installed Diagram Design validators are optional, local CI checks."""
from hashlib import sha256
from pathlib import Path
import tempfile
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET

from studio.diagram_renderer import render_diagram

NS = {"s":"http://www.w3.org/2000/svg"}
SCRIPTS = Path.home()/".codex"/"skills"/"diagram-design"/"scripts"


def digest(s):
    return sha256(s.encode()).hexdigest()


def graph(paths, links, unresolved=0):
    nodes=[{"id":s,"path":s,"language":"python","sha256":digest(s),"symbols":[]} for s in paths]
    edges=[]
    for i,(a,b) in enumerate(links,1):
        edges.append({"id":digest(str(i)),"source":a,"target":b,"kind":"python_import",
                      "evidence":[{"path":a,"line":i,"sha256":digest(a),"reference":"module"}]})
    return {"graph_hash":digest("fixture"),"nodes":nodes,"edges":edges,
            "unresolved":[{"source":paths[0],"line":n+12,"sha256":digest(paths[0]),
                           "reference":"unknown","reason":"not_resolved"} for n in range(unresolved)]}


def inspect_cli(file, outline=None):
    if outline is None:
        html=render_diagram(file)["html"]
    else:
        html=outline
    with tempfile.TemporaryDirectory() as tmp:
        target=Path(tmp)/"studio-offline.html"
        target.write_text(html,encoding="utf-8")
        results={}
        for name,options in (("verify_geometry.py",[]),("self_check.py",["--offline"])):
            results[name]=subprocess.run(
                [sys.executable,"-I","-B","-X","utf8",str(SCRIPTS/name),*options,str(target)],
                cwd=tmp,stdin=subprocess.DEVNULL,timeout=35,capture_output=True,text=True,encoding="utf-8")
        return results


class StudioDiagramRendererTests(unittest.TestCase):
    def setUp(self):
        self.paths=["studio/a.py","studio/b.py","utils/c.py","web/ui.ts"]
        a,b,c,d=self.paths
        self.sample=graph(self.paths,[(a,b),(a,c),(c,b),(b,a),(d,d)],2)

    def test_api_accessible_offline_evidence_and_deterministic(self):
        r=render_diagram(self.sample)
        self.assertEqual(r,render_diagram(self.sample))
        self.assertEqual(r["counts"]["shown_edges"],5)
        self.assertEqual(r["counts"]["unresolved"],2)
        self.assertTrue(r["layout"]["ok"])
        self.assertTrue(r["layout"]["exclusive_ports"])
        svg=ET.fromstring(r["svg"])
        self.assertEqual(svg.attrib["role"],"img")
        self.assertEqual([x.attrib["id"] for x in list(svg)[:2]],svg.attrib["aria-labelledby"].split())
        self.assertIn("studio/a.py:1",r["html"])
        self.assertIn("utils/c.py:3",r["html"])
        self.assertIn('default-src',r["html"])
        for bad in ("<script","<foreignObject","@import","<iframe","<img","<image","https://","javascript:","onload="):
            self.assertNotIn(bad,r["html"])
        self.assertEqual(r["html"].count(r["svg"]),1)

    def test_focus_incoming_outgoing_isolate_and_unknown(self):
        a,b,c,d=self.paths
        r=render_diagram(self.sample,focus=b)
        self.assertEqual(set(r["shown_node_ids"]),{a,b,c})
        self.assertEqual(r["counts"]["scoped_edges"],3)
        self.assertEqual(r["omissions"]["edges_outside_scope"],2)
        self.assertEqual(r["counts"]["scoped_unresolved"],0)
        self.assertEqual(render_diagram(graph(self.paths,[]),focus=d)["shown_node_ids"],[d])
        for bad in ("absent",[],True):
            with self.assertRaises(ValueError):
                render_diagram(self.sample,focus=bad)

    def test_horizontal_lanes_bind_actual_endpoints_and_semantics(self):
        a,b,c,d=self.paths
        g=graph(self.paths,[(a,b),(b,c),(b,a),(c,c),(d,a)])
        for e,kind in zip(g["edges"],("python_import","js_export","js_require","js_import","js_import")):
            e["kind"]=kind
        g["edges"][-1].update(planned=True,evidence=[])
        r=render_diagram(g)
        svg=ET.fromstring(r["svg"])
        self.assertIn("не порядок исполнения",r["svg"])
        for caption in ("ОТКУДА","КУДА","импортирует","реэкспортирует","require","планирует","Одинаковый M-код"):
            self.assertIn(caption,r["svg"])
        paths=svg.findall("s:path[@data-edge]",NS)
        cards=[(node.attrib["data-module"],node.find("s:rect",NS).attrib) for node in svg.findall("s:g[@data-module]",NS)]
        self.assertEqual(len(cards),10)  # five edges; repeated cards, not duplicate edges
        self.assertEqual([p.attrib["data-edge"] for p in paths],r["shown_edge_ids"])
        rows=set()
        by_id={e["id"]:e for e in g["edges"]}
        for p in paths:
            m,sx,cy,h,tx=p.attrib["d"].split()
            self.assertEqual((m,h),("M","H"))
            sx,cy,tx=map(int,(sx,cy,tx))
            self.assertLess(sx,tx)
            self.assertNotIn(cy,rows)
            rows.add(cy)
            e=by_id[p.attrib["data-edge"]]
            same_row=[(k,d) for k,d in cards if int(d["y"])+int(d["height"])//2==cy]
            self.assertEqual([(k,int(d["x"])+int(d["width"])) for k,d in same_row[:1]],[(e["source"],sx)])
            self.assertEqual([(k,int(d["x"])) for k,d in same_row[1:]],[(e["target"],tx)])
        self.assertEqual(r["layout"]["crossings"],0)
        self.assertEqual(r["layout"]["direction"],"left-to-right")

    def test_focus_sections_order_evidence_codes_and_self_reference(self):
        x,y="main.py","dependency.py"
        g=graph([x,y],[(x,x),(x,y),(y,x)])
        r=render_diagram(g,focus=x)
        self.assertEqual(r["shown_edge_ids"],[digest("3"),digest("2"),digest("1")])
        svg=r["svg"]
        heads=["Входящие ·","Исходящие ·","Самоссылка ·"]
        self.assertEqual(sorted(heads,key=svg.index),heads)
        self.assertIn("В ФОКУСЕ",svg)
        self.assertEqual(r["counts"]["shown_nodes"],2)
        self.assertEqual(r["layout"]["role_instances"],6)
        g["edges"].reverse()
        self.assertEqual(r,render_diagram(g,focus=x))

    def test_sheet_partition_preserves_every_real_edge_and_all_isolates(self):
        paths=[f"src/module{i}.py" for i in range(25)]
        links=[(paths[i],paths[j]) for i in range(12) for j in range(12)]
        g=graph(paths,links,19)
        result=render_diagram(g)
        self.assertGreater(result["pages"],1)
        ids,nodes=[],set()
        for n in range(1,result["pages"]+1):
            sheet=render_diagram(g,page=n)
            self.assertLessEqual(len(sheet["shown_node_ids"]),8)
            self.assertLessEqual(len(sheet["shown_edge_ids"]),10)
            self.assertEqual(sheet["counts"]["scoped_edges"],
                             sheet["counts"]["shown_edges"]+sheet["omissions"]["edges_other_sheets"])
            ids.extend(sheet["shown_edge_ids"])
            nodes.update(sheet["shown_node_ids"])
        self.assertEqual(set(ids),{e["id"] for e in g["edges"]})
        self.assertEqual(len(ids),len(set(ids)))
        self.assertEqual(nodes,set(paths))
        self.assertEqual(sum(render_diagram(g,unresolved_page=u)["counts"]["shown_unresolved"]
                             for u in range(1,result["unresolved_pages"]+1)),19)
        for bad in (0,-1,result["pages"]+1,True,"1"):
            with self.assertRaises(ValueError): render_diagram(g,page=bad)

    def test_175_unresolved_do_not_create_empty_diagram_sheets(self):
        g=graph(["a.py","b.py"],[("a.py","b.py")],175)
        refs=[]
        for n in range(1,23):
            view=render_diagram(g,unresolved_page=n)
            self.assertEqual((view["page"],view["pages"],view["unresolved_page"],view["unresolved_pages"]),(1,1,n,22))
            self.assertEqual(view["counts"]["relationship_pages"],1)
            self.assertEqual(view["shown_edge_ids"],[digest("1")])
            refs.extend(view["shown_unresolved_rows"])
        self.assertEqual(refs,g["unresolved"])
        for bad in (0,-1,23,True,"2"):
            with self.assertRaises(ValueError): render_diagram(g,unresolved_page=bad)
        with self.assertRaises(ValueError): render_diagram(g,page=2)

    def test_full_source_location_shown_for_colliding_names_and_evidence_cap(self):
        a,b="src/same.py","tests/same.py"
        g=graph([a,b],[(a,b)])
        ref=g["edges"][0]["evidence"][0]
        g["edges"][0]["evidence"]=[{**ref,"line":i} for i in range(5,15)]
        r=render_diagram(g)
        for path in (a,b): self.assertIn(path,r["html"])
        self.assertEqual(r["omissions"]["extra_evidence_locations"],6)
        self.assertEqual(r["counts"]["shown_evidence"],4)
        self.assertIn("Ещё 6",r["html"])

    def test_escapes_untrusted_labels_and_rejects_bad_schema_without_echo(self):
        a,b='example/<A&B>.py','lib/"quoted".py'
        g=graph([a,b],[(a,b)])
        r=render_diagram(g)
        ET.fromstring(r["svg"])
        self.assertNotIn("<A&B>",r["html"])
        self.assertIn("&lt;A&amp;B&gt;",r["html"])
        for e in ({"source":"missing.py"},{"id":"wrong"},{"evidence":[]},
                  {"evidence":[{"path":b,"line":2,"sha256":digest(b)}]},
                  {"evidence":[{"path":a,"line":False,"sha256":digest(a)}]},
                  {"evidence":[{"path":a,"line":7,"sha256":digest(b)}]}):
            with self.assertRaises(ValueError) as err: render_diagram({**g,"edges":[{**g["edges"][0],**e}]})
            self.assertNotIn("<A&B>",str(err.exception))
        for path in ("/outside.py","../outside.py","C:/outside.py","bad\u202e.py"):
            with self.assertRaises(ValueError): render_diagram(graph([path],[]))

    def test_codes_new_edges_as_plans_not_source_observations(self):
        g=graph(["a.py","b.py"],[("a.py","b.py"),("b.py","a.py")])
        g["edges"][1].update(planned=True,evidence=[])
        r=render_diagram(g)
        self.assertEqual((r["snapshot_kind"],r["counts"]["shown_planned_edges"]),("proposed",1))
        self.assertIn("Плановая связь",r["html"])
        self.assertIn('stroke-dasharray="6 4"',r["svg"])
        self.assertNotIn("b.py:2",r["html"])
        with self.assertRaises(ValueError): render_diagram(g,snapshot_kind="actual")
        g["edges"][1]["evidence"]=[{"path":"b.py","line":2,"sha256":digest("b.py")}]
        with self.assertRaises(ValueError): render_diagram(g)
        g=graph(["a.py","b.py"],[])
        g["metrics"]={"planned_additions":0,"planned_removals":1}
        self.assertEqual(render_diagram(g)["snapshot_kind"],"proposed")
        self.assertIn("Предложение, не изменение",render_diagram(g)["html"])

    def test_empty_graph_and_unresolved_references_never_become_edges(self):
        self.assertEqual(render_diagram(graph([],[]))["counts"]["shown_edges"],0)
        g=graph(["a.py"],[],19)
        r=render_diagram(g,unresolved_page=3)
        self.assertEqual((r["pages"],r["unresolved_pages"]),(1,3))
        self.assertEqual(r["shown_edge_ids"],[])
        self.assertEqual(r["counts"]["shown_unresolved"],3)

    @unittest.skipUnless(all((SCRIPTS/name).is_file() for name in ("verify_geometry.py","self_check.py")),
                         "Installed Diagram Design validators are not available")
    def test_installed_geometry_checker_and_offline_self_check_accept_real_export(self):
        paths=["папка/модуль_"+"ю"*24+str(i)+".py" for i in range(5)]
        dense=graph(paths,[(paths[i],paths[j]) for i in range(5) for j in range(5) if i!=j])
        dense["edges"][0].update(planned=True,evidence=[])
        for item in (self.sample, graph(["a.py"],[("a.py","a.py")]), dense):
            for name,res in inspect_cli(item).items():
                with self.subTest(script=name):
                    self.assertEqual(res.returncode,0,res.stdout+res.stderr)

    @unittest.skipUnless((SCRIPTS/"verify_geometry.py").is_file() and (SCRIPTS/"self_check.py").is_file(),
                         "Installed Diagram Design validators are not available")
    def test_upstream_geometry_is_active_and_rejects_bad_diagonal(self):
        good=render_diagram(self.sample)
        import re
        broken,n=re.subn(r'<path d="M [^"]+" fill="none" stroke="#94bfff" stroke-width="2" marker-end=',
                         '<path d="M 28 88 L 349 180" fill="none" stroke="#94bfff" stroke-width="2" marker-end=',
                         good["html"],count=1)
        self.assertEqual(n,1)
        issue=inspect_cli(None,broken)["verify_geometry.py"]
        self.assertNotEqual(issue.returncode,0,issue.stdout)
