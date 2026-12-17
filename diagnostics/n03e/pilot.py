"""N03-E pilot: reduced SQL fixtures, no Django/app/deployment."""
import json, random, statistics, sys, platform, hashlib, subprocess
from pathlib import Path
import psycopg
out=Path(sys.argv[1])
rng=random.Random(271828)
db=psycopg.connect("host=127.0.0.1 port=55439 dbname=postgres user=postgres",autocommit=True)
def run(sql,args=None):
    with db.cursor() as c:
        c.execute(sql,args)
        return c.fetchall() if c.description else None
def write(name,data):
    (out/name).write_text(json.dumps(data,ensure_ascii=False,indent=2,default=str))
env=run("select version(), current_setting('server_encoding'), (select datcollate from pg_database where datname=current_database()), current_setting('shared_buffers'), current_setting('work_mem'), current_setting('fsync'), current_setting('jit'), current_setting('max_parallel_workers_per_gather')")[0]
write("environment.json",{"pg":env,"python":platform.python_version(),"machine":platform.machine(),"cpu":subprocess.check_output(["lscpu"],text=True),"seed":271828,"scope":"pilot; reduced fixtures; warm cache; server execution time EXPLAIN; 5 batches x 4 observations; no P95 claim"})
queries=[]; results=[]; plans=[]; assertions=[]
def check(name,actual,expected):
    ok=actual==expected
    assertions.append({"name":name,"ok":ok,"count":len(actual) if isinstance(actual,list) else None,"sha256":hashlib.sha256(repr(actual).encode()).hexdigest()})
    if not ok: raise AssertionError((name,str(actual)[:300],str(expected)[:300]))
def pair(name,a,b,expected):
    queries.append({"name":name,"a":a,"b":b})
    for label,q in [("A",a),("B",b)]:
        check(name+"/"+label,run(q),expected)
        run(q)
    samples={"A":[],"B":[]}
    for series in range(5):
        for repeat in range(4):
            order=[("A",a),("B",b)]; rng.shuffle(order)
            for label,q in order:
                doc=run("EXPLAIN (ANALYZE, BUFFERS, WAL, FORMAT JSON) "+q)[0][0][0]
                root=doc["Plan"]
                rec={"profile":name,"candidate":label,"series":series,"repeat":repeat,"execution_ms":doc["Execution Time"],"planning_ms":doc["Planning Time"],"shared_hit":root.get("Shared Hit Blocks",0),"shared_read":root.get("Shared Read Blocks",0),"temp_read":root.get("Temp Read Blocks",0),"temp_written":root.get("Temp Written Blocks",0),"rows":root["Actual Rows"]}
                samples[label].append(rec)
                if series==0 and repeat==0: plans.append({"profile":name,"candidate":label,"plan":doc})
    summary={k:{"n":len(v),"median_ms":statistics.median(x["execution_ms"] for x in v),"min_ms":min(x["execution_ms"] for x in v),"max_ms":max(x["execution_ms"] for x in v),"median_buffers":statistics.median(x["shared_hit"]+x["shared_read"] for x in v),"series_medians":[statistics.median(x["execution_ms"] for x in v if x["series"]==s) for s in range(5)]} for k,v in samples.items()}
    results.append({"name":name, "summary":summary,"raw":samples})
    print(name,json.dumps(summary),flush=True)
    checkpoint()
def checkpoint():
    write("results.json",results);write("plans.json",plans);write("queries.json",queries);write("assertions.json",assertions)
def ddl(sql): run(sql)
def size(names):
    return run("select relname,pg_relation_size(oid),pg_indexes_size(oid),pg_total_relation_size(oid) from pg_class where relname=any(%s) order by relname",(names,))
