"""Read-only independent database and filesystem witness for native browser actions."""
import hashlib
import json
import os
import sys
from pathlib import Path

import django
django.setup()
from activity.models import CommandAttempt, Document, HistoryDocument, HistoryFact, HistoryReference, Work, WorkDocument

out=Path(sys.argv[1])
data=json.loads((out/"native-results.json").read_text())
fixture=json.loads((out/"s07-browser-fixture.json").read_text())
payload=b"N10 native browser original evidence"
sha=hashlib.sha256(payload).hexdigest()
root=Path(os.environ["VEQTA_LOCAL_STORAGE_ROOT"])
checks=[]
def check(name, passed, **details):
    checks.append(dict(name=name,pass_=bool(passed),details=details))
check("two native operation redirects", [o["op"] for o in data["operations"]]==[9,13])
check("work remains completed",Work.objects.get(pk=fixture["closed_work"]).state=="completed")
check("no invalid browser work was created",not Work.objects.filter(context_note__startswith="native invalid ").exists())
for event in data["operations"]:
    op,pk,work=event["op"],event["id"],event["work"]
    doc=Document.objects.get(pk=pk)
    p=root/doc.relative_path
    check("OP%d original bytes"%op,doc.original_name=="n10-native-original.txt" and doc.sha256==sha and doc.size_bytes==len(payload) and p.read_bytes()==payload, id=pk,path=doc.relative_path,sha256=hashlib.sha256(p.read_bytes()).hexdigest())
    check("OP%d material assignment"%op,WorkDocument.objects.filter(work_id=work,document_id=pk,purpose="material").count()==1)
    registration=HistoryFact.objects.get(document_id=pk,kind="FACT-08")
    refs=HistoryReference.objects.filter(fact=registration,role="initial_assignment",target_fact__work_id=work,target_fact__kind="FACT-10")
    check("OP%d causal receipt"%op,refs.count()==1 and registration.actor_id==fixture["actor"])
    if op==13:
        check("OP13 predecessor",HistoryDocument.objects.filter(fact__document_id=pk,fact__kind="FACT-12",document_id=event["previous"],slot="previous_edition").count()==1)
    receipts=[r for r in CommandAttempt.objects.filter(operation=f"OP-{op:02d}",status="confirmed",relative_path=doc.relative_path) if r.result["subject"]["id"]==pk]
    check("OP%d confirmed command receipt"%op,len(receipts)==1 and receipts[0].sha256==sha)
    check("OP%d owned stage identity"%op,len(receipts)==1 and (root/"stage"/receipts[0].token.hex/receipts[0].stage_key).stat().st_ino==p.stat().st_ino)
(out/"native-oracle.json").write_text(json.dumps(checks,indent=2))
assert all(c["pass_"] for c in checks), checks
