"""N03-E E07 complete candidate P01 DDL/catalog probes. Diagnostic only."""
import json,sys,hashlib
from pathlib import Path
import psycopg
out=Path(sys.argv[1])
ddl=Path(__file__).with_name("p01-schema.sql").read_text()
dsn="host=127.0.0.1 port=55439 dbname=postgres"
db=psycopg.connect(dsn+" user=postgres",autocommit=True)
def run(sql,args=None,conn=None):
    with (conn or db).cursor() as c:
        c.execute(sql,args)
        return c.fetchall() if c.description else None
def write(name,obj):
    (out/name).write_text(json.dumps(obj,indent=2,default=str))
checks=[]
def check(name,got,want):
    ok=got==want
    checks.append({"name":name,"actual":got,"expected":want,"ok":ok})
    write("schema-checks.json",checks)
    if not ok: raise AssertionError((name,got,want))
def probe(name,sql,expected=None,conn=None):
    c=conn or db
    run("begin",conn=c)
    err=None
    try: run(sql,conn=c)
    except psycopg.Error as e: err=e.sqlstate
    finally: run("rollback",conn=c)
    check(name,err,expected)
run(ddl)
run("insert into public.diag_auth_identity values(1),(2)")
for t in ["direction","operation_kind","document_kind","organization","site"]:
    if t in ["direction","operation_kind","document_kind"]:
        run(f"insert into {t}(label,is_active,code) values('A',true,'A'),('B',true,'B')")
    else:run(f"insert into {t}(label,is_active) values('A',true),('B',true)")
run("insert into work(direction_id,operation_kind_id,state,priority) values(1,1,'open','normal'),(2,2,'open','normal')")
run("insert into document(direction_id,document_kind_id,original_name,size_bytes,sha256,relative_path,number) values(1,1,'a.pdf',1,repeat('a',64),'a.pdf','001'),(2,2,'b.pdf',1,repeat('a',64),'b.pdf','1')")
run("insert into request(work_id,subject,recipient,due_date,state) values(1,'Q','X','2026-01-01','pending'),(2,'Q','Y','2026-01-01','pending')")
run("insert into reminder(work_id,request_id,attention_at,state) values(1,1,now(),'active'),(2,2,now(),'active')")
catalog=run("select table_name,column_name,data_type,is_nullable from information_schema.columns where table_schema='p01' order by table_name,ordinal_position")
constraints=run("select conrelid::regclass::text,conname,contype,pg_get_constraintdef(oid) from pg_constraint where connamespace='p01'::regnamespace order by 1,2")
indexes=run("select tablename,indexname,indexdef from pg_indexes where schemaname='p01' order by tablename,indexname")
pairs=run("select distinct conrelid::regclass::text,confrelid::regclass::text from pg_constraint where contype='f' and connamespace='p01'::regnamespace and confrelid in(select oid from pg_class where relnamespace='p01'::regnamespace) order by 1,2")
external=run("select conrelid::regclass::text,confrelid::regclass::text from pg_constraint where contype='f' and connamespace='p01'::regnamespace and confrelid not in(select oid from pg_class where relnamespace='p01'::regnamespace) order by 1,2")
write("schema-catalog.json",{"columns":catalog,"constraints":constraints,"indexes":indexes,"internal_fk_pairs":pairs,"external_fk":external,"server":run("select version(),current_setting('server_encoding'),(select datcollate from pg_database where datname=current_database())")[0],"ddl_sha256":hashlib.sha256(ddl.encode()).hexdigest()})
check("catalog_tables",len({r[0] for r in catalog}),19)
check("catalog_columns",len(catalog),101)
check("catalog_internal_fk_pairs",len(pairs),31)
check("catalog_external_fk",len(external),2)
subjects=["work","document","request","reminder","direction","operation_kind","document_kind","organization","site"]
groups={"work":{1,2,3,4,5,6,7,10,11,24},"document":{8,9,12},"request":set(range(13,19)),"reminder":set(range(19,23))}
for n in range(1,25):
    for subject in subjects:
        valid=n in groups.get(subject,set()) or (n==23 and subject in subjects[4:])
        probe(f"subject/FACT-{n:02d}/{subject}",f"insert into history_fact(kind,{subject}_id,actor_id,actor_label,recorded_at,payload) values('FACT-{n:02d}',2,1,'Synthetic',now(),'{{}}')",None if valid else "23514")
