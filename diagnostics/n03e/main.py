"""N03-E pilot: reduced SQL fixtures, no Django/app/deployment."""
import json, random, statistics, sys, platform, hashlib, subprocess, math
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
write("environment.json",{"pg":env,"python":platform.python_version(),"machine":platform.machine(),"cpu":subprocess.check_output(["lscpu"],text=True),"seed":271828,"scope":"main targeted contrasts; reduced fixtures; warm cache; 10 paired batches x 20; shared host; descriptive P95; practical signal threshold jointly 20 percent and 0.2 ms, not SLO"})
queries=[]; results=[]; plans=[]; assertions=[]
def check(name,actual,expected):
    ok=actual==expected
    assertions.append({"name":name,"ok":ok,"count":len(actual) if isinstance(actual,list) else None,"sha256":hashlib.sha256(repr(actual).encode()).hexdigest()})
    if not ok: raise AssertionError((name,str(actual)[:300],str(expected)[:300]))
def pair(name,a,b,expected):
    global db
    queries.append({"name":name,"a":a,"b":b})
    for label,q in [("A",a),("B",b)]:
        check(name+"/"+label,run(q),expected)
        run(q)
    samples={"A":[],"B":[]}
    for series in range(10):
        db.close()
        db = psycopg.connect("host=127.0.0.1 port=55439 dbname=postgres user=postgres",autocommit=True)
        run(a); run(b)
        for repeat in range(20):
            order=[("A",a),("B",b)]; rng.shuffle(order)
            for label,q in order:
                doc=run("EXPLAIN (ANALYZE, BUFFERS, WAL, FORMAT JSON) "+q)[0][0][0]
                root=doc["Plan"]
                rec={"profile":name,"candidate":label,"series":series,"repeat":repeat,"execution_ms":doc["Execution Time"],"planning_ms":doc["Planning Time"],"shared_hit":root.get("Shared Hit Blocks",0),"shared_read":root.get("Shared Read Blocks",0),"temp_read":root.get("Temp Read Blocks",0),"temp_written":root.get("Temp Written Blocks",0),"rows":root["Actual Rows"]}
                samples[label].append(rec)
                if series==0 and repeat==0: plans.append({"profile":name,"candidate":label,"plan":doc})
    summary={k:{"n":len(v),"median_ms":statistics.median(x["execution_ms"] for x in v),"p95_ms":sorted(x["execution_ms"] for x in v)[math.ceil(.95*len(v))-1],"min_ms":min(x["execution_ms"] for x in v),"max_ms":max(x["execution_ms"] for x in v),"median_buffers":statistics.median(x["shared_hit"]+x["shared_read"] for x in v),"series_medians":[statistics.median(x["execution_ms"] for x in v if x["series"]==s) for s in range(10)]} for k,v in samples.items()}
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
print("BASE CONTRASTS COMPLETE",len(results),len(assertions),flush=True)

# E01: N03-shaped relation and historical joins, correction with genuine replacement.
ddl("""
create table x_work(id bigint primary key);
create table x_document(id bigint primary key);
create table x_fact(id bigint primary key,kind text not null,work_id bigint not null references x_work,actor_id bigint not null,actor_label text not null,recorded_at timestamptz not null,payload jsonb not null);
create table x_hd(id bigint generated always as identity primary key,fact_id bigint not null references x_fact,document_id bigint not null references x_document,slot text not null,snapshot jsonb not null,unique(fact_id,document_id,slot));
create unique index x_hd_one on x_hd(fact_id) where slot in ('assignment_basis','assignment_material','assignment_result');
create table x_hr(id bigint generated always as identity primary key,fact_id bigint not null references x_fact,target_fact_id bigint not null references x_fact,role text not null,unique(fact_id,target_fact_id,role),check(fact_id<>target_fact_id));
create unique index x_hr_correct on x_hr(target_fact_id) where role='corrected_assignment';
create table x_current(id bigint generated always as identity primary key,work_id bigint not null references x_work,document_id bigint not null references x_document,purpose text not null check(purpose in ('basis','material','result')),unique(work_id,document_id,purpose));
create index x_fact_work on x_fact(work_id,kind,id desc);
create index x_hd_doc on x_hd(document_id,fact_id);
create index x_current_doc on x_current(document_id,work_id,purpose);
insert into x_work select generate_series(1,4);
insert into x_document select generate_series(1,8);
""")
x_expected=[]
for w,n in enumerate([25,100,1000,10000],1):
    facts=[]; hds=[]; refs=[]; current=set()
    for i in range(1,n+1):
        f=w*100000+i*3; doc=1+i%7; role="basis" if i%2 else "result"
        facts.append((f,"FACT-10",w));hds.append((f,doc,"assignment_"+role))
        if i%5:
            facts.extend([(f+1,"FACT-10",w),(f+2,"FACT-11",w)])
            hds.append((f+1,8,"assignment_material"))
            refs.extend([(f+2,f,"corrected_assignment"),(f+2,f+1,"replacement_assignment")])
            current.add((w,8,"material"))
        else: current.add((w,doc,role))
    with db.cursor() as c:
        c.executemany("insert into x_fact values(%s,%s,%s,1,'synthetic','2026-01-01','{}')",facts)
        c.executemany("insert into x_hd(fact_id,document_id,slot,snapshot) values(%s,%s,%s,'{}')",hds)
        c.executemany("insert into x_hr(fact_id,target_fact_id,role) values(%s,%s,%s)",refs)
        c.executemany("insert into x_current(work_id,document_id,purpose) values(%s,%s,%s)",sorted(current))
    x_expected.extend(current)
