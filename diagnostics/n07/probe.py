"""N07 diagnostics only: no Django, no production data."""
import json,sys,random,statistics,math,time,uuid,hashlib
from pathlib import Path
import psycopg
from psycopg.types.json import Jsonb
out=Path(sys.argv[1]); dsn="host=127.0.0.1 port=55439 dbname=postgres user=postgres"
db=psycopg.connect(dsn,autocommit=True)
checks=[]; profiles=[]; plans=[]
def dump(n,x):(out/n).write_text(json.dumps(x,indent=2,default=str))
def check(n,a,b):
    checks.append(dict(name=n,actual=a,expected=b,ok=a==b));dump("checks.json",checks)
    if a!=b:raise AssertionError((n,a,b))
def rows(q,p=None,c=db):return c.execute(q,p).fetchall()
def one(q,p=None,c=db):return c.execute(q,p).fetchone()[0]
def sql(q,p=None,c=db):return c.execute(q,p)
rng=random.Random(707)
dump("environment.json",rows("select version(),current_setting('fsync'),current_setting('synchronous_commit'),current_setting('transaction_isolation')"))
def pair(n,a,b,expected):
    check(n+"/A",rows(a),expected);check(n+"/B",rows(b),expected)
    v={"A":[],"B":[]}
    for batch in range(10):
        with psycopg.connect(dsn,autocommit=True) as c:
            rows(a,c=c);rows(b,c=c)
            for rep in range(20):
                order=[("A",a),("B",b)];rng.shuffle(order)
                for k,q in order:
                    x=one("explain (analyze,buffers,format json) "+q,c=c)[0];p=x["Plan"]
                    v[k].append(dict(batch=batch,rep=rep,ms=x["Execution Time"],blocks=p.get("Shared Hit Blocks",0)+p.get("Shared Read Blocks",0)))
                    if batch==0 and rep==0:plans.append(dict(profile=n,candidate=k,query=q,plan=x))
    s={k:dict(n=len(z),median_ms=statistics.median(x["ms"] for x in z),p95_ms=sorted(x["ms"] for x in z)[math.ceil(.95*len(z))-1],median_blocks=statistics.median(x["blocks"] for x in z)) for k,z in v.items()}
    profiles.append(dict(name=n,raw=v,summary=s));dump("profiles.json",profiles);dump("plans.json",plans)
    print(n,s,flush=True)
# Five subject groups: catalog group preserves five distinct FK targets.
groups=["work","document","request","reminder","direction","operation_kind","document_kind","organization","site"]
kinds=["FACT-01","FACT-08","FACT-13","FACT-19"]+["FACT-23"]*5
for g in groups:sql(f"create table subject_{g}(id bigint primary key);insert into subject_{g} select generate_series(1,4)")
sql("create table unified(id bigint primary key,kind text not null,recorded_at timestamptz not null,payload jsonb not null,"+",".join(f"{g}_id bigint references subject_{g}" for g in groups)+",check(num_nonnulls("+",".join(g+"_id" for g in groups)+")=1),check("+" or ".join(f"(kind='{k}' and {g}_id is not null)" for g,k in zip(groups,kinds))+"))")
sql("create table split_base(id bigint primary key,kind text not null,recorded_at timestamptz not null,payload jsonb not null)")
sql("create index split_time on split_base(recorded_at desc,id desc)")
catalog=groups[4:]
sql("create table split_catalog(id bigint primary key references split_base,"+",".join(f"{g}_id bigint references subject_{g}" for g in catalog)+",check(num_nonnulls("+",".join(g+"_id" for g in catalog)+")=1))")
data={}
for gi,(g,k) in enumerate(zip(groups,kinds)):
    st="split_catalog" if g in catalog else "split_"+g
    col=g+"_id" if g in catalog else "subject_id"
    if g not in catalog:sql(f"create table {st}(id bigint primary key references split_base,subject_id bigint not null references subject_{g})")
    sql(f"create index split_{g}_subject on {st}({col},id desc);create index unified_{g}_time on unified({g}_id,recorded_at desc,id desc)")
    for w,n in enumerate([25,100,1000,10000],1):
        vals=[(gi*1000000+w*100000+i,k,f"2026-01-{i%28+1:02d}T12:00:00+00:00",Jsonb({"v":i}),w) for i in range(1,n+1)]
        data[g,w]=[(r[0],r[2],i) for i,r in enumerate(vals,1)]
        with db.cursor() as c:
            c.executemany(f"insert into unified(id,kind,recorded_at,payload,{g}_id) values(%s,%s,%s,%s,%s)",vals)
            c.executemany("insert into split_base values(%s,%s,%s,%s)",[r[:4] for r in vals])
            c.executemany(f"insert into {st}(id,{col}) values(%s,%s)",[(r[0],r[4]) for r in vals])
for t in ["unified","split_base"]+["split_"+g for g in groups[:4]]+["split_catalog"]:sql("vacuum analyze "+t)
for g in groups:
    st="split_catalog" if g in catalog else "split_"+g
    col=g+"_id" if g in catalog else "subject_id"
    for w,n in [(1,25),(4,10000)]:
        expected=[(i,v) for i,t,v in sorted(data[g,w],key=lambda x:(x[1],x[0]),reverse=True)[:25]]
        a=f"select id,(payload->>'v')::int from unified where {g}_id={w} order by recorded_at desc,id desc limit 25"
        b=f"select b.id,(b.payload->>'v')::int from split_base b where exists(select 1 from {st} s where s.id=b.id and s.{col}={w}) order by b.recorded_at desc,b.id desc limit 25"
        pair(f"E03/{g}/{n}",a,b,expected)