for name,sql,err in [
("subject_zero","insert into history_fact(kind,actor_id,actor_label,recorded_at,payload) values('FACT-01',1,'S',now(),'{}')","23514"),
("subject_two","insert into history_fact(kind,work_id,document_id,actor_id,actor_label,recorded_at,payload) values('FACT-01',1,1,1,'S',now(),'{}')","23514"),
("unknown_fact","insert into history_fact(kind,work_id,actor_id,actor_label,recorded_at,payload) values('FACT-99',1,1,'S',now(),'{}')","23514"),
("nonobject_payload","insert into history_fact(kind,work_id,actor_id,actor_label,recorded_at,payload) values('FACT-01',1,1,'S',now(),'[]')","23514"),
("actor_fk","insert into history_fact(kind,work_id,actor_id,actor_label,recorded_at,payload) values('FACT-01',1,999,'S',now(),'{}')","23503"),
("half_period","update work set period_start='2026-01-01' where id=1","23514"),
("reversed_period","update work set period_start='2026-01-02',period_end='2026-01-01' where id=1","23514"),
("invalid_state","update work set state='waiting' where id=1","23514"),
("null_state","update work set state=null where id=1","23502"),
("invalid_priority","update work set priority='urgent' where id=1","23514"),
("request_due","update request set due_date=null where id=1","23502"),
("reminder_wrong_parent","update reminder set request_id=2 where id=1","23503"),
("reminder_null_request","update reminder set request_id=null where id=1",None),
("duplicate_path","update document set relative_path='a.pdf' where id=2","23505"),
("bad_digest","update document set sha256='bad' where id=1","23514"),
("negative_size","update document set size_bytes=-1 where id=1","23514"),
("bad_raw_kind","insert into work_identifier(work_id,raw_value,kind) values(1,'001','unknown')","23514"),
("blank_raw","insert into work_identifier(work_id,raw_value,kind) values(1,' ','waybill')","23514"),
("bad_purpose","insert into work_document(work_id,document_id,purpose) values(1,1,'other')","23514")]:probe(name,sql,err)
check("equal_hash_distinct_documents",run("select count(*),count(distinct sha256) from document"),[(2,1)])
run("insert into work_document(work_id,document_id,purpose) values(1,1,'basis')")
probe("duplicate_relation","insert into work_document(work_id,document_id,purpose) values(1,1,'basis')","23505")
probe("another_purpose","insert into work_document(work_id,document_id,purpose) values(1,1,'result')")
run("insert into work_organization(work_id,organization_id) values(1,1)")
probe("duplicate_context","insert into work_organization(work_id,organization_id) values(1,1)","23505")
# Independent primary-fact uniqueness across all four kinds.
for subject,n in [("work",1),("document",8),("request",13),("reminder",19)]:
    q=f"insert into history_fact(kind,{subject}_id,actor_id,actor_label,recorded_at,payload) values('FACT-{n:02d}',1,1,'S',now(),'{{}}')"
    run(q)
    probe("initial_unique/"+subject,q,"23505")