for t in ["x_fact","x_hd","x_hr","x_current"]:ddl("vacuum analyze "+t)
derived="select distinct f.work_id,d.document_id,substring(d.slot from 12) as purpose from x_fact f join x_hd d on d.fact_id=f.id where f.kind='FACT-10' and d.slot in ('assignment_basis','assignment_material','assignment_result') and not exists(select 1 from x_hr r where r.target_fact_id=f.id and r.role='corrected_assignment')"
for w,n in enumerate([25,100,1000,10000],1):
    pair(f"E01/N03-shape/{n}",f"select work_id,document_id,purpose from x_current where work_id={w} order by 1,2,3",derived+f" and f.work_id={w} order by 1,2,3",sorted(k for k in x_expected if k[0]==w))
for doc in [1,8,999]:
    pair(f"E01/N03-reverse/{doc}",f"select work_id,document_id,purpose from x_current where document_id={doc} order by 1,2,3",derived+f" and d.document_id={doc} order by 1,2,3",sorted(k for k in x_expected if k[1]==doc))
sizes["E01_N03_shape"]=size(["x_fact","x_hd","x_hr","x_current"])
# E03: split alternative chronological traversal.
ddl("create index h_base_time on h_base(recorded_at desc,id desc)")
ddl("analyze h_base")
for w,n in enumerate([25,100,1000,10000],1):
    expected=[(f,i) for f,t,i in sorted(hist[w],key=lambda x:(x[1],x[0]),reverse=True)[:25]]
    pair(f"E03/split-chrono/{n}",f"select id,(payload->>'value')::int from h_one where work_id={w} order by recorded_at desc,id desc limit 25",f"select b.id,(b.payload->>'value')::int from h_base b where exists(select 1 from h_sw s where s.id=b.id and s.work_id={w}) order by b.recorded_at desc,b.id desc limit 25",expected)
# E04: typed path, distinct fact IDs and error annotation (not full related-search semantics).
ddl("""
create table s_fact(id bigint primary key,work_id bigint not null,payload jsonb not null);
create table s_error(fact_id bigint primary key references s_fact);
create table s_indexed(id bigint primary key,work_id bigint not null,payload jsonb not null);
create table s_projection(fact_id bigint not null references s_fact,kind text,raw text not null);
create index s_idx on s_indexed using gin((payload->'ids') jsonb_path_ops);
create index s_proj_raw on s_projection(raw,kind,fact_id);
""")
sdata={}
for i in range(1,10001):
    vals=[("waybill",f"{i:07d}"),(None,str(i)),("vin","COMMON" if i%10==0 else f"V{i}")]
    note="rare-needle" if i==42 else ("common-needle" if i%10==0 else "ordinary")
    sdata[i]=(i%1000+1,vals,note,i%17==0)
