"""N06-E full candidate physical schema, ACL, actual DB+local file effects.
Only scratch synthetic diagnostics. Accounts is an external stub, not an actual app.
"""
import json,sys,uuid,hashlib,os,threading,concurrent.futures as cf
from pathlib import Path
import psycopg
from psycopg.types.json import Jsonb
out=Path(sys.argv[1])
DSN="host=127.0.0.1 port=55439 dbname=postgres"
ddl=Path(__file__).with_name("p01r.sql").read_text()
db=psycopg.connect(DSN+" user=postgres",autocommit=True)
def conn(user="postgres"):
    c=psycopg.connect(DSN+" user="+user,autocommit=True)
    c.execute("set search_path=p01,public;set lock_timeout='5s';set statement_timeout='15s'")
    return c
def sql(c,q,p=None):return c.execute(q,p)
def rows(c,q,p=None):return sql(c,q,p).fetchall()
def one(c,q,p=None):return sql(c,q,p).fetchone()[0]
def write(name,obj):(out/name).write_text(json.dumps(obj,indent=2,default=str))
checks=[]
def check(name,a,b):
    checks.append(dict(name=name,actual=a,expected=b,ok=a==b));write("checks.json",checks)
    if a!=b:raise AssertionError((name,a,b))
def probe(name,q,expected=None,c=db,p=None):
    sql(c,"begin");got=None
    try:sql(c,q,p)
    except psycopg.Error as e:got=e.sqlstate
    finally:sql(c,"rollback")
    check(name,got,expected)
sql(db,ddl)
sql(db,"insert into public.diag_auth_identity(id) values(1),(2);insert into direction(label,is_active,code) values('A',true,'A');insert into operation_kind(label,is_active,code) values('A',true,'A');insert into document_kind(label,is_active,code) values('A',true,'A');insert into work(direction_id,operation_kind_id,state,priority) values(1,1,'open','normal'),(1,1,'open','normal')")
columns=rows(db,"select table_name,column_name,data_type,is_nullable from information_schema.columns where table_schema='p01' order by table_name,ordinal_position")
pairs=rows(db,"select distinct conrelid::regclass::text,confrelid::regclass::text from pg_constraint where contype='f' and connamespace='p01'::regnamespace and confrelid in(select oid from pg_class where relnamespace='p01'::regnamespace) order by 1,2")
external=rows(db,"select conrelid::regclass::text,confrelid::regclass::text from pg_constraint where contype='f' and connamespace='p01'::regnamespace and confrelid not in(select oid from pg_class where relnamespace='p01'::regnamespace) order by 1,2")
catalog={"columns":columns,"internal_fk_pairs":pairs,"external_fk":external,"constraints":rows(db,"select conrelid::regclass::text,conname,pg_get_constraintdef(oid) from pg_constraint where connamespace='p01'::regnamespace order by 1,2"),"indexes":rows(db,"select tablename,indexname,indexdef from pg_indexes where schemaname='p01' order by 1,2"),"sequence":rows(db,"select seqcache,seqcycle from pg_sequence where seqrelid=pg_get_serial_sequence('history_fact','id')::regclass"),"server":one(db,"select version()"),"sha256":hashlib.sha256(ddl.encode()).hexdigest()}
write("catalog.json",catalog)
check("T16/table-count",len({x[0] for x in columns}),21)
check("T16/column-count",len(columns),116)
check("T16/internal-fk",len(pairs),33)
check("T16/external-fk",len(external),3)
check("T06/sequence",catalog["sequence"],[(1,False)])
def create_attempt(c,t,op="OP-09",state="pending",result=None,actor=1):
    sql(c,"insert into command_attempt values(%s,%s,%s,%s,%s,%s,%s,now())",(t,actor,op,"a"*64,Jsonb({"work_id":1}),state,Jsonb(result) if result is not None else None))
