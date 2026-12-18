"""N07 narrow receipt equivalence, actual P01-R DDL vs wide candidate.
Synthetic PostgreSQL only. No application behavior inferred from local constraints."""
import json,sys,uuid,hashlib,time,random,statistics,math,threading,concurrent.futures as cf
from pathlib import Path
import psycopg
from psycopg.types.json import Jsonb
out=Path(sys.argv[1]);dsn="host=127.0.0.1 port=55439 dbname=postgres user=postgres"
db=psycopg.connect(dsn,autocommit=True)
def conn():
    c=psycopg.connect(dsn,autocommit=True);c.execute("set search_path=p01,public;set lock_timeout='5s';set statement_timeout='15s'");return c
def sql(q,p=None,c=db):return c.execute(q,p)
def rows(q,p=None,c=db):return sql(q,p,c).fetchall()
def one(q,p=None,c=db):return sql(q,p,c).fetchone()[0]
def dump(n,x):(out/n).write_text(json.dumps(x,indent=2,default=str))
checks=[];profiles=[];plans=[]
def check(n,a,b):
    checks.append(dict(name=n,actual=a,expected=b,ok=a==b));dump("checks.json",checks)
    if a!=b:raise AssertionError((n,a,b))
sql(Path(__file__).with_name("p01r.sql").read_text())
sql("insert into public.diag_auth_identity(id) values(1);insert into direction(label,is_active,code) values('A',true,'A');insert into operation_kind(label,is_active,code) values('A',true,'A');insert into document_kind(label,is_active,code) values('A',true,'A');insert into work(direction_id,operation_kind_id,state,priority) values(1,1,'open','normal')")
sql("""
create table wide_attempt(
 token uuid primary key,
 actor_id bigint not null references public.diag_auth_identity,
 operation text not null check(operation ~ '^OP-(0[1-9]|1[0-9]|2[0-5])$'),
 intent_digest text not null check(intent_digest ~ '^[0-9a-f]{64}$'),
 scope jsonb not null check(jsonb_typeof(scope)='object'),
 status text not null check(status in ('pending','confirmed','abandoned')),
 result jsonb,
 created_at timestamptz not null,
 work_id bigint references work,
 relative_path text unique check(octet_length(relative_path)<=240 and relative_path ~ '^d-[0-9]+/[0-9]{4}(/(0[1-9]|1[0-2]))?/k-[0-9]+/[0-9a-f]{32}(\.[a-z0-9]{1,10})?$' and split_part(regexp_replace(relative_path,'^.*/',''),'.',1)=replace(token::text,'-','')),
 size_bytes bigint check(size_bytes>=0),
 sha256 text check(sha256 ~ '^[0-9a-f]{64}$'),
 stage_key text unique check(stage_key ~ '^[a-z0-9-]{1,64}$'),
 stage_identity jsonb check(stage_identity is null or jsonb_typeof(stage_identity)='object'),
 check((status='confirmed' and result is not null and jsonb_typeof(result)='object') or (status<>'confirmed' and result is null)),
 check((stage_key is null)=(stage_identity is null)),
 check((operation in ('OP-09','OP-13') and work_id is not null and relative_path is not null and size_bytes is not null and sha256 is not null) or (operation not in ('OP-09','OP-13') and num_nonnulls(work_id,relative_path,size_bytes,sha256,stage_key,stage_identity)=0))
);
create role n07_runtime login;
grant usage on schema p01 to n07_runtime;
grant select on command_attempt,archive_attempt,wide_attempt to n07_runtime;
grant insert(token,actor_id,operation,intent_digest,scope,status,result,created_at),update(status,result) on command_attempt to n07_runtime;
grant insert(attempt_id,work_id,relative_path,size_bytes,sha256,stage_key,stage_identity),update(stage_key,stage_identity) on archive_attempt to n07_runtime;
grant insert(token,actor_id,operation,intent_digest,scope,status,result,created_at,work_id,relative_path,size_bytes,sha256,stage_key,stage_identity),update(status,result,stage_key,stage_identity) on wide_attempt to n07_runtime;
""")
def loc(t):return "d-1/2026/12/k-1/"+t.hex+".pdf"
def create(c,t,variant,file,op=None):
    op=op or ("OP-09" if file else "OP-03")
    args=(t,1,op,"a"*64,Jsonb({"work_id":1}))
    if variant=="A":
        sql("insert into command_attempt(token,actor_id,operation,intent_digest,scope,status,created_at) values(%s,%s,%s,%s,%s,'pending',now())",args,c)
        if file:sql("insert into archive_attempt(attempt_id,work_id,relative_path,size_bytes,sha256) values(%s,1,%s,7,%s)",(t,loc(t),"b"*64),c)
    else:
        sql("insert into wide_attempt(token,actor_id,operation,intent_digest,scope,status,created_at,work_id,relative_path,size_bytes,sha256) values(%s,%s,%s,%s,%s,'pending',now(),%s,%s,%s,%s)",args+(1 if file else None,loc(t) if file else None,7 if file else None,"b"*64 if file else None),c)