with db.cursor() as c:
    rows=[(i,w,json.dumps({"ids":[{"kind":k,"raw":v} for k,v in vals],"note":note})) for i,(w,vals,note,err) in sdata.items()]
    c.executemany("insert into s_fact values(%s,%s,%s::jsonb)",rows)
    c.executemany("insert into s_indexed values(%s,%s,%s::jsonb)",rows)
    c.executemany("insert into s_error values(%s)",[(i,) for i,(w,v,n,e) in sdata.items() if e])
    c.executemany("insert into s_projection values(%s,%s,%s)",[(i,k,v) for i,(w,vals,n,e) in sdata.items() for k,v in vals])
for t in ["s_fact","s_indexed","s_projection","s_error"]:ddl("vacuum analyze "+t)
for n in [1,20,200,2000]:
    terms=[("waybill",f"{i:07d}") for i in range(1,n+1)]+[(None,"1"),("vin","COMMON"),("waybill","1"),("waybill","NOTFOUND")]
    expected=sorted((i,w,e) for i,(w,v,note,e) in sdata.items() if set(v).intersection(terms))
    values=",".join("("+("NULL::text" if k is None else "'"+k+"'")+",'"+v+"')" for k,v in terms)
    q="with terms(kind,raw) as (values "+values+") "
    a=q+"select distinct f.id,f.work_id,(e.fact_id is not null) from s_fact f cross join lateral jsonb_array_elements(f.payload->'ids') x join terms t on x->>'raw'=t.raw and x->>'kind' is not distinct from t.kind left join s_error e on e.fact_id=f.id order by 1,2,3"
    b=q+"select distinct f.id,f.work_id,(e.fact_id is not null) from terms t join s_indexed f on (f.payload->'ids') @> jsonb_build_array(jsonb_build_object('kind',t.kind,'raw',t.raw)) left join s_error e on e.fact_id=f.id order by 1,2,3"
    c=q+"select distinct f.id,f.work_id,(e.fact_id is not null) from terms t join s_projection p on p.raw=t.raw and p.kind is not distinct from t.kind join s_fact f on f.id=p.fact_id left join s_error e on e.fact_id=f.id order by 1,2,3"
    pair(f"E04/E0-E1/{n}+4",a,b,expected)
    pair(f"E04/E1-E2/{n}+4",b,c,expected)
ddl("create extension if not exists pg_trgm")
ddl("create index s_note_trgm on s_indexed using gin((payload->>'note') gin_trgm_ops)")
ddl("analyze s_indexed")
for needle in ["rare-needle","common-needle"]:
    expected=sorted((i,w,e) for i,(w,v,n,e) in sdata.items() if needle in n)
    q=f"select f.id,f.work_id,(e.fact_id is not null) from {{table}} f left join s_error e on e.fact_id=f.id where f.payload->>'note' like '%{needle}%' order by 1,2,3"
    pair(f"E04/text/{needle}",q.format(table="s_fact"),q.format(table="s_indexed"),expected)
sizes["E04"]=size(["s_fact","s_indexed","s_projection","s_error"])
# E05: latest closure by transition id, not wall-clock.
ddl("""
create table c_fact(id bigint primary key,work_id bigint not null,kind text not null,recorded_at timestamptz not null,result text);
create table c_indexed(like c_fact including all);
create index c_latest on c_indexed(work_id,id desc) where kind in ('complete','cancel');
""")
rows=[(i,i%1000+1,"complete" if i%3 else "cancel",f"2026-01-{29-i%28:02d}",str(i) if i%3 else None) for i in range(1,10001)]
with db.cursor() as c:
    for t in ["c_fact","c_indexed"]:c.executemany(f"insert into {t} values(%s,%s,%s,%s,%s)",rows)
for t in ["c_fact","c_indexed"]:ddl("vacuum analyze "+t)
for w in [1,42]:
    e=max((x for x in rows if x[1]==w),key=lambda x:x[0])
    q=f"select id,kind,result from {{table}} where work_id={w} and kind in ('complete','cancel') order by id desc limit 1"
    pair(f"E05/latest/{w}",q.format(table="c_fact"),q.format(table="c_indexed"),[(e[0],e[2],e[4])])
