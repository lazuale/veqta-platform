"""Additional bounded N06-E probes. Imports and runs initial diagnostic suite."""
from probe import *
import socket, select, subprocess
# Actual TCP loss of COMMIT request or acknowledgment, not a simulated HTTP error.
def wire_loss(mode):
    listener=socket.socket();listener.bind(("127.0.0.1",0));listener.listen(1)
    port=listener.getsockname()[1];armed=threading.Event();cut=threading.Event();transcript=[]
    def forward():
        with listener:
            client,_=listener.accept()
            with client,socket.create_connection(("127.0.0.1",55439),timeout=10) as server:
                client.settimeout(10);server.settimeout(10)
                received=b""
                while True:
                    readable,_,_=select.select([client,server],[],[],10)
                    if not readable:raise TimeoutError("proxy idle")
                    for src in readable:
                        data=src.recv(65536)
                        if not data:return
                        if armed.is_set() and mode=="before_request" and src is client:
                            transcript.append({"client_bytes_dropped":len(data),"contains_commit":b"commit" in data.lower()})
                            cut.set();return
                        if armed.is_set() and mode=="after_ack" and src is server:
                            received+=data
                            if b"COMMIT\x00" in received:
                                transcript.append({"server_bytes_dropped":len(received),"command_complete_commit":True,"hex":received.hex()})
                                cut.set();return
                            continue
                        (server if src is client else client).sendall(data)
    reset();t=tok()
    with cf.ThreadPoolExecutor(max_workers=1) as pool:
        f=pool.submit(forward)
        c=psycopg.connect(f"host=127.0.0.1 port={port} dbname=postgres user=postgres sslmode=disable connect_timeout=5",autocommit=True)
        pid=c.info.backend_pid
        sql(c,"begin");gate(c,t,1,"edit","d",{"w":1});lock(c,1);fact(c,1,"edit");sql(c,"update w set assignee=1 where id=1");confirm(c,t,{"kind":"changed","work":1})
        armed.set()
        try:sql(c,"commit")
        except psycopg.Error as e:events.append({"case":"wire/"+mode,"client_error":type(e).__name__,"sqlstate":e.sqlstate,"transcript":transcript})
        else:raise AssertionError("client received COMMIT")
        finally:c.close()
        f.result(12)
    check("T11/wire-cut/"+mode,cut.is_set(),True)
    deadline=time.monotonic()+3
    while time.monotonic()<deadline and scalar(db,"select count(*) from pg_stat_activity where pid=%s",(pid,)):time.sleep(.01)
    expected=1 if mode=="after_ack" else 0
    check("T11/wire-primary/"+mode,(scalar(db,"select count(*) from attempt"),scalar(db,"select count(*) from fact")),(expected,expected))
    with connect() as c:check("T11/wire-same-token/"+mode,command(c,t),{"kind":"changed","work":1})
    check("T11/wire-final/"+mode,(scalar(db,"select count(*) from attempt"),scalar(db,"select count(*) from fact")),(1,1))
    write()
for mode in ("before_request","after_ack"):wire_loss(mode)
# Revoke before a waiting operation obtains W, then a separate after-check case.
reset()
with connect() as a,connect() as b:
    sql(a,"begin");lock(a,1)
    with cf.ThreadPoolExecutor(max_workers=1) as pool:
        def waiter():
            with b.transaction():
                lock(b,1)
                if not auth(b,1):return "denied"
                fact(b,1,"edit");return "ok"
        f=pool.submit(waiter);deadline=time.monotonic()+3
        while time.monotonic()<deadline:
            if scalar(db,"select cardinality(pg_blocking_pids(%s))",(b.info.backend_pid,)):break
            time.sleep(.005)
        else:raise AssertionError("no waiter")
        sql(db,"update actor set active=false where id=1")
        sql(a,"commit");check("T08/revoke-before-protected-check",f.result(8),"denied")