def locator(t):return "d-1/2026/12/k-1/"+t.hex+".pdf"
def create_res(c,t,size=7):
    sql(c,"insert into archive_attempt(attempt_id,work_id,relative_path,size_bytes,sha256) values(%s,1,%s,%s,%s)",(t,locator(t),size,hashlib.sha256(b"payload").hexdigest()))
t=uuid.uuid4();create_attempt(db,t);create_res(db,t)
for name,q,p,err in [
("bad-operation","update command_attempt set operation='OP-29' where token=%s",(t,),"23514"),
("bad-digest","update command_attempt set intent_digest='bad' where token=%s",(t,),"23514"),
("bad-scope","update command_attempt set scope='[]' where token=%s",(t,),"23514"),
("bad-status","update command_attempt set status='done' where token=%s",(t,),"23514"),
("confirmed-without-result","update command_attempt set status='confirmed' where token=%s",(t,),"23514"),
("pending-with-result","update command_attempt set result='{}' where token=%s",(t,),"23514"),
("confirmed-array","update command_attempt set status='confirmed',result='[]' where token=%s",(t,),"23514"),
("actor-fk","update command_attempt set actor_id=999 where token=%s",(t,),"23503"),
("work-fk","update archive_attempt set work_id=999 where attempt_id=%s",(t,),"23503"),
("negative-size","update archive_attempt set size_bytes=-1 where attempt_id=%s",(t,),"23514"),
("bad-hash","update archive_attempt set sha256='bad' where attempt_id=%s",(t,),"23514"),
("path-traversal","update archive_attempt set relative_path='../bad' where attempt_id=%s",(t,),"23514"),
("wrong-token-path","update archive_attempt set relative_path=%s where attempt_id=%s",(locator(uuid.uuid4()),t),"23514"),
("stage-half","update archive_attempt set stage_key='key' where attempt_id=%s",(t,),"23514"),
("stage-shape","update archive_attempt set stage_key='key',stage_identity='[]' where attempt_id=%s",(t,),"23514"),
("stage-overlong","update archive_attempt set stage_key=repeat('a',65),stage_identity='{}' where attempt_id=%s",(t,),"23514")]:
    probe("T16/"+name,q,err,p=p)