# Explicit PK values reserved for test references, no collision with generated ids.
run("insert into history_fact(id,kind,work_id,actor_id,actor_label,recorded_at,payload) values(10001,'FACT-10',1,1,'S',now(),'{}'),(10002,'FACT-11',1,1,'S',now(),'{}'),(10003,'FACT-10',1,1,'S',now(),'{}')")
run("insert into history_document(fact_id,document_id,slot,snapshot) values(10001,1,'assignment_basis','{}')")
probe("assignment_upper_bound","insert into history_document(fact_id,document_id,slot,snapshot) values(10001,2,'assignment_result','{}')","23505")
probe("invalid_slot","insert into history_document(fact_id,document_id,slot,snapshot) values(10003,1,'arbitrary','{}')","23514")
probe("wrong_document_fk","insert into history_document(fact_id,document_id,slot,snapshot) values(10003,999,'assignment_basis','{}')","23503")
probe("reference_self","insert into history_reference(fact_id,target_fact_id,role) values(10002,10002,'corrected_assignment')","23514")
run("insert into history_reference(fact_id,target_fact_id,role) values(10002,10001,'corrected_assignment')")
probe("duplicate_correction_target","insert into history_reference(fact_id,target_fact_id,role) values(10003,10001,'corrected_assignment')","23505")
probe("duplicate_role","insert into history_reference(fact_id,target_fact_id,role) values(10002,10003,'corrected_assignment')","23505")
# Long arbitrary raw text: no implicit approved length. Test actual index limit.
long_expr="(select string_agg(md5(i::text),'') from generate_series(1,400) i)"
run("insert into work_identifier(work_id,raw_value,kind) values(1,"+long_expr+",'waybill')")
check("long_raw_bytes",run("select octet_length(raw_value) from work_identifier"),[(12800,)])
probe("unbounded_btree_candidate","create index probe_long_btree on work_identifier(raw_value)","54000")
run("create index probe_long_hash on work_identifier using hash(raw_value)")
check("long_hash_exact",run("select count(*) from work_identifier where raw_value="+long_expr),[(1,)])
probe("path_unique_length_limit","insert into document(direction_id,document_kind_id,original_name,size_bytes,sha256,relative_path) values(1,1,'x',1,repeat('b',64),"+long_expr+")","54000")
# Deliberate trust-boundary counterexamples. These are allowed by local DDL; N06 must protect operations.
probe("expected_gap_duplicate_raw","insert into work_identifier(work_id,raw_value,kind) values(1,"+long_expr+",'waybill')")
probe("expected_gap_work_complete_pending","update work set state='completed' where id=1")
probe("expected_gap_assignment_without_fact","insert into work_document(work_id,document_id,purpose) values(2,2,'basis')")
probe("expected_gap_payload_shape","insert into history_fact(kind,work_id,actor_id,actor_label,recorded_at,payload) values('FACT-04',2,1,'S',now(),'{}')")
probe("expected_gap_history_slot_subject","insert into history_document(fact_id,document_id,slot,snapshot) values(10002,1,'completion_original','{}')")
# Runtime login role, never owner; auth trust limited to loopback scratch cluster.
run("create role p01_runtime login")
run("grant usage on schema p01 to p01_runtime; grant select on all tables in schema p01 to p01_runtime; grant usage on all sequences in schema p01 to p01_runtime")
run("grant insert on history_fact,history_document,history_reference,work,document,request,reminder,work_document to p01_runtime; grant update(state) on work to p01_runtime; grant update(number,context_note,document_date,period_start,period_end,direction_id,document_kind_id) on document to p01_runtime")
rt=psycopg.connect(dsn+" user=p01_runtime",autocommit=True)
run("set search_path=p01,public",conn=rt)
check("runtime_role",run("select current_user,session_user",conn=rt),[("p01_runtime","p01_runtime")])
check("runtime_not_owner",run("select count(*) from pg_class where relnamespace='p01'::regnamespace and relowner=(select oid from pg_roles where rolname=current_user)",conn=rt),[(0,)])
for name,sql,err in [
("runtime_history_update","update history_fact set payload='{}'","42501"),
("runtime_history_delete","delete from history_fact","42501"),
("runtime_history_truncate","truncate history_fact","42501"),
("runtime_doc_path","update document set relative_path='x' where id=1","42501"),
("runtime_doc_digest","update document set sha256=repeat('b',64) where id=1","42501"),
("runtime_doc_size","update document set size_bytes=2 where id=1","42501"),
("runtime_doc_name","update document set original_name='x' where id=1","42501"),
("runtime_doc_metadata","update document set number='0001' where id=1",None),
("runtime_delete_work","delete from work where id=1","42501"),
("runtime_ddl","alter table work add column extra text","42501"),
("runtime_create","create table p01.extra(id int)","42501"),
("runtime_insert_fact","insert into history_fact(kind,work_id,actor_id,actor_label,recorded_at,payload) values('FACT-07',2,1,'S',now(),'{}')",None),
("runtime_cross_row_gap","update work set state='completed' where id=1",None)]:probe(name,sql,err,rt)
rt.close()
write("schema-grants.json",{"tables":run("select table_name,privilege_type from information_schema.role_table_grants where grantee='p01_runtime' and table_schema='p01' order by 1,2"),"columns":run("select table_name,column_name,privilege_type from information_schema.column_privileges where grantee='p01_runtime' and table_schema='p01' order by 1,2,3")})
print("P01 DDL PROBE COMPLETE",len(checks),"PASS",flush=True)