sizes={}
# E01: one root per profile; many assertions, corrections invalidate exact assertions.
ddl("""
create table a_fact(id bigint primary key,work_id bigint not null,doc_id bigint not null,purpose text not null);
create table a_correction(target bigint primary key references a_fact);
create table a_current(work_id bigint,doc_id bigint,purpose text,primary key(work_id,doc_id,purpose));
create index a_fact_work on a_fact(work_id,doc_id,purpose);
create index a_fact_doc on a_fact(doc_id,work_id,purpose);
create index a_current_doc on a_current(doc_id,work_id,purpose);
""")
expect=[]
for w,n in enumerate([25,100,1000,10000],1):
    rows=[(w*100000+i,w,1+i%7,"basis" if i%2 else "result") for i in range(1,n+1)]
    invalid={r[0] for i,r in enumerate(rows) if i%5!=0}
    keys=sorted({r[1:] for r in rows if r[0] not in invalid});expect.extend(keys)
    with db.cursor() as c:
        c.executemany("insert into a_fact values(%s,%s,%s,%s)",rows)
        c.executemany("insert into a_correction values(%s)",[(x,) for x in sorted(invalid)])
        c.executemany("insert into a_current values(%s,%s,%s)",keys)
ddl("vacuum analyze a_fact");ddl("vacuum analyze a_correction");ddl("vacuum analyze a_current")
for w,n in enumerate([25,100,1000,10000],1):
    pair(f"E01/work/{n}",f"select work_id,doc_id,purpose from a_current where work_id={w} order by 1,2,3",f"select distinct f.work_id,f.doc_id,f.purpose from a_fact f where work_id={w} and not exists(select 1 from a_correction c where c.target=f.id) order by 1,2,3",sorted(x for x in expect if x[0]==w))
for doc in [1,7,999]:
    pair(f"E01/reverse/{doc}",f"select work_id,doc_id,purpose from a_current where doc_id={doc} order by 1,2,3",f"select distinct f.work_id,f.doc_id,f.purpose from a_fact f where doc_id={doc} and not exists(select 1 from a_correction c where c.target=f.id) order by 1,2,3",sorted(x for x in expect if x[1]==doc))
sizes["E01"]=size(["a_fact","a_correction","a_current"])
# E02: same raw typed values, exact equality, SQL null kind represented by JSON null.
ddl("""
create table i_parent(id bigint primary key);
create table i_row(owner bigint not null references i_parent,kind text,raw text not null);
create index i_row_raw on i_row(raw,kind,owner);
create table i_json(id bigint primary key,ids jsonb not null check(jsonb_typeof(ids)='array'));
create index i_json_gin on i_json using gin(ids jsonb_path_ops);
""")
data={}
for i in range(1,10001):
    data[i]=[("PL",f"{i:07d}"),(None,str(i)),("VIN",f"V{i:07d}"),("PL","COMMON" if i%10==0 else f"C{i}")]
with db.cursor() as c:
    c.executemany("insert into i_parent values(%s)",[(i,) for i in data])
    c.executemany("insert into i_row values(%s,%s,%s)",[(i,k,v) for i,vals in data.items() for k,v in vals])
    c.executemany("insert into i_json values(%s,%s::jsonb)",[(i,json.dumps([{"kind":k,"raw":v} for k,v in vals])) for i,vals in data.items()])
for t in ["i_parent","i_row","i_json"]:ddl("vacuum analyze "+t)
for n in [1,20,200,2000]:
    terms=[("PL",f"{i:07d}") for i in range(1,n+1)]
    terms += [(None,"1"),("PL","COMMON"),("PL","1"),("PL","NOTFOUND")]
    expected=sorted((i,) for i,v in data.items() if set(v).intersection(terms))
    # same typed input relation for both; DISTINCT owner result
    values=",".join("("+("NULL::text" if k is None else "'"+k+"'")+",'"+v+"')" for k,v in terms)
    q="with terms(kind,raw) as (values "+values+") "
    pair(f"E02/typed/{n}+4",q+"select distinct r.owner from terms t join i_row r on r.raw=t.raw and r.kind is not distinct from t.kind order by 1",q+"select distinct p.id from terms t join i_json p on p.ids @> jsonb_build_array(jsonb_build_object('kind',t.kind,'raw',t.raw)) order by 1",expected)