sql(db,"update archive_attempt set stage_key='stage-first',stage_identity='{\"v\":1}' where attempt_id=%s",(t,))
t2=uuid.uuid4();create_attempt(db,t2);create_res(db,t2)
probe("T16/duplicate-stage","update archive_attempt set stage_key='stage-first',stage_identity='{}' where attempt_id=%s","23505",p=(t2,))
probe("T16/duplicate-token","insert into command_attempt select * from command_attempt where token=%s","23505",p=(t,))
# Acknowledge genuine local DDL gaps instead of adding universal triggers.
td=uuid.uuid4();create_attempt(db,td,"OP-03")
probe("T16/expected-gap-db-only-reservation","insert into archive_attempt(attempt_id,work_id,relative_path,size_bytes,sha256) values(%s,1,%s,7,%s)",p=(td,locator(td),"a"*64))
check("T16/expected-gap-committed-db-pending",one(db,"select status from command_attempt where token=%s",(td,)),"pending")
sql(db,"update command_attempt set status='confirmed',result='{\"kind\":\"changed\"}' where token=%s",(td,))
probe("T16/expected-gap-terminal-reversal","update command_attempt set status='pending',result=null where token=%s",p=(td,))
probe("T16/expected-gap-stage-rebind","update archive_attempt set stage_key='stage-second',stage_identity='{}' where attempt_id=%s",p=(t,))
# Actual non-owner login; narrow column grants, no DDL/delete/update immutable fields.
sql(db,"""
create role p01r_runtime login;
grant usage on schema p01 to p01r_runtime;
grant select on all tables in schema p01 to p01r_runtime;
grant usage on all sequences in schema p01 to p01r_runtime;
grant insert(token,actor_id,operation,intent_digest,scope,status,result,created_at),update(status,result) on command_attempt to p01r_runtime;
grant insert(attempt_id,work_id,relative_path,size_bytes,sha256,stage_key,stage_identity),update(stage_key,stage_identity) on archive_attempt to p01r_runtime;
grant insert(kind,work_id,document_id,request_id,reminder_id,direction_id,operation_kind_id,document_kind_id,organization_id,site_id,actor_id,actor_label,recorded_at,payload) on history_fact to p01r_runtime;
""")
with conn("p01r_runtime") as rt:
    check("T16/runtime-login",rows(rt,"select current_user,session_user"),[("p01r_runtime","p01r_runtime")])
    for name,q,p in [
    ("immutable-token","update command_attempt set token=%s where token=%s",(uuid.uuid4(),t)),
    ("immutable-scope","update command_attempt set scope='{}' where token=%s",(t,)),
    ("immutable-digest","update command_attempt set intent_digest=repeat('b',64) where token=%s",(t,)),
    ("immutable-path","update archive_attempt set relative_path='bad' where attempt_id=%s",(t,)),
    ("immutable-work","update archive_attempt set work_id=2 where attempt_id=%s",(t,)),
    ("delete-attempt","delete from command_attempt where token=%s",(t,)),
    ("truncate-attempt","truncate command_attempt cascade",None),
    ("delete-reservation","delete from archive_attempt where attempt_id=%s",(t,)),
    ("history-update","update history_fact set payload='{}'",None),
    ("history-manual-id","insert into history_fact(id,kind,work_id,actor_id,actor_label,recorded_at,payload) values(100,'FACT-07',1,1,'synthetic',now(),'{}')",None),
    ("sequence-setval","select setval('history_fact_id_seq',100)",None),
    ("schema-alter","alter table command_attempt add column x int",None)]:
        probe("T16/runtime-"+name,q,"42501",c=rt,p=p)
    probe("T16/runtime-allowed-history-insert","insert into history_fact(kind,work_id,actor_id,actor_label,recorded_at,payload) values('FACT-07',1,1,'synthetic',now(),'{}')",c=rt)
    probe("T16/runtime-expected-gap-terminal-reversal","update command_attempt set status='pending',result=null where token=%s",c=rt,p=(td,))