check("T08/no-fact",scalar(db,"select count(*) from fact"),0)
reset()
with connect() as a:
    with a.transaction():
        lock(a,1);check("T08/authorized-snapshot",auth(a,1),True)
        sql(db,"update actor set active=false where id=1")
        fact(a,1,"edit")
check("T08/overlap-policy",(scalar(db,"select active from actor where id=1"),scalar(db,"select count(*) from fact")),(False,1))
# Actual 55P03 known abort; same token rollback, no leaked receipt.
reset();t=tok()
with connect() as a,connect() as b:
    sql(a,"begin");lock(a,1);sql(b,"set lock_timeout='100ms'")
    try:
        with b.transaction():
            gate(b,t,1,"edit","d",{"w":1});lock(b,1)
    except psycopg.Error as e:check("T11/lock-timeout",e.sqlstate,"55P03")
    else:raise AssertionError("timeout not observed")
    check("T11/timeout-receipt-rollback",scalar(db,"select count(*) from attempt"),0)
    sql(a,"commit");check("T11/timeout-retry",command(b,t),{"kind":"changed","work":1})
# Root-locked equality of arbitrary text including leading zero and null kind.
reset()
sql(db,"create table raw_id(wid bigint references w,kind text,raw text not null);create index raw_hash on raw_id using hash(raw)")
for n in (2,4):
    sql(db,"truncate raw_id")
    raw=hashlib.sha256(b"long").hexdigest()*200
    def add(c,i):
        with c.transaction():
            lock(c,1)
            if scalar(c,"select exists(select 1 from raw_id where wid=1 and kind is not distinct from null::text and raw=%s)",(raw,)):return "noop"
            sql(c,"insert into raw_id values(1,null,%s)",(raw,));return "ok"
    r=parallel(n,add)
    check(f"T10/long-null-kind/{n}",([x[0] for x in r].count("ok"),scalar(db,"select count(*) from raw_id")),(1,1))
    sql(db,"insert into raw_id values(1,null,'001'),(1,null,'1'),(1,'PL','001')")
    check(f"T10/exact/{n}",rows(db,"select kind,raw from raw_id where raw in ('001','1') order by raw,kind nulls first"),[(None,"001"),("PL","001"),(None,"1")])
# Real process death during a private write, not power-loss durability.
reset();t=tok();s,d,dg=reserve(t,"deep-crash",b"abcdef")
p=subprocess.run([sys.executable,"-c","import os,sys; f=open(sys.argv[1],'xb');f.write(b'abc');f.flush();os.fsync(f.fileno());os._exit(73)",str(s)])
check("T12/process-crash-unbound",(p.returncode,s.read_bytes().hex(),scalar(db,"select stage_key from archive_attempt"),d.exists()),(73,"616263",None,False))
# Two contenders bind one sealed stage; losing scratch never published.
reset();t=tok();s,d,dg=reserve(t,"deep-bind",b"same synthetic")
other=s.with_name("deep-bind-other.bin");seal(s,b"same synthetic");seal(other,b"same synthetic")
def binder(c,i):
    p=[s,other][i]
    with c.transaction():
        sql(c,"select token from attempt where token=%s for update",(t,))
        sql(c,"select attempt_id from archive_attempt where attempt_id=%s for update",(t,))
        return c.execute("update archive_attempt set stage_key=%s,stage_identity=%s where attempt_id=%s and stage_key is null",(p.name,identity(p),t)).rowcount
r=parallel(2,binder);winner=s.parent/scalar(db,"select stage_key from archive_attempt")
loser=other if winner==s else s
check("T12/single-bind",sorted(x[0] for x in r),[0,1])
os.link(winner,d);syncdir(d.parent)
check("T13/only-winner-owned",(proof(t,winner,d),proof(t,loser,d)),(True,False))
check("T12/bind-finalize",finalize(t,winner,d),"confirmed")
winner.unlink()
# Initial harness deliberately requires stage proof even for confirmed receipt: demonstrate and correct branch ordering.
check("T12/negative-confirmed-after-cleanup",finalize(t,winner,d),"unproved")
def recover_confirmed(t,d):
    with connect() as c:
        with c.transaction():
            r=rows(c,"select actor_id,status,result from attempt where token=%s for update",(t,))[0]
            if not auth(c,r[0]):return "denied"
            if r[1]!="confirmed":return "reconcile"
            return r[2]
