# ECS: 诊断 knowledge_query 模块来源(同处崩溃取证)
$py = @'
import sys, traceback
sys.path.insert(0, r"C:\tmp8147\ai2")
print("CWD:", __import__("os").getcwd())
print("sys.path[:4]:", sys.path[:4])
import knowledge_query
print("knowledge_query from:", knowledge_query.__file__)
print("has EvolutionKnowledgeBase:", hasattr(knowledge_query, "EvolutionKnowledgeBase"))
if hasattr(knowledge_query, "EvolutionKnowledgeBase"):
    try:
        kb = knowledge_query.EvolutionKnowledgeBase.load()
        print("load ok, triples:", len(kb._triples) if hasattr(kb, "_triples") else "n/a")
        print("kb._triples:", type(getattr(kb, "_triples", "MISSING")))
    except Exception:
        print("load crash:", traceback.format_exc()[-300:])
'@
[IO.File]::WriteAllText('C:\tmp8147\diag.py', $py, [Text.UTF8Encoding]::new($false))
& C:\Python312\python.exe C:\tmp8147\diag.py 2>&1 | ForEach-Object { Write-Host $_ }
Write-Host 'DIAG-DONE'