def names(v):return ("command_attempt","archive_attempt","attempt_id") if v=="A" else ("wide_attempt","wide_attempt","token")
def acquire(c,t,v,file):
    a,f,fk=names(v)
    r=rows(f"select actor_id,operation,intent_digest,scope,status,result from {a} where token=%s for update",(t,),c)[0]
    if file:rows(f"select work_id,relative_path,size_bytes,sha256,stage_key,stage_identity from {f} where {fk}=%s"+(" for update" if v=="A" else ""),(t,),c)
    return r
def bind(c,t,v,key):
    a,f,fk=names(v);r=acquire(c,t,v,True)
    if r[4]!="pending":return 0
    return sql(f"update {f} set stage_key=%s,stage_identity='{{\"v\":1}}' where {fk}=%s and stage_key is null",(key,t),c).rowcount
def confirm(c,t,v,file):
    a,f,fk=names(v);r=acquire(c,t,v,file)
    if r[4]!="pending":return 0
    if file and one(f"select stage_key is null from {f} where {fk}=%s",(t,),c):return 0
    return sql(f"update {a} set status='confirmed',result='{{\"kind\":\"changed\",\"id\":1}}' where token=%s and status='pending'",(t,),c).rowcount
def reject(n,q,p,expect,c=db):
    sql("begin",c=c);err=None
    try:sql(q,p,c)
    except psycopg.Error as e:err=e.sqlstate
    finally:sql("rollback",c=c)
    check(n,err,expect)
# same local checks where corresponding attributes exist
for v in ("A","B"):
    a,f,fk=names(v);t=uuid.uuid4()
    with conn() as c:
        with c.transaction():create(c,t,v,True)
        for label,q,p,e in [
        ("bad-digest",f"update {a} set intent_digest='bad' where token=%s",(t,),"23514"),
        ("bad-scope",f"update {a} set scope='[]' where token=%s",(t,),"23514"),
        ("confirmed-no-result",f"update {a} set status='confirmed' where token=%s",(t,),"23514"),
        ("bad-path",f"update {f} set relative_path='../foreign' where {fk}=%s",(t,),"23514"),
        ("wrong-token",f"update {f} set relative_path=%s where {fk}=%s",(loc(uuid.uuid4()),t),"23514"),
        ("bad-size",f"update {f} set size_bytes=-1 where {fk}=%s",(t,),"23514"),
        ("half-stage",f"update {f} set stage_key='key' where {fk}=%s",(t,),"23514")]:reject(v+"/"+label,q,p,e,c)
        # 4 actual simultaneous bindings; conditional transition, not global replay.
        barrier=threading.Barrier(4)
        def contender(i):
            with conn() as cc:
                barrier.wait(5)
                with cc.transaction():return bind(cc,t,v,"stage-"+str(i))
        with cf.ThreadPoolExecutor(max_workers=4) as pool:r=list(pool.map(contender,range(4)))
        check(v+"/single-bind",sum(r),1)
        with c.transaction():check(v+"/confirm-once",confirm(c,t,v,True),1)
        with c.transaction():check(v+"/terminal-no-rebind",bind(c,t,v,"replacement"),0);check(v+"/terminal-no-reconfirm",confirm(c,t,v,True),0)
        # Intentional local ACL gap: direct runtime UPDATE allowed for mutable columns.
        rt=psycopg.connect(dsn.replace("user=postgres","user=n07_runtime"),autocommit=True);sql("set search_path=p01,public",c=rt)
        reject(v+"/runtime-path",f"update {f} set relative_path='bad' where {fk}=%s",(t,),"42501",rt)
        reject(v+"/runtime-token",f"update {a} set token=%s where token=%s",(uuid.uuid4(),t),"42501",rt)
        reject(v+"/runtime-delete",f"delete from {a} where token=%s",(t,),"42501",rt)
        reject(v+"/expected-terminal-reversal",f"update {a} set status='pending',result=null where token=%s",(t,),None,rt)
        reject(v+"/expected-stage-rebind",f"update {f} set stage_key='replacement',stage_identity='{{}}' where {fk}=%s",(t,),None,rt)
        rt.close()