sizes["E05"]=size(["c_fact","c_indexed"])
# E06: work attention by existence of current child obligations; same predicate and independent oracle.
ddl("""
create table r_work(id bigint primary key,state text not null,due_date date);
create table r_request(id bigint primary key,work_id bigint not null references r_work,state text not null,due_date date not null);
create table r_reminder(id bigint primary key,work_id bigint not null references r_work,state text not null,attention_at timestamptz not null);
create table r_widx(like r_work including all);
create table r_qidx(like r_request including all);
create table r_midx(like r_reminder including all);
create index r_due on r_widx(due_date,id) where state='open' and due_date is not null;
create index r_pending on r_qidx(work_id,state);
create index r_active on r_midx(work_id,state);
""")
for n in [100,1000,10000]:
    ddl("truncate r_request,r_reminder,r_work,r_qidx,r_midx,r_widx")
    work=[(i,"open" if i%5 else "completed","2026-01-01" if i%11==0 else "2026-02-01") for i in range(1,n+1)]
    req=[(i,i,"pending" if i%7==0 and i%5 else "fulfilled","2026-01-01") for i in range(1,n+1)]
    rem=[(i,i,"active" if i%13==0 and i%5 else "handled","2026-01-01T12:00:00+00:00") for i in range(1,n+1)]
    with db.cursor() as c:
        for t in ["r_work","r_widx"]:c.executemany(f"insert into {t} values(%s,%s,%s)",work)
        for t in ["r_request","r_qidx"]:c.executemany(f"insert into {t} values(%s,%s,%s,%s)",req)
        for t in ["r_reminder","r_midx"]:c.executemany(f"insert into {t} values(%s,%s,%s,%s)",rem)
    for t in ["r_work","r_widx","r_request","r_qidx","r_reminder","r_midx"]:ddl("vacuum analyze "+t)
    ids=[i for i,state,due in work if state=="open" and (due=="2026-01-01" or i%7==0 or i%13==0)]
    predicate="state='open' and (due_date < date '2026-01-15' or exists(select 1 from {q} q where q.work_id=w.id and q.state='pending' and q.due_date < date '2026-01-15') or exists(select 1 from {m} m where m.work_id=w.id and m.state='active' and m.attention_at < timestamptz '2026-01-15T00:00:00Z'))"
    def reg(w,q,m,mode):
        return "select "+("count(*)" if mode=="count" else "w.id")+" from "+w+" w where "+predicate.format(q=q,m=m)+(" " if mode=="count" else " order by w.id limit 25")
    for mode,expected in [("count",[(len(ids),)]),("page",[(i,) for i in ids[:25]])]:
        pair(f"E06/{n}/{mode}",reg("r_work","r_request","r_reminder",mode),reg("r_widx","r_qidx","r_midx",mode),expected)