sizes["E02"]=size(["i_parent","i_row","i_json"])
# E03 reduced subject comparison: work/document subset; 2 of 5 split kinds.
ddl("""
create table h_work(id bigint primary key);
create table h_doc(id bigint primary key);
create table h_one(id bigint primary key,kind text not null,work_id bigint references h_work,doc_id bigint references h_doc,recorded_at timestamptz not null,payload jsonb not null check(jsonb_typeof(payload)='object'),check((kind='work' and work_id is not null and doc_id is null) or (kind='doc' and doc_id is not null and work_id is null)));
create table h_base(id bigint primary key,kind text not null,recorded_at timestamptz not null,payload jsonb not null);
create table h_sw(id bigint primary key references h_base,work_id bigint not null references h_work);
create table h_sd(id bigint primary key references h_base,doc_id bigint not null references h_doc);
create index h_one_work on h_one(work_id,recorded_at desc,id desc);
create index h_sw_work on h_sw(work_id,id desc);
insert into h_work select generate_series(1,4);
insert into h_doc select generate_series(1,4);
""")
hist={}
for w,n in enumerate([25,100,1000,10000],1):
    hist[w]=[]
    with db.cursor() as c:
        for i in range(1,n+1):
            fid=w*100000+i
            ts=f"2026-01-{i%28+1:02d}T12:00:00+00:00"; payload=json.dumps({"value":i})
            hist[w].append((fid,ts,i))
        c.executemany("insert into h_one values(%s,'work',%s,null,%s,%s::jsonb)",[(f,w,t,json.dumps({"value":i})) for f,t,i in hist[w]])
        c.executemany("insert into h_base values(%s,'work',%s,%s::jsonb)",[(f,t,json.dumps({"value":i})) for f,t,i in hist[w]])
        c.executemany("insert into h_sw values(%s,%s)",[(f,w) for f,t,i in hist[w]])
        c.executemany("insert into h_one values(%s,'doc',null,%s,%s,%s::jsonb)",[(f+1000000,w,t,json.dumps({"value":i})) for f,t,i in hist[w]])
        c.executemany("insert into h_base values(%s,'doc',%s,%s::jsonb)",[(f+1000000,t,json.dumps({"value":i})) for f,t,i in hist[w]])
        c.executemany("insert into h_sd values(%s,%s)",[(f+1000000,w) for f,t,i in hist[w]])
for t in ["h_one","h_base","h_sw","h_sd"]:ddl("vacuum analyze "+t)
for w,n in enumerate([25,100,1000,10000],1):
    expected=[(f,i) for f,t,i in sorted(hist[w],key=lambda x:(x[1],x[0]),reverse=True)[:25]]
    pair(f"E03/history/{n}",f"select id,(payload->>'value')::int from h_one where work_id={w} order by recorded_at desc,id desc limit 25",f"select b.id,(b.payload->>'value')::int from h_sw s join h_base b on b.id=s.id where s.work_id={w} order by b.recorded_at desc,b.id desc limit 25",expected)
sizes["E03"]=size(["h_one","h_base","h_sw","h_sd"])
# E05 clock reversal: insertion/transition order vs display order.
ddl("create table closure(id bigint primary key,work_id bigint not null,kind text not null,recorded_at timestamptz not null,result text); insert into closure values(1,1,'complete','2026-01-03','old'),(2,1,'reopen','2026-01-04',null),(3,1,'complete','2026-01-02','new'),(4,2,'complete','2026-01-01','direct')")
check("E05/transition_order",run("select result from closure where work_id=1 and kind='complete' order by id desc limit 1"),[("new",)])
check("E05/wall_clock_counterexample",run("select result from closure where work_id=1 and kind='complete' order by recorded_at desc,id desc limit 1"),[("old",)])
# E07 local checks and ACL; no claims about cross-row enforcement.
ddl("create role n03e_runtime nologin; grant select,insert on h_one to n03e_runtime")
def reject(name,sql,code):
    try: run(sql)
    except psycopg.Error as e: check(name,e.sqlstate,code)
    else: raise AssertionError(name+" accepted")
reject("E07/wrong_subject","insert into h_one values(9999999,'work',null,1,now(),'{}')","23514")
reject("E07/wrong_fk","insert into h_one values(9999999,'work',9999,null,now(),'{}')","23503")
reject("E07/nonobject","insert into h_one values(9999999,'work',1,null,now(),'[]')","23514")
run("set role n03e_runtime")
reject("E07/update_history","update h_one set payload='{}'","42501")
reject("E07/delete_history","delete from h_one","42501")
reject("E07/truncate_history","truncate h_one","42501")
run("reset role")
write("sizes.json",sizes)
checkpoint()
print("PILOT COMPLETE",len(results),len(assertions),flush=True)