write("grants.json",{"columns":rows(db,"select table_name,column_name,privilege_type from information_schema.column_privileges where grantee='p01r_runtime' and table_schema='p01' order by 1,2,3"),"tables":rows(db,"select table_name,privilege_type from information_schema.role_table_grants where grantee='p01r_runtime' and table_schema='p01' order by 1,2")})
# Full physical shape: three independent file attempts, real hardlinks and T0/T1/T2.
# Snapshot payloads representative; no claim of exhaustive typed N05 validators.
root=out/"scratch";root.mkdir();(root/"stage").mkdir();(root/"archive").mkdir()
def sha(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def identity(p):s=p.stat();return {"v":1,"dev":s.st_dev,"ino":s.st_ino}
def syncdir(p):
    fd=os.open(p,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)
def prepare():
    token=uuid.uuid4()
    with conn() as c:
        with c.transaction():create_attempt(c,token);create_res(c,token)
    s=root/"stage"/token.hex;d=root/"archive"/locator(token);d.parent.mkdir(parents=True,exist_ok=True)
    with s.open("xb") as f:f.write(b"payload");f.flush();os.fsync(f.fileno())
    s.chmod(0o400);syncdir(s.parent)
    with conn() as c:
        with c.transaction():
            sql(c,"select token from command_attempt where token=%s for update",(token,))
            sql(c,"select attempt_id from archive_attempt where attempt_id=%s for update",(token,))
            sql(c,"update archive_attempt set stage_key=%s,stage_identity=%s where attempt_id=%s and stage_key is null",(s.name,Jsonb(identity(s)),token))
    os.link(s,d);syncdir(d.parent)
    return token,s,d
def hf(c,kind,subject,subject_id,payload):
    # subject is constant internal diagnostic choice, not external input.
    return one(c,f"insert into history_fact(kind,{subject}_id,actor_id,actor_label,recorded_at,payload) values(%s,%s,1,'Synthetic',now(),%s) returning id",(kind,subject_id,Jsonb(payload)))
def finalize(unit,cut=None):
    token,s,d=unit
    # In trusted local fixture; missing stage for confirmed receipt must not invalidate replay.
    with conn() as c:
        with c.transaction():
            status,result=rows(c,"select status,result from command_attempt where token=%s for update",(token,))[0]
            if not one(c,"select active from public.diag_auth_identity where id=1"):return "denied"
            if status=="confirmed":return result
            if status!="pending":return "terminal"
    evidence=rows(db,"select stage_key,stage_identity,relative_path,size_bytes,sha256 from archive_attempt where attempt_id=%s",(token,))[0]
    if not s.exists() or not d.exists() or not os.path.samefile(s,d) or (s.name,identity(s),d.relative_to(root/"archive").as_posix(),s.stat().st_size,sha(d))!=evidence:return "unproved"
    with conn() as c:
        with c.transaction():
            status,result=rows(c,"select status,result from command_attempt where token=%s for update",(token,))[0]
            locked_evidence=rows(c,"select stage_key,stage_identity,relative_path,size_bytes,sha256 from archive_attempt where attempt_id=%s for update",(token,))[0]
            sql(c,"select id from direction where id=1 for share");sql(c,"select id from document_kind where id=1 for share")
            sql(c,"select id from work where id=1 for no key update")
            if not one(c,"select active from public.diag_auth_identity where id=1"):return "denied"
            if status=="confirmed":return result
            if status!="pending" or one(c,"select state from work where id=1")!="open":return "conflict"
            if locked_evidence!=evidence:return "unproved"
            if not one(c,"select is_active from direction where id=1") or not one(c,"select is_active from document_kind where id=1"):return "conflict"
            did=one(c,"insert into document(direction_id,document_kind_id,original_name,size_bytes,sha256,relative_path) values(1,1,'synthetic.pdf',7,%s,%s) returning id",(evidence[4],evidence[2]))
            if cut==1:raise RuntimeError("after document")
            sql(c,"insert into work_document(work_id,document_id,purpose) values(1,%s,'basis')",(did,))
            if cut==2:raise RuntimeError("after current link")
            snapshot={"relative_path":evidence[2],"sha256":evidence[4],"size_bytes":7,"original_name":"synthetic.pdf"}
            fa=hf(c,"FACT-10","work",1,{"meaning_and_occurred":{"meaning":"assignment","occurred":None}})
            sql(c,"insert into history_document(fact_id,document_id,slot,snapshot) values(%s,%s,'assignment_basis',%s)",(fa,did,Jsonb(snapshot)))
            if cut==3:raise RuntimeError("after assignment fact and slot")
            fd=hf(c,"FACT-08","document",did,{"initial_archive_context":snapshot})
            sql(c,"insert into history_reference(fact_id,target_fact_id,role) values(%s,%s,'initial_assignment')",(fd,fa))
            if cut==4:raise RuntimeError("after initial fact and reference")
            r={"kind":"changed","document_id":did}
            sql(c,"update command_attempt set status='confirmed',result=%s where token=%s",(Jsonb(r),token))
            if cut==5:raise RuntimeError("after receipt")
            return r
units=[prepare() for _ in range(3)]
r1=finalize(units[0]);r2=finalize(units[1])
def counts():
    return (one(db,"select count(*) from document"),one(db,"select count(*) from work_document"),one(db,"select count(*) from history_fact"),one(db,"select count(*) from history_document"),one(db,"select count(*) from history_reference"),one(db,"select state from work where id=1"),one(db,"select status from command_attempt where token=%s",(units[2][0],)))
for cut in range(1,6):
    try:finalize(units[2],cut)
    except RuntimeError:pass
    else:raise AssertionError("cut did not execute")
    check(f"T11/T12/full-shape-file-cut/{cut}",counts(),(2,2,4,2,2,"open","pending"))
    check(f"T12/file-preserved/{cut}",sha(units[2][2])==hashlib.sha256(b"payload").hexdigest(),True)
check("T12/two-of-three",(counts(),r1["document_id"]!=r2["document_id"]),( (2,2,4,2,2,"open","pending"),True))
r3=finalize(units[2]);check("T12/three-independent-originals",counts(),(3,3,6,3,3,"open","confirmed"))
check("T13/equal-hash-independent",rows(db,"select count(*),count(distinct sha256),count(distinct relative_path) from document"),[(3,1,3)])
for unit in units:
    unit[1].unlink();syncdir(unit[1].parent)
check("T12/retry-after-cleanup",finalize(units[2]),r3)
check("T12/retry-no-new-facts",counts(),(3,3,6,3,3,"open","confirmed"))
# Real P01 relation correction: preserving independent A; recompute SQL from uncorrected FACT10.
did=r1["document_id"]
a=one(db,"select id from history_fact where kind='FACT-10' order by id limit 1")
with conn() as c:
    with c.transaction():
        sql(c,"select id from work where id in (1,2) order by id for no key update")
        sql(c,"select id from document where id=%s for no key update",(did,))
        aa=hf(c,"FACT-10","work",1,{"meaning_and_occurred":{"meaning":"actual_receipt_or_use","occurred":None}})
        bb=hf(c,"FACT-10","work",2,{"meaning_and_occurred":{"meaning":"assignment","occurred":None}})
        for f in (aa,bb):sql(c,"insert into history_document(fact_id,document_id,slot,snapshot) values(%s,%s,'assignment_basis','{}')",(f,did))
        sql(c,"insert into work_document(work_id,document_id,purpose) values(2,%s,'basis')",(did,))
        fc=hf(c,"FACT-11","work",1,{"reason":"synthetic correction"})
        sql(c,"insert into history_reference(fact_id,target_fact_id,role) values(%s,%s,'corrected_assignment'),(%s,%s,'replacement_assignment')",(fc,a,fc,bb))
        sql(c,"delete from work_document l where document_id=%s and not exists(select 1 from history_fact f join history_document h on h.fact_id=f.id where f.kind='FACT-10' and f.work_id=l.work_id and h.document_id=l.document_id and h.slot='assignment_'||l.purpose and not exists(select 1 from history_reference r where r.target_fact_id=f.id and r.role='corrected_assignment'))",(did,))
check("T04/independent-A-preserved",rows(db,"select work_id,purpose from work_document where document_id=%s order by work_id",(did,)),[(1,"basis"),(2,"basis")])
check("T04/previous-archive-reference-unchanged",one(db,"select count(*) from history_reference where target_fact_id=%s and role='initial_assignment'",(a,)),1)
# Close with snapshots/causal reminders and actual rollback, then positive commit.
rid=one(db,"insert into reminder(work_id,attention_at,state) values(1,now(),'active') returning id")
tc=uuid.uuid4()
def close_work(cut):
    with conn() as c:
        with c.transaction():
            create_attempt(c,tc,"OP-06")
            sql(c,"select id from work where id=1 for no key update")
            sql(c,"select id from document where id=%s for no key update",(did,))
            sql(c,"update work set state='completed' where id=1")
            if cut==1:raise RuntimeError()
            f=hf(c,"FACT-04","work",1,{"performed_date":"2026-01-01","result_text":"synthetic"})
            sql(c,"insert into history_document(fact_id,document_id,slot,snapshot) values(%s,%s,'completion_original',%s)",(f,did,Jsonb({"original_name":"synthetic.pdf"})))
            if cut==2:raise RuntimeError()
            sql(c,"update reminder set state='stopped' where id=%s",(rid,))
            fr=hf(c,"FACT-22","reminder",rid,{"reason":"work completed"})
            sql(c,"insert into history_reference(fact_id,target_fact_id,role) values(%s,%s,'causal_closure')",(fr,f))
            if cut==3:raise RuntimeError()
            sql(c,"update command_attempt set status='confirmed',result='{\"kind\":\"changed\",\"work_id\":1}' where token=%s",(tc,))
            if cut==4:raise RuntimeError()
def close_counts():
    return (one(db,"select state from work where id=1"),one(db,"select state from reminder where id=%s",(rid,)),one(db,"select count(*) from history_fact where kind in ('FACT-04','FACT-22')"),one(db,"select count(*) from history_reference where role='causal_closure'"),one(db,"select count(*) from command_attempt where token=%s",(tc,)))
for cut in range(1,5):
    try:close_work(cut)
    except RuntimeError:pass
    else:raise AssertionError("cut did not execute")
    check(f"T11/full-shape-close-cut/{cut}",close_counts(),("open","active",0,0,0))
close_work(None)
check("T11/full-shape-close-confirmed",close_counts(),("completed","stopped",2,1,1))
check("T11/frozen-completion-slot",one(db,"select count(*) from history_document where slot='completion_original' and document_id=%s",(did,)),1)

# Both real identifier root shapes, actual hash index and high-entropy long input.
long="".join(hashlib.sha256(str(i).encode()).hexdigest() for i in range(200))
for parent,pid in [("work",1),("document",did)]:
    table=parent+"_identifier";fk=parent+"_id"
    sql(db,f"create index diag_{parent}_raw_hash on {table} using hash(raw_value)")
    barrier=threading.Barrier(4)
    def insert_exact(i):
        with conn() as c:
            barrier.wait(5)
            with c.transaction():
                sql(c,f"select id from {parent} where id=%s for no key update",(pid,))
                if one(c,f"select exists(select 1 from {table} where {fk}=%s and kind is null and raw_value=%s)",(pid,long)):return "noop"
                sql(c,f"insert into {table}({fk},raw_value,kind) values(%s,%s,null)",(pid,long));return "ok"
    with cf.ThreadPoolExecutor(max_workers=4) as pool:r=list(pool.map(insert_exact,range(4)))
    check("T10/"+parent+"-four-actors",(r.count("ok"),one(db,f"select count(*) from {table} where raw_value=%s",(long,))),(1,1))
    sql(db,f"insert into {table}({fk},raw_value,kind) values(%s,'001',null),(%s,'1',null),(%s,'001','waybill')",(pid,pid,pid))
    check("T10/"+parent+"-exact",rows(db,f"select raw_value,kind from {table} where raw_value in ('001','1') order by raw_value,kind nulls first"),[("001",None),("001","waybill"),("1",None)])
# Real two-session monotonic per-root allocation under W with wall-clock reversal.
import time
with conn() as a,conn() as b:
    sql(a,"begin");sql(a,"select id from work where id=2 for no key update")
    first=one(a,"insert into history_fact(kind,work_id,actor_id,actor_label,recorded_at,payload) values('FACT-07',2,1,'Synthetic','2026-12-18T10:00:00Z','{}') returning id")
    def second():
        with b.transaction():
            sql(b,"select id from work where id=2 for no key update")
            return one(b,"insert into history_fact(kind,work_id,actor_id,actor_label,recorded_at,payload) values('FACT-07',2,1,'Synthetic','2026-12-18T09:00:00Z','{}') returning id")
    with cf.ThreadPoolExecutor(max_workers=1) as pool:
        future=pool.submit(second)
        deadline=time.monotonic()+3
        while time.monotonic()<deadline:
            if one(db,"select cardinality(pg_blocking_pids(%s))",(b.info.backend_pid,)):break
            time.sleep(.005)
        else:raise AssertionError("no second session waiting")
        sql(a,"commit");later=future.result(8)
check("T06/id-vs-clock",(later>first,one(db,"select id from history_fact where work_id=2 and kind='FACT-07' order by recorded_at desc,id desc limit 1")==first,one(db,"select id from history_fact where work_id=2 and kind='FACT-07' order by id desc limit 1")==later),(True,True,True))

print("N06-E P01-R SCHEMA COMPLETE",len(checks),"checks",flush=True)