check("T12/confirmed-without-stage",recover_confirmed(t,d),{"document":2})
check("T12/confirmed-byte-health",sha(d)==dg,True)
# DB termination does not fence another process with an existing file capability.
reset();t=tok();s,d,dg=reserve(t,"deep-stale",b"sealed stale")
seal(s,b"sealed stale");bind(t,s)
with connect() as c:
    sql(c,"begin");sql(c,"select token from attempt where token=%s for update",(t,))
    child=subprocess.Popen([sys.executable,"-c","import os,sys;sys.stdin.buffer.read(1);os.link(sys.argv[1],sys.argv[2])",str(s),str(d)],stdin=subprocess.PIPE)
    sql(db,"select pg_terminate_backend(%s)",(c.info.backend_pid,))
    sql(db,"update attempt set status='abandoned' where token=%s",(t,))
    child.communicate(b"x",timeout=8)
    check("T12/stale-process-link",(child.returncode,d.exists(),proof(t,s,d)),(0,True,True))
    check("T12/stale-process-no-db",finalize(t,s,d),"denied")
    c.close()  # terminated connection: never attempt implicit commit on exit
check("T12/stale-process-count",scalar(db,"select count(*) from doc"),1)
# Direct file visibility before DB confirmation is an intentional negative control.
reset();t=tok();s,d,dg=reserve(t,"deep-visible",b"visible")
seal(s,b"visible");bind(t,s);os.link(s,d);syncdir(d.parent)
check("T18/raw-visibility-before-db",(d.read_bytes().hex(),scalar(db,"select count(*) from doc where path=%s",(d.name,))),("76697369626c65",0))
# Local identity is not stable if path is replaced even with identical bytes.
reset();t=tok();s,d,dg=reserve(t,"deep-replaced",b"equal")
seal(s,b"equal");bind(t,s);os.link(s,d);s.unlink();seal(s,b"equal")
check("T13/replaced-stage",(sha(s)==sha(d),os.path.samefile(s,d),proof(t,s,d)),(True,False,False))
# Fairer cost contrast: both candidates same phases and selected columns;
# file T0 reserve, T1 bind, T2 confirm; DB-only one transaction. No file I/O/domain writes in cost contrast.
reset()
sql(db,"truncate wide")
sql(db,"alter table wide add constraint wide_file_shape check ((operation='file' and work_id is not null and relative_path is not null and size_bytes is not null and sha256 is not null) or (operation='db' and work_id is null and relative_path is null and size_bytes is null and sha256 is null and stage_key is null and stage_identity is null))")
def acquire_wide(c,t,mode):
    sql(c,"insert into wide(token,actor_id,operation,intent_digest,scope,status,work_id,relative_path,size_bytes,sha256) values(%s,1,%s,'d','{\"w\":1}','pending',%s,%s,%s,%s) on conflict(token) do nothing",(t,mode,1 if mode=="file" else None,str(t) if mode=="file" else None,10 if mode=="file" else None,"digest" if mode=="file" else None))
    rows(c,"select actor_id,operation,intent_digest,scope,status,result from wide where token=%s for update",(t,))
def existing(c,t,variant,with_file):
    table="attempt" if variant=="split" else "wide"
    rows(c,f"select actor_id,operation,intent_digest,scope,status,result from {table} where token=%s for update",(t,))
    if with_file and variant=="split":rows(c,"select work_id,relative_path,size_bytes,sha256,stage_key,stage_identity from archive_attempt where attempt_id=%s for update",(t,))
    elif with_file:rows(c,"select work_id,relative_path,size_bytes,sha256,stage_key,stage_identity from wide where token=%s",(t,))