sizes["E06"]=size(["r_work","r_request","r_reminder","r_widx","r_qidx","r_midx"])
# E07: negative local constraints and explicit cross-row gap.
ddl("""
create table k_work(id bigint primary key,state text not null check(state in ('open','completed','cancelled')),period_start date,period_end date,check((period_start is null and period_end is null) or (period_start is not null and period_end is not null and period_start<=period_end)));
create table k_request(id bigint primary key,work_id bigint not null references k_work,due_date date not null,state text not null check(state in ('pending','fulfilled','cancelled')),unique(id,work_id));
create table k_reminder(id bigint primary key,work_id bigint not null references k_work,request_id bigint,attention_at timestamptz not null,state text not null check(state in ('active','handled','stopped')),foreign key(request_id,work_id) references k_request(id,work_id));
create table k_document(id bigint primary key,relative_path text not null unique,sha256 text not null check(sha256 ~ '^[0-9a-f]{64}$'),size_bytes bigint not null check(size_bytes>=0),number text);
create table k_history(id bigint primary key,work_id bigint references k_work,kind text not null,payload jsonb not null check(jsonb_typeof(payload)='object'));
create unique index k_initial on k_history(work_id) where kind='FACT-01';
insert into k_work values(1,'open',null,null),(2,'open',null,null);
insert into k_request values(1,1,'2026-01-01','pending');
insert into k_document values(1,'a.pdf',repeat('a',64),1,'001'),(2,'b.pdf',repeat('a',64),1,'1');
insert into k_history values(1,1,'FACT-01','{}');
grant select,insert,update(state) on k_work to n03e_runtime;
grant select,insert,update(number) on k_document to n03e_runtime;
grant select,insert on k_history to n03e_runtime;
""")
for name,sql,code in [
("half_period","insert into k_work values(3,'open','2026-01-01',null)","23514"),
("reversed_period","insert into k_work values(3,'open','2026-01-02','2026-01-01')","23514"),
("null_state","insert into k_work values(3,null,null,null)","23502"),
("wrong_state","insert into k_work values(3,'waiting',null,null)","23514"),
("request_due_null","insert into k_request values(2,1,null,'pending')","23502"),
("reminder_wrong_work","insert into k_reminder values(1,2,1,now(),'active')","23503"),
("duplicate_path","insert into k_document values(3,'a.pdf',repeat('b',64),1,'x')","23505"),
("invalid_digest","insert into k_document values(3,'c.pdf','x',1,'x')","23514"),
("negative_size","insert into k_document values(3,'c.pdf',repeat('b',64),-1,'x')","23514"),
("duplicate_initial","insert into k_history values(2,1,'FACT-01','{}')","23505")]:reject("E07/"+name,sql,code)
ddl("insert into k_reminder values(1,2,null,now(),'active')")
check("E07/reminder_optional_fk",run("select count(*) from k_reminder"),[(1,)])
check("E07/same_digest_independent_id",run("select count(*),count(distinct sha256) from k_document"),[(2,1)])
run("set role n03e_runtime")
reject("E07/immutable_path","update k_document set relative_path='x' where id=1","42501")
reject("E07/immutable_digest","update k_document set sha256=repeat('b',64) where id=1","42501")
ddl("update k_document set number='0001' where id=1")
check("E07/metadata_update",run("select number from k_document where id=1"),[("0001",)])
ddl("update k_work set state='completed' where id=1")
check("E07/cross_row_gap_expected",run("select state from k_work where id=1"),[("completed",)])
ddl("update k_work set state='open' where id=1")
run("reset role")
write("catalog.json",{"constraints":run("select conrelid::regclass::text,conname,pg_get_constraintdef(oid) from pg_constraint where conrelid::regclass::text like 'k_%' or conrelid::regclass::text like 'x_%' order by 1,2"),"grants":run("select table_name,privilege_type from information_schema.role_table_grants where grantee='n03e_runtime' order by 1,2"),"column_grants":run("select table_name,column_name,privilege_type from information_schema.column_privileges where grantee='n03e_runtime' order by 1,2,3")})
# Write probes are statement-level rollback measurements, not commit or concurrent operations.
write_results=[]
def write_pair(name,sqls):
    global db
    vals={"A":[],"B":[]}
    queries.append({"name":name,"a":sqls[0],"b":sqls[1]})
    for series in range(10):
        db.close(); db=psycopg.connect("host=127.0.0.1 port=55439 dbname=postgres user=postgres",autocommit=True)
        for repeat in range(20):
            order=list(zip(["A","B"],sqls));rng.shuffle(order)
            for label,sql in order:
                run("begin")
                try:
                    d=run("EXPLAIN (ANALYZE, BUFFERS, WAL, FORMAT JSON) "+sql)[0][0][0];p=d["Plan"]
                    vals[label].append({"series":series,"repeat":repeat,"ms":d["Execution Time"],"wal_bytes":p.get("WAL Bytes",0),"wal_records":p.get("WAL Records",0),"buffers":p.get("Shared Hit Blocks",0)+p.get("Shared Read Blocks",0)})
                finally:run("rollback")
    write_results.append({"name":name,"raw":vals,"summary":{k:{"n":len(v),"median_ms":statistics.median(x["ms"] for x in v),"p95_ms":sorted(x["ms"] for x in v)[math.ceil(.95*len(v))-1],"median_wal_bytes":statistics.median(x["wal_bytes"] for x in v),"median_buffers":statistics.median(x["buffers"] for x in v)} for k,v in vals.items()}})
    write("write-results.json",write_results)
    print(name,json.dumps(write_results[-1]["summary"]),flush=True)
write_pair("E02/write-add-identifier",["insert into i_row values(1,'PL','NEW')","update i_json set ids=ids||jsonb_build_array(jsonb_build_object('kind','PL','raw','NEW')) where id=1"])
write_pair("E01/write-extra-current",["with f as (insert into a_fact values(9999999,1,999,'basis') returning work_id,doc_id,purpose) insert into a_current select * from f","insert into a_fact values(9999999,1,999,'basis')"])
write("sizes.json",sizes); checkpoint()
print("MAIN COMPLETE",len(results),len(assertions),len(write_results),flush=True)