# Cross-group type/attachment gap negative: split base can be committed without attachment or with wrong group.
sql("begin");sql("insert into split_base values(99999999,'FACT-01',now(),'{}')");sql("insert into split_document values(99999999,1)")
check("E03/split-wrong-group-admitted",one("select count(*) from split_document where id=99999999"),1);sql("rollback")
# Typed identifier extraction: only well-typed immediate elements; malformed siblings preserved, technical keys ignored.
sql("create table sf(id bigint primary key,work_id bigint not null,payload jsonb not null);create table sr(fact_id bigint primary key references sf);create table sl(work_id bigint,doc_id bigint,primary key(work_id,doc_id));create table sd(id bigint primary key,ids jsonb not null)")
fixtures=[
(1,1,{"ids":[{"kind":"PL","raw":"001"},{"kind":"PL","raw":1},{"kind":"PL","raw":"002"}],"technical":"SECRET"}),
(2,1,{"ids":[{"kind":None,"raw":"001"},{"kind":"VIN","raw":"001"}]}),
(3,2,{"ids":[{"kind":"PL","raw":"1"},{"kind":"PL","raw":"001"}]}),
(4,3,{"ids":{"kind":"PL","raw":"001"}}),
(5,3,{"ids":[None,{"kind":"PL","raw":"001","meta":{"raw":"SECRET"}},["001"],{"raw":"001"},{"kind":4,"raw":"001"}]}),
(6,4,{"ids":[{"kind":"PL","raw":"００１"},{"kind":"PL","raw":"001 "},{"kind":"PL","raw":"001"}]})]
with db.cursor() as c:c.executemany("insert into sf values(%s,%s,%s)",[(i,w,Jsonb(p)) for i,w,p in fixtures])
sql("insert into sr values(3);insert into sl values(1,1),(2,1),(4,2);insert into sd values(1,'[{\"kind\":\"PL\",\"raw\":\"001\"}]'),(2,'[{\"kind\":\"PL\",\"raw\":\"1\"}]')")
def values(p):
    z=p.get("ids")
    if not isinstance(z,list):return []
    return [(e["kind"],e["raw"]) for e in z if isinstance(e,dict) and "kind" in e and (e["kind"] is None or isinstance(e["kind"],str)) and isinstance(e.get("raw"),str)]
def pred(x):
    return f"jsonb_typeof({x})='object' and {x} ? 'kind' and jsonb_typeof({x}->'kind') in ('null','string') and jsonb_typeof({x}->'raw')='string'"
def expand(expr):return f"jsonb_array_elements(case when jsonb_typeof({expr})='array' then {expr} else '[]'::jsonb end)"
for kind,raw in [("PL","001"),(None,"001"),("VIN","001"),("PL","1"),("PL","002"),("PL","SECRET"),("PL","００１"),("PL","001 ")]:
    expect=sorted((i,w,i==3) for i,w,p in fixtures if (kind,raw) in values(p))
    source_array=expand("f.payload->'ids'")
    q=f"select distinct f.id,f.work_id,(r.fact_id is not null) from sf f cross join lateral {source_array} x left join sr r on r.fact_id=f.id where {pred('x')} and x->>'kind' is not distinct from %s and x->>'raw'=%s order by 1,2,3"
    check(f"E04/typed/{kind}/{raw}",rows(q,(kind,raw)),expect)
# One-hop relation evidence; no transitive promotion and separate direct/related labels.
q=f"select distinct l.work_id,d.id from sl l join sd d on d.id=l.doc_id cross join lateral {expand('d.ids')} x where {pred('x')} and x->>'kind'='PL' and x->>'raw'='001' order by 1,2"
check("E04/one-hop-related",rows(q),[(1,1),(2,1)])
# Guard mutation: authorization before mismatch, explicit retired value semantics.
sql("create table guard_actor(id int primary key,active boolean);insert into guard_actor values(1,true),(2,false);create table guard_receipt(token uuid primary key,actor int,digest text,result jsonb);create table guard_fact(id bigint generated always as identity primary key);create table guard_catalog(id int primary key,active boolean);insert into guard_catalog values(1,false)")
t=uuid.uuid4();sql("insert into guard_receipt values(%s,1,'original','{\"id\":1}')",(t,))
def guard(actor,token,digest):
    if not one("select active from guard_actor where id=%s",(actor,)):return "403"
    r=rows("select actor,digest,result from guard_receipt where token=%s",(token,))
    if r:
        if r[0][0]!=actor:return "404"
        if r[0][1]!=digest:return "409"
        return r[0][2]
    if not one("select active from guard_catalog where id=1"):return "400"
    return "new"
check("T07/denied-before-mismatch",guard(2,t,"other"),"403")
check("T09/replay-retired",guard(1,t,"original"),{"id":1})
check("T09/new-retired",guard(1,uuid.uuid4(),"original"),"400")
check("T07/no-fact",one("select count(*) from guard_fact"),0)
dump("sizes.json",rows("select relname,pg_total_relation_size(oid) from pg_class where relname in ('unified','split_base','split_work','split_document','split_request','split_reminder','split_catalog') order by relname"))
print("N07 COMPLETE",len(checks),len(profiles),flush=True)