# wide local type check blocks a reservation for DB-only; split has cross-table gap
t=uuid.uuid4()
with conn() as c:
    with c.transaction():create(c,t,"A",False)
    reject("A/db-only-file-gap","insert into archive_attempt(attempt_id,work_id,relative_path,size_bytes,sha256) values(%s,1,%s,7,%s)",(t,loc(t),"b"*64),None,c)
t=uuid.uuid4()
with conn() as c:
    with c.transaction():create(c,t,"B",False)
    reject("B/db-only-file-blocked","update wide_attempt set work_id=1,relative_path=%s,size_bytes=7,sha256=%s where token=%s",(loc(t),"b"*64,t),"23514",c)
# B requires initial file attrs; A can have committed missing reservation (cross-row cardinality)
t=uuid.uuid4()
with conn() as c:
    with c.transaction():create(c,t,"A",False,"OP-09")
    check("A/file-missing-reservation-gap",one("select count(*) from archive_attempt where attempt_id=%s",(t,),c),0)
    reject("B/file-missing-reservation-blocked","insert into wide_attempt(token,actor_id,operation,intent_digest,scope,status,created_at) values(%s,1,'OP-09',%s,'{}','pending',now())",(t,"a"*64),"23514",c)
# Fair same-path technical-only latency under equivalent guarded outcomes; no domain or file IO.
sql("truncate archive_attempt,command_attempt,wide_attempt")
rng=random.Random(708)
def trial(c,t,v,file):
    with c.transaction():
        create(c,t,v,file)
        if not file:confirm(c,t,v,False)
    if file:
        with c.transaction():bind(c,t,v,"s-"+t.hex)
        with c.transaction():confirm(c,t,v,True)
for file in (False,True):
    v={"A":[],"B":[]}
    for batch in range(10):
        with conn() as c:
            for rep in range(20):
                order=["A","B"];rng.shuffle(order)
                for k in order:
                    t=uuid.uuid4();start=time.perf_counter_ns();trial(c,t,k,file)
                    v[k].append(dict(batch=batch,rep=rep,ms=(time.perf_counter_ns()-start)/1e6,blocks=0))
    s={k:dict(n=len(z),median_ms=statistics.median(x["ms"] for x in z),p95_ms=sorted(x["ms"] for x in z)[math.ceil(.95*len(z))-1],median_blocks=0) for k,z in v.items()}
    profiles.append(dict(name="I03b/"+("file" if file else "db"),raw=v,summary=s));dump("profiles.json",profiles)
    print(profiles[-1]["name"],s,flush=True)
check("confirmed-counts",(one("select count(*) from command_attempt where status='confirmed'"),one("select count(*) from wide_attempt where status='confirmed'")),(400,400))
check("bound-counts",(one("select count(*) from archive_attempt where stage_key is not null"),one("select count(*) from wide_attempt where stage_key is not null")),(200,200))
dump("sizes.json",rows("select relname,pg_total_relation_size(oid) from pg_class where relname in ('command_attempt','archive_attempt','wide_attempt') order by relname"))
dump("environment.json",rows("select version(),current_setting('fsync'),current_setting('synchronous_commit')"))
dump("catalog.json",rows("select conrelid::regclass::text,conname,pg_get_constraintdef(oid) from pg_constraint where conrelid in ('command_attempt'::regclass,'archive_attempt'::regclass,'wide_attempt'::regclass) order by 1,2"))
print("N07 RECEIPT COMPLETE",len(checks),len(profiles),flush=True)