def technical(c,t,variant,mode):
    isfile=mode=="file"
    with c.transaction():
        if variant=="split":
            gate(c,t,1,mode,"d",{"w":1})
            if isfile:sql(c,"insert into archive_attempt(attempt_id,work_id,relative_path,size_bytes,sha256) values(%s,1,%s,10,'digest')",(t,str(t)))
            else:confirm(c,t,{"work":1})
        else:
            acquire_wide(c,t,mode)
            if not isfile:sql(c,"update wide set status='confirmed',result='{\"work\":1}' where token=%s",(t,))
    if not isfile:return
    with c.transaction():
        existing(c,t,variant,True)
        if variant=="split":sql(c,"update archive_attempt set stage_key='s',stage_identity='identity' where attempt_id=%s and stage_key is null",(t,))
        else:sql(c,"update wide set stage_key='s',stage_identity='identity' where token=%s and stage_key is null",(t,))
    with c.transaction():
        existing(c,t,variant,True)
        if variant=="split":confirm(c,t,{"work":1})
        else:sql(c,"update wide set status='confirmed',result='{\"work\":1}' where token=%s",(t,))
for mode in ("db","file"):
    vals={"split":[],"wide":[]}
    for batch in range(10):
        with connect() as c:
            for rep in range(20):
                order=["split","wide"];rng.shuffle(order)
                for variant in order:
                    t=tok();start=time.perf_counter_ns();technical(c,t,variant,mode)
                    vals[variant].append({"batch":batch,"rep":rep,"ms":(time.perf_counter_ns()-start)/1e6})
    metrics.append({"profile":"equal-phases/"+mode,"raw":vals,"summary":{k:{"n":len(v),"median_ms":statistics.median(x["ms"] for x in v),"p95_ms":sorted(x["ms"] for x in v)[math.ceil(.95*len(v))-1]} for k,v in vals.items()}})
    write()
check("T17/equal-phases-count",scalar(db,"select count(*) from attempt"),scalar(db,"select count(*) from wide"))
check("T17/equal-bound-count",scalar(db,"select count(*) from archive_attempt where stage_key is not null"),scalar(db,"select count(*) from wide where stage_key is not null"))
(out/"deep-sizes.json").write_text(json.dumps(rows(db,"select relname,pg_total_relation_size(oid) from pg_class where relname in ('attempt','archive_attempt','wide') order by relname")))
# Existing anchor vs long unrelated history, actual SQL planning/execution, independent expected ID.
reset()
for n in (25,100,1000,10000):
    sql(db,"truncate fact restart identity")
    first=fact(db,1,"assign")
    sql(db,"insert into fact(wid,kind,payload) select 1,'note','{}' from generate_series(1,%s)",(n,))
    sql(db,"vacuum analyze fact")
    check(f"T05/long-anchor/{n}",anchor(db,1,["assign"]),first)
    q="select id from fact where wid=1 and kind='assign' order by id desc limit 1"
    vals=[]
    for batch in range(10):
        with connect() as c:
            for rep in range(20):
                start=time.perf_counter_ns();v=scalar(c,q);vals.append({"batch":batch,"rep":rep,"ms":(time.perf_counter_ns()-start)/1e6})
                if v!=first:raise AssertionError("anchor mismatch")
    plan=scalar(db,"explain (analyze,buffers,format json) "+q)
    metrics.append({"profile":f"anchor/{n}","raw":vals,"summary":{"n":len(vals),"median_ms":statistics.median(x["ms"] for x in vals),"p95_ms":sorted(x["ms"] for x in vals)[math.ceil(.95*len(vals))-1]},"plan":plan})
    write()
print("N06-E DEEP COMPLETE",len(checks),"checks",len(metrics),"cost profiles",flush=True)
