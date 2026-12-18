#!/usr/bin/env python3
"""ZFSDash: read-only, dependency-free TrueNAS SCALE observability."""
from __future__ import annotations
import argparse
import collections
import datetime as dt
import glob
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs
from zoneinfo import ZoneInfo

VERSION = "2.0.0"
LOG = logging.getLogger("zfsdash")
DEFAULTS = dict(host="127.0.0.1", port=8787, fast_interval=1, health_interval=5,
                inventory_interval=60, smart_interval=180, advanced_interval=60,
                history_seconds=3600, history_max_points=100000, max_entities=2000,
                command_timeout=12, timezone="", capacity_warn=80, capacity_critical=90,
                snapshot_grace_minutes=15, latency_warn_ms=50, smart=True,
                advanced=True, prometheus=False, history_db="", history_db_hours=24,
                history_db_max_rows=200000, histograms=False,
                snapshot_space_warn=20, log_events=False)
UTC = dt.timezone.utc
MIB = 1024**2
ROOT = Path("/proc/spl/kstat/zfs")


def executable(name):
    return shutil.which(name) or next((str(p) for p in (Path("/sbin")/name, Path("/usr/sbin")/name)
                                        if p.is_file()), None)


def command(name, *args, timeout=12, allow_error=False):
    exe = executable(name)
    if not exe:
        raise RuntimeError(f"{name} not installed")
    p = subprocess.run([exe, *args], capture_output=True, text=True,
                       errors="replace", timeout=timeout, env={**os.environ, "LC_ALL":"C"})
    if p.returncode and not allow_error:
        raise RuntimeError(f"{name} exited {p.returncode}: {p.stderr.strip()[:250]}")
    return p.stdout, p.returncode


def read(path):
    return Path(path).read_text(errors="replace")


def integer(v):
    try: return int(v)
    except (ValueError, TypeError): return None


def number(v):
    try:
        n = float(v)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError): return None


def ratio(a,b):
    return a/b if a is not None and b is not None and b > 0 else None


def diff(a,b):
    return a-b if isinstance(a,(int,float)) and isinstance(b,(int,float)) and a>=b else None


def rate(a,b,elapsed):
    return ratio(diff(a,b), elapsed)


def kstat(text):
    result = {}
    for line in text.splitlines():
        parts = line.split(None,2)
        if len(parts)==3 and parts[1].isdigit() and not parts[0].isdigit():
            result[parts[0]] = integer(parts[2]) if parts[0]!="dataset_name" else parts[2]
    return result


def tabular(text, columns):
    rows=[]
    for line in text.splitlines():
        fields=line.split("\t")
        if len(fields)==len(columns):
            rows.append(dict(zip(columns, fields)))
    return rows


def parse_status(text):
    pools=[]
    for block in re.split(r"(?m)^\s*pool:\s*",text)[1:]:
        lines=block.splitlines()
        pool={"name":lines[0].strip(),"health":"UNKNOWN","scan":None,"devices":[]}
        m=re.search(r"(?m)^\s*state:\s*(\S+)",block)
        if m: pool["health"]=m[1]
        scan=re.search(r"(?m)^\s*scan:\s*(.*(?:\n[ \t]+(?!\s*(?:config|errors|action|status|see|scan|remove|expand|checkpoint):)[^\n]+)*)",block)
        if scan:
            # Stop at blank lines or the next named section; only scan text.
            buf=[]
            for line in scan[1].splitlines():
                if re.match(r"\s*(config|errors|action|status|see|remove|expand|checkpoint):",line): break
                buf.append(line.strip())
            s=" ".join(buf)
            kind="resilver" if re.search(r"\bresilver(?:ed|ing)?\b",s,re.I) else "scrub" if "scrub" in s.lower() else None
            phase=("paused" if "paused" in s.lower() else "active" if "in progress" in s.lower() else
                   "canceled" if re.search(r"cancel",s,re.I) else "complete" if kind and re.search(r"\b(on|repaired|resilvered)\b",s) else "idle")
            pct=re.search(r"([\d.]+)%\s+done",s)
            eta=re.search(r"([^,]+?)\s+to go",s)
            done=re.search(r"(?:repaired|resilvered)\s+(\S+)\s+in\s+(\S+)\s+with\s+(\d+)\s+errors\s+on\s+(.+)",s)
            activity={}
            for field in ("scanned","issued","resilvered","repaired"):
                m=re.search(r"(\S+)\s+(?:/\s*\S+\s+)?"+field+r"(?:\s+at\s+(\S+/s))?",s)
                if m: activity[field]={"amount":m[1],"rate":m[2]}
            pool["scan"]={"activity":activity,"kind":kind,"phase":phase,"text":s,"percent":number(pct[1]) if pct else None,
                          "eta":eta[1].strip() if eta else None,"result":done[1] if done else None,
                          "duration":done[2] if done else None,"errors":int(done[3]) if done else None,
                          "when":done[4] if done else None}
        config=False; stack=[]; section="data"
        for line in lines:
            if line.strip().startswith("config:"): config=True; continue
            if line.strip().startswith("errors:"): config=False; pool["errors"]=line.strip()[7:].strip()
            if not config: continue
            if line.strip() in ("logs","cache","spares","special","dedup"):
                section=line.strip(); stack=[]; continue
            m=re.match(r"^(\s*)(\S+)\s+(ONLINE|DEGRADED|FAULTED|OFFLINE|UNAVAIL|REMOVED|AVAIL|INUSE|SUSPENDED)\s+(\S+)\s+(\S+)\s+(\S+)",line)
            if not m: continue
            indent=len(m[1].expandtabs(8))
            while stack and stack[-1][0]>=indent: stack.pop()
            name=m[2]; parent=stack[-1][1] if stack else None
            pool["devices"].append(dict(name=name,state=m[3],read=integer(m[4]),write=integer(m[5]),
                                         checksum=integer(m[6]),parent=parent,section=section))
            stack.append((indent,name))
        pools.append(pool)
    return pools


def parse_diskstats(text, devices):
    result={}
    for line in text.splitlines():
        p=line.split()
        if len(p)<14 or p[2] not in devices: continue
        try:
            a=list(map(int,p[3:14]))
            result[p[2]]=dict(read_ops=a[0],read_bytes=a[2]*512,read_ms=a[3],write_ops=a[4],
                write_bytes=a[6]*512,write_ms=a[7],inflight=a[8],busy_ms=a[9],weighted_ms=a[10])
        except ValueError: continue
    return result


def physical_devices():
    out={}
    aliases={}
    for a in Path("/dev/disk/by-id").glob("*"):
        if "-part" in a.name: continue
        try:
            target=a.resolve().name
            if a.name.startswith(("wwn-","nvme-eui.","nvme-uuid.","ata-")): aliases.setdefault(target,a.name)
        except OSError: pass
    for p in Path("/sys/block").glob("*"):
        if not (p/"device").exists() or p.name.startswith(("loop","ram","zram","dm-","zd")): continue
        def attr(n):
            try: return read(p/n).strip()
            except OSError: return None
        out[p.name]=dict(name=p.name, model=attr("device/model"), serial=attr("device/serial"),
                         wwn=attr("wwid") or attr("device/wwid") or aliases.get(p.name), major_minor=attr("dev"))
    return out


def disk_rates(cur,prev,elapsed):
    out={k:rate(cur[k],prev.get(k),elapsed) for k in ("read_bytes","write_bytes","read_ops","write_ops")}
    for side in ("read","write"):
        n=diff(cur[side+"_ops"],prev.get(side+"_ops"))
        out[side+"_latency_ms"]=ratio(diff(cur[side+"_ms"],prev.get(side+"_ms")),n)
        out[side+"_size_bytes"]=ratio(diff(cur[side+"_bytes"],prev.get(side+"_bytes")),n)
    out.update(inflight=cur["inflight"],queue_depth=ratio(diff(cur["weighted_ms"],prev.get("weighted_ms")),elapsed*1000),
               busy_pct=ratio(diff(cur["busy_ms"],prev.get("busy_ms")),elapsed*10))
    return out


def parse_iostat(text, pool_names=None):
    """Parse one -H -p -v report (base six numerical columns; optional latency/queue columns)."""
    rows=[]; pool=None; names=set(pool_names or ())
    for line in text.splitlines():
        p=line.rstrip().split("\t")
        if len(p)<7: continue
        name=p[0].strip()
        if not name or name in ("logs","cache","spares","special","dedup"): continue
        if name in names or (not names and not p[0].startswith((" ","\t")) and integer(p[1]) is not None):
            pool=name
        if pool is None: continue
        row=dict(name=name,pool=pool,is_pool=name==pool,allocated=integer(p[1]),free=integer(p[2]),
                 read_ops=integer(p[3]),write_ops=integer(p[4]),read_bytes=integer(p[5]),write_bytes=integer(p[6]))
        for side in ("read","write"):
            row[side+"_size_bytes"]=ratio(row[side+"_bytes"],row[side+"_ops"])
        # OpenZFS -l emits pairs for total, disk, sync, async and scrub waits.
        if len(p)>=15:
            for i,k in enumerate(("total_wait","disk_wait","syncq_wait","asyncq_wait")):
                for j,side in enumerate(("read","write")):
                    row[k+"_"+side+"_ns"]=integer(p[7+i*2+j])
        rows.append(row)
    return rows


def cron_field(expr,lo,hi,aliases=None,sunday=False):
    expr=str(expr).lower()
    for key,val in (aliases or {}).items():
        expr=re.sub(r"(?<![a-z])"+key+r"(?![a-z])",str(val),expr)
    vals=set()
    for item in expr.split(","):
        bits=item.split("/")
        if len(bits)>2: raise ValueError("invalid cron step")
        base=bits[0]; step=int(bits[1]) if len(bits)==2 else 1
        if step<=0: raise ValueError("invalid cron step")
        if base=="*": a,b=lo,hi
        elif "-" in base: a,b=map(int,base.split("-"))
        else: a=int(base); b=hi if len(bits)==2 else a
        if not lo<=a<=b<=hi: raise ValueError("cron value out of range")
        vals.update(range(a,b+1,step))
    if sunday and 7 in vals: vals.remove(7); vals.add(0)
    return vals


class Schedule:
    """Five-field Vixie-style cron with inclusive same-day TrueNAS time window.
    Nonexistent civil times skipped; ambiguous times enumerated, pending host validation."""
    def __init__(self, data):
        self.raw=data
        self.minutes=cron_field(data.get("minute","0"),0,59)
        self.hours=cron_field(data.get("hour","*"),0,23)
        self.days=cron_field(data.get("dom","*"),1,31)
        self.months=cron_field(data.get("month","*"),1,12,dict(zip(
            ("jan","feb","mar","apr","may","jun","jul","aug","sep","oct","nov","dec"),range(1,13))))
        self.weekdays=cron_field(data.get("dow","*"),0,7,dict(zip(
            ("sun","mon","tue","wed","thu","fri","sat"),range(7))),True)
        self.dom_star=str(data.get("dom","*")).startswith("*")
        self.dow_star=str(data.get("dow","*")).startswith("*")
        self.begin=dt.time.fromisoformat(data.get("begin","00:00"))
        self.end=dt.time.fromisoformat(data.get("end","23:59"))
        if self.begin>self.end: raise ValueError("overnight window requires host-specific validation")
        self.times=[dt.time(h,m) for h in sorted(self.hours) for m in sorted(self.minutes)
                    if self.begin<=dt.time(h,m)<=self.end]
    def matches_day(self,d):
        dom=d.day in self.days; dow=(d.weekday()+1)%7 in self.weekdays
        return d.month in self.months and ((dom and dow) if self.dom_star or self.dow_star else (dom or dow))
    def occurrences(self,after,tz,limit=1,until=None):
        if not self.times: return []
        start=dt.datetime.fromtimestamp(after,tz).date()
        end=dt.datetime.fromtimestamp(until,tz).date() if until is not None else start+dt.timedelta(days=366*8)
        result=[]; date=start
        while date<=end and len(result)<limit:
            if self.matches_day(date):
                values=set()
                for t in self.times:
                    local=dt.datetime.combine(date,t)
                    for fold in (0,1):
                        stamp=local.replace(tzinfo=tz,fold=fold).timestamp()
                        if dt.datetime.fromtimestamp(stamp,tz).replace(tzinfo=None)!=local: continue
                        if stamp>after and (until is None or stamp<=until): values.add(int(stamp))
                result.extend(sorted(values)[:limit-len(result)])
            date+=dt.timedelta(days=1)
        return result


def timezone_for(cfg):
    if cfg["timezone"]: return ZoneInfo(cfg["timezone"])
    try:
        path=Path("/etc/localtime").resolve()
        if "/zoneinfo/" in str(path): return ZoneInfo(str(path).split("/zoneinfo/",1)[1])
        with open("/etc/localtime","rb") as f: return ZoneInfo.from_file(f,key="host local time")
    except (OSError,ValueError): raise RuntimeError("host timezone unavailable; configure timezone explicitly")


def applies(task,dataset):
    root=task.get("dataset","")
    if not root: return False
    if dataset!=root and not (task.get("recursive") and dataset.startswith(root+"/")): return False
    return not any(dataset==e or dataset.startswith(e+"/") for e in task.get("exclude",[]))


def snapshot_match(task,snapshot):
    name=snapshot.get("name","")
    if "@" not in name: return False
    dataset,label=name.rsplit("@",1)
    if not applies(task,dataset): return False
    schema=task.get("naming_schema")
    if not schema: return False
    try: dt.datetime.strptime(label,schema); return True
    except (ValueError,TypeError): return False


def retention_seconds(task):
    v=integer(task.get("lifetime_value"))
    unit=task.get("lifetime_unit")
    return v*{"HOUR":3600,"DAY":86400,"WEEK":604800}[unit] if v is not None and unit in ("HOUR","DAY","WEEK") else None


class Store:
    def __init__(self,cfg):
        self.cfg=cfg; self.lock=threading.RLock(); self.sources={}; self.data={}; self.history=collections.deque(maxlen=cfg["history_max_points"])
        self.events=collections.deque(maxlen=1000); self.previous={}; self.scan_history={}; self.stop=threading.Event(); self.persist_queue=collections.deque(maxlen=10000)
    def event(self,severity,message,source="dashboard"):
        with self.lock:
            self.events.append(dict(ts=time.time(),severity=severity,message=str(message)[:500],source=source))
    def publish(self,name,value,period):
        now=time.time()
        with self.lock:
            old=self.sources.get(name,{})
            if old.get("status")=="error": self.event("info",name+" recovered",name)
            self.sources[name]=dict(status="ok",observed_at=now,last_success=now,interval=period,error=None)
            self.data[name]=value
    def failure(self,name,error,period):
        with self.lock:
            old=self.sources.get(name,{})
            error=str(error)[:400]
            if old.get("error")!=error: self.event("warning",name+": "+error,name)
            self.sources[name]=dict(status="error",observed_at=old.get("observed_at"),last_success=old.get("last_success"),interval=period,error=error,last_attempt=time.time())
    def get(self,name,default=None):
        with self.lock: return self.data.get(name,default)
    def snapshot(self):
        now=time.time()
        with self.lock:
            sources={k:dict(v,stale=(v.get("last_success") is None or now-v["last_success"]>max(v["interval"]*3,10))) for k,v in self.sources.items()}
            return dict(schema_version=1,server_ts=now,hostname=os.uname().nodename,collectors=sources,**self.data)
    def record(self,group,identity,values):
        vals={k:v for k,v in values.items() if isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v)}
        if not vals: return
        sample=dict(ts=time.time(),group=group,id=str(identity),values=vals)
        with self.lock:
            self.history.append(sample)
            cutoff=sample["ts"]-self.cfg["history_seconds"]
            while self.history and self.history[0]["ts"]<cutoff: self.history.popleft()
            if self.cfg["history_db"]: self.persist_queue.append(sample)
    def history_query(self,group,identity,seconds,limit):
        cutoff=time.time()-seconds
        with self.lock: rows=[r for r in self.history if r["group"]==group and r["id"]==identity and r["ts"]>=cutoff]
        # SQLite is a read-only query path, never collection.
        if self.cfg["history_db"] and seconds>self.cfg["history_seconds"]:
            try:
                uri=Path(self.cfg["history_db"]).resolve().as_uri()+"?mode=ro"
                with sqlite3.connect(uri,uri=True,timeout=1) as db:
                    old=db.execute("SELECT ts,payload FROM samples WHERE grp=? AND ident=? AND ts>=? AND ts<? ORDER BY ts",
                        (group,identity,cutoff,rows[0]["ts"] if rows else time.time())).fetchall()
                rows=[dict(ts=t,id=identity,group=group,values=json.loads(v)) for t,v in old]+rows
            except (sqlite3.Error,OSError): pass
        # Choose representative evenly-spaced observations, not misleading averages.
        if len(rows)>limit:
            rows=[rows[round(i*(len(rows)-1)/(limit-1))] for i in range(limit)]
        return rows


class Collectors:
    def __init__(self,store):
        self.s=store; self.cfg=store.cfg; self.baselines={}; self.threads=[]; self.smart_offset=0
    def run(self,name,*args,**kw): return command(name,*args,timeout=self.cfg["command_timeout"],**kw)[0]
    def delta(self,key,now):
        stamp=time.monotonic(); prev,old=self.baselines.get(key,({},stamp))
        self.baselines[key]=(now,stamp)
        return prev,stamp-old
    def periodic(self,name,period,fn):
        def loop():
            while not self.s.stop.is_set():
                start=time.monotonic()
                try: self.s.publish(name,fn(),period)
                except Exception as e: self.s.failure(name,e,period)
                self.s.stop.wait(max(.1,period-(time.monotonic()-start)))
        t=threading.Thread(target=loop,name=name,daemon=True); t.start(); self.threads.append(t)
    def dataset_io(self):
        if not ROOT.is_dir(): raise RuntimeError("ZFS kstat directory unavailable")
        now={}; meta={}
        for p in ROOT.glob("*/objset-*"):
            try:
                v=kstat(read(p)); name=v.get("dataset_name")
                if name and all(v.get(k) is not None for k in ("nread","nwritten","reads","writes")):
                    now[str(p)]=v; meta[str(p)]=name
            except OSError: continue
        if not now: raise RuntimeError("no readable dataset counters")
        if len(now)>self.cfg["max_entities"]: raise RuntimeError("dataset I/O entity limit exceeded")
        prev,elapsed=self.delta("dataset_io",now); rows=[]
        for path,v in now.items():
            old=prev.get(path,{})
            if old.get("dataset_name")!=v["dataset_name"]: old={}
            row=dict(name=meta[path],pool=meta[path].split("/")[0],
                **{out:rate(v[k],old.get(k),elapsed) for out,k in (("read_bytes","nread"),("write_bytes","nwritten"),("read_ops","reads"),("write_ops","writes"))})
            rows.append(row); self.s.record("dataset",row["name"],row)
        return rows
    def disk_io(self):
        devices=physical_devices()
        now=parse_diskstats(read("/proc/diskstats"),devices)
        old,elapsed=self.delta("disk_io",{k:dict(v,identity=devices[k]["wwn"] or devices[k]["serial"] or devices[k]["major_minor"]) for k,v in now.items()})
        rows=[]
        for name,v in now.items():
            identity=devices[name]["wwn"] or devices[name]["serial"] or devices[name]["major_minor"]
            prev=old.get(name,{})
            if prev.get("identity")!=identity: prev={}
            row=dict(devices[name],id=identity,**disk_rates(v,prev,elapsed))
            rows.append(row); self.s.record("disk",identity,row)
        return rows
    def pool_stream(self):
        period=self.cfg["fast_interval"]
        def loop():
            while not self.s.stop.is_set():
                p=None
                try:
                    exe=executable("zpool")
                    if not exe: raise RuntimeError("zpool not installed")
                    # Timestamp markers delimit reports; discard initial lifetime report.
                    args=[exe,"iostat","-H","-p","-v","-T","u",str(period)]
                    if self.cfg["advanced"] and not getattr(self,"basic_iostat",False): args[2:2]=["-l"]
                    p=subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,
                        env={**os.environ,"LC_ALL":"C"},bufsize=1)
                    self.pool_proc=p
                    self.pool_started=time.monotonic()
                    frame=[]; seen=0
                    for line in p.stdout:
                        if self.s.stop.is_set(): break
                        if re.fullmatch(r"\s*\d{9,12}\s*",line):
                            if seen>=2 and frame:
                                names=[x["name"] for x in self.s.get("status",{}).get("pools",[])]
                                rows=parse_iostat("".join(frame),names)
                                if rows:
                                    self.s.publish("pool_io",rows,period); 
                                    for r in rows: self.s.record("pool" if r["is_pool"] else "vdev",r["name"] if r["is_pool"] else r["pool"]+"/"+r["name"],r)
                                else: self.s.failure("pool_io","unrecognized iostat output or no pools",period)
                            seen+=1; frame=[]
                        else: frame.append(line)
                    if not self.s.stop.is_set(): raise RuntimeError("zpool iostat stream exited")
                except Exception as e:
                    self.s.failure("pool_io",e,period)
                    self.basic_iostat=True
                finally:
                    if p:
                        if p.poll() is None: p.terminate()
                        try: p.wait(timeout=2)
                        except subprocess.TimeoutExpired: p.kill(); p.wait()
                    self.pool_proc=None
                self.s.stop.wait(5)
        self.pool_proc=None
        t=threading.Thread(target=loop,name="pool_io",daemon=True); t.start(); self.threads.append(t)
    def status(self):
        raw=self.run("zpool","status","-v","-P"); pools=parse_status(raw)
        if not pools and "no pools available" not in raw.lower(): raise RuntimeError("unrecognized zpool status")
        old={p["name"]:p for p in self.s.get("status",{}).get("pools",[])}
        for p in pools:
            prior=old.get(p["name"],{})
            if p["health"]!=prior.get("health") and prior: self.s.event("warning" if p["health"]!="ONLINE" else "info",f"{p['name']} health: {p['health']}","zfs")
            scan=p["scan"]
            if scan and scan["kind"]:
                if scan["phase"]=="complete":
                    self.s.scan_history[(p["name"],scan["kind"])]=scan
                prior_scan=prior.get("scan") or {}
                if (scan["phase"],scan["kind"])!=(prior_scan.get("phase"),prior_scan.get("kind")):
                    self.s.event("info",f"{p['name']} {scan['kind']} {scan['phase']}","zfs")
            p["last_scrub"]=self.s.scan_history.get((p["name"],"scrub"))
            p["last_resilver"]=self.s.scan_history.get((p["name"],"resilver"))
            previous={d["name"]:d for d in prior.get("devices",[])}
            for d in p["devices"]:
                if d["name"].startswith("/dev/"):
                    try:
                        target=Path(d["name"]).resolve().name
                        sys=Path("/sys/class/block")/target
                        physical=sys.resolve().parent.name if (sys/"partition").exists() else target
                        d["physical_disk"]=physical
                    except OSError: pass
                before=previous.get(d["name"],{})
                d["increases"]={k:diff(d[k],before.get(k)) for k in ("read","write","checksum")}
                if any((x or 0)>0 for x in d["increases"].values()): self.s.event("warning",f"{p['name']}/{d['name']} ZFS errors increased","zfs")
        def legacy(kind):
            matches=[(p,p["scan"]) for p in pools if p["scan"] and p["scan"]["kind"]==kind]
            match=next(((p,s) for p,s in matches if s["phase"]=="active"),matches[0] if matches else (None,None))
            p,s=match
            return dict(active=bool(s and s["phase"]=="active"),pool=p["name"] if p else None,
                state=s["text"] if s else "No "+kind+" information",pct_done=s["percent"] if s else None,
                eta=s["eta"] if s else None,result=s["result"] if s else None,duration=s["duration"] if s else None,when=s["when"] if s else None)
        return dict(ts=int(time.time()),output=raw,pools=pools,resilver=legacy("resilver"),scrub=legacy("scrub"))
    def capacity(self):
        fields="name,size,alloc,free,cap,frag,health,dedupratio".split(",")
        rows=tabular(self.run("zpool","list","-H","-p","-o",",".join(fields)),fields)
        for r in rows:
            for k in ("size","alloc","free","cap","frag"): r[k]=integer(r[k].rstrip("%"))
            self.s.record("capacity",r["name"],r)
        return rows
    def datasets(self):
        fields="name,type,used,avail,refer,logicalused,compressratio,usedbysnapshots,usedbydataset".split(",")
        rows=tabular(self.run("zfs","list","-H","-p","-t","filesystem,volume","-o",",".join(fields)),fields)
        if len(rows)>self.cfg["max_entities"]: raise RuntimeError("dataset inventory limit exceeded")
        for r in rows:
            for k in ("used","avail","refer","logicalused","usedbysnapshots","usedbydataset"): r[k]=integer(r[k])
            self.s.record("dataset_capacity",r["name"],r)
        return rows
    def snapshots(self):
        fields="name,creation,used,refer,written,userrefs,defer_destroy,clones".split(",")
        try: raw=self.run("zfs","list","-H","-p","-t","snapshot","-o",",".join(fields))
        except RuntimeError as e:
            if "no datasets available" in str(e): return []
            raise
        rows=tabular(raw,fields)
        if len(rows)>self.cfg["max_entities"]*20: raise RuntimeError("snapshot inventory limit exceeded")
        for r in rows:
            for k in ("creation","used","refer","written","userrefs"): r[k]=integer(r[k])
            r["dataset"]=r["name"].rsplit("@",1)[0]
        old=self.s.get("snapshots",None)
        if old is not None:
            before={r["name"] for r in old}; now={r["name"] for r in rows}
            if now-before or before-now: self.s.event("info",f"Snapshot inventory: +{len(now-before)} / -{len(before-now)} (removal may be normal expiry)","snapshots")
        return rows
    def tasks(self):
        tasks=json.loads(self.run("midclt","call","pool.snapshottask.query"))
        if not isinstance(tasks,list): raise RuntimeError("unexpected middleware response")
        return [{k:t.get(k) for k in ("id","dataset","enabled","recursive","exclude","schedule","lifetime_value","lifetime_unit","naming_schema","allow_empty","state")} for t in tasks]
    def arc(self):
        v=kstat(read(ROOT/"arcstats")); old,elapsed=self.delta("arc",v)
        row={k:v.get(k) for k in ("size","c","c_max","compressed_size","uncompressed_size","l2_size","l2_asize")}
        for prefix in ("","demand_data_","demand_metadata_","prefetch_data_","prefetch_metadata_","l2_"):
            hits=diff(v.get(prefix+"hits"),old.get(prefix+"hits")); misses=diff(v.get(prefix+"misses"),old.get(prefix+"misses"))
            row[prefix+"hits_s"]=ratio(hits,elapsed); row[prefix+"misses_s"]=ratio(misses,elapsed)
            row[prefix+"hit_pct"]=ratio(hits*100,hits+misses) if hits is not None and misses is not None else None
        for key in ("evict_skip","evict_not_enough","evict_l2_cached","evict_l2_eligible"):
            row[key+"_s"]=rate(v.get(key),old.get(key),elapsed)
        self.s.record("arc","host",row); return row
    def host(self):
        cpu=list(map(int,read("/proc/stat").splitlines()[0].split()[1:9]))
        counters=dict(total=sum(cpu),idle=cpu[3],iowait=cpu[4]); old,elapsed=self.delta("cpu",counters)
        total=diff(counters["total"],old.get("total")); idle=diff(counters["idle"],old.get("idle")); wait=diff(counters["iowait"],old.get("iowait"))
        mem={x.split(":")[0]:integer(x.split()[1]) for x in read("/proc/meminfo").splitlines() if len(x.split())>=2}
        row=dict(cpu_pct=ratio((total-idle-wait)*100,total) if None not in (total,idle,wait) else None,
            iowait_pct=ratio(wait*100,total) if wait is not None else None,
            memory_total=mem["MemTotal"]*1024,memory_available=mem.get("MemAvailable",0)*1024,
            swap_total=mem.get("SwapTotal",0)*1024,swap_free=mem.get("SwapFree",0)*1024,
            uptime=number(read("/proc/uptime").split()[0]),load1=number(read("/proc/loadavg").split()[0]))
        for resource in ("cpu","memory","io"):
            try:
                for line in read("/proc/pressure/"+resource).splitlines():
                    kind,*parts=line.split()
                    if resource=="cpu" and kind=="full": continue
                    for kv in parts:
                        k,v=kv.split("=")
                        if k.startswith("avg"): row[f"psi_{resource}_{kind}_{k}"]=number(v)
            except OSError: continue
        vm={x.split()[0]:integer(x.split()[1]) for x in read("/proc/vmstat").splitlines() if len(x.split())==2}
        before,secs=self.delta("vmstat",vm)
        for k in ("pgpgin","pgpgout","pswpin","pswpout"): row[k+"_s"]=rate(vm.get(k),before.get(k),secs)
        self.s.record("host","host",row); return row
    def network(self):
        now={}
        for line in read("/proc/net/dev").splitlines()[2:]:
            if ":" not in line: continue
            name,raw=line.split(":",1); a=list(map(int,raw.split()))
            if len(a)>=16: now[name.strip()]=dict(rx_bytes=a[0],tx_bytes=a[8],rx_errors=a[2],tx_errors=a[10],rx_drop=a[3],tx_drop=a[11])
        old,secs=self.delta("network",now); rows=[]
        for name,v in now.items():
            row=dict(name=name,**{k:rate(x,old.get(name,{}).get(k),secs) for k,x in v.items()})
            rows.append(row); self.s.record("network",name,row)
        return rows
    def smart(self):
        if not executable("smartctl"): raise RuntimeError("smartctl not installed")
        results=[]
        for name,info in physical_devices().items():
            try:
                options=["-a","-j"]+([] if name.startswith("nvme") else ["-n","standby"])
                raw,rc=command("smartctl",*options,"/dev/"+name,timeout=min(self.cfg["command_timeout"],8),allow_error=True)
                v=json.loads(raw); attrs={a.get("id"):a.get("raw",{}).get("value") for a in v.get("ata_smart_attributes",{}).get("table",[])}
                nv=v.get("nvme_smart_health_information_log",{})
                passed=v.get("smart_status",{}).get("passed")
                status="standby/unknown" if passed is None else "healthy" if passed else "failed"
                if rc&3: status="unavailable"
                row=dict(info,status=status,exit_status=rc,temperature=v.get("temperature",{}).get("current",nv.get("temperature")),
                    power_on_hours=v.get("power_on_time",{}).get("hours",nv.get("power_on_hours")),
                    reallocated=attrs.get(5),pending=attrs.get(197),uncorrectable=attrs.get(198),crc=attrs.get(199),
                    wear=nv.get("percentage_used"),spare=nv.get("available_spare"),media_errors=nv.get("media_errors"),unsafe_shutdowns=nv.get("unsafe_shutdowns"),critical_warning=nv.get("critical_warning"),
                    self_test=(v.get("ata_smart_self_test_log",{}).get("standard",{}).get("table") or [{}])[0].get("status",{}).get("string"))
                results.append(row); self.s.record("smart",info["wwn"] or info["serial"] or name,row)
            except Exception as e: results.append(dict(info,status="unavailable",error=str(e)[:150]))
        return results
    def advanced(self):
        out={}
        for key,method in (("replication","replication.query"),("services","service.query")):
            try:
                v=json.loads(self.run("midclt","call",method))
                fields=("id","name","enabled","state","last_snapshot","schedule") if key=="replication" else ("service","state","enable")
                out[key]=[{k:r.get(k) for k in fields} for r in v]
            except Exception as e: out[key]={"error":str(e)[:150]}
        temps=[]
        for p in Path("/sys/class/hwmon").glob("hwmon*"):
            for f in p.glob("temp*_input"):
                try:
                    label=f.with_name(f.name.replace("_input","_label"))
                    temps.append(dict(sensor=read(p/"name").strip()+":"+ (read(label).strip() if label.exists() else f.stem),celsius=int(read(f))/1000))
                except (ValueError,OSError): continue
        out["temperatures"]=temps
        try:
            out["queue_report"]=command("zpool","iostat","-v","-q","-y","1","1",timeout=self.cfg["command_timeout"])[0][:80000]
        except Exception as e: out["queue_report"]={"error":str(e)[:150]}
        try:
            raw=self.run("zpool","events","-v")
            events=raw.splitlines()
            prior=self.s.get("advanced",{}).get("zfs_event_tail","")
            # Keep only bounded tail, identify newly observed lines conservatively.
            tail="\n".join(events[-120:])
            for line in events[-120:]:
                if line and not line.startswith((" ","\t")) and line not in str(prior).splitlines():
                    self.s.event("info",line,"zfs-events")
            out["zfs_event_tail"]=tail
        except Exception as e: out["zfs_event_tail"]={"error":str(e)[:150]}
        if self.cfg["histograms"]:
            for key,flag in (("latency_histogram","-w"),("request_histogram","-r")):
                try: out[key]=command("zpool","iostat","-v",flag,"-y","1","1",timeout=self.cfg["command_timeout"])[0][:80000]
                except Exception as e: out[key]={"error":str(e)[:150]}
        txgs={}
        for p in ROOT.glob("*/txgs"):
            try: txgs[p.parent.name]="\n".join(read(p).splitlines()[-10:])
            except OSError: pass
        out["txgs"]=txgs
        if executable("incus"):
            try:
                instances=json.loads(self.run("incus","list","--format","json"))
                out["incus"]=[dict(name=x.get("name"),type=x.get("type"),status=x.get("status")) for x in instances]
            except Exception as e: out["incus"]={"error":str(e)[:150]}
        if executable("nvidia-smi"):
            try: out["gpu"]=self.run("nvidia-smi","--query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total,power.draw","--format=csv,noheader,nounits")[:4000]
            except Exception as e: out["gpu"]={"error":str(e)[:150]}
        if executable("smbstatus"):
            try:
                smb=json.loads(self.run("smbstatus","--json"))
                out["smb"]={"sessions":len(smb.get("sessions",{})),"shares":len(smb.get("tcons",{}))}
            except Exception as e: out["smb"]={"error":str(e)[:150]}
        try: out["nfs_server"]=read("/proc/net/rpc/nfsd")[:6000]
        except OSError: pass
        if self.cfg["log_events"] and executable("journalctl"):
            try:
                logs=self.run("journalctl","-k","-p","warning","-n","50","--no-pager","-o","short-iso")
                prior=self.s.get("advanced",{}).get("kernel_warnings","")
                for line in logs.splitlines():
                    if line not in str(prior).splitlines(): self.s.event("warning",line,"kernel")
                out["kernel_warnings"]=logs
            except Exception as e: out["kernel_warnings"]={"error":str(e)[:150]}
        return out
    def persist(self):
        path=self.cfg["history_db"]
        try:
            db=sqlite3.connect(path,timeout=5)
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS samples(ts REAL,grp TEXT,ident TEXT,payload TEXT)")
                db.execute("CREATE INDEX IF NOT EXISTS lookup ON samples(grp,ident,ts)")
            while not self.s.stop.is_set():
                self.s.stop.wait(10)
                with self.s.lock:
                    batch=list(self.s.persist_queue); self.s.persist_queue.clear()
                with db:
                    db.executemany("INSERT INTO samples VALUES (?,?,?,?)",[(r["ts"],r["group"],r["id"],json.dumps(r["values"])) for r in batch])
                    db.execute("DELETE FROM samples WHERE ts<?",(time.time()-self.cfg["history_db_hours"]*3600,))
                    db.execute("DELETE FROM samples WHERE rowid IN (SELECT rowid FROM samples ORDER BY rowid DESC LIMIT -1 OFFSET ?)",(self.cfg["history_db_max_rows"],))
                self.s.publish("persistence",{"path_configured":True},10)
            db.close()
        except Exception as e: self.s.failure("persistence",e,10)
    def watchdog(self):
        proc=getattr(self,"pool_proc",None)
        if proc and proc.poll() is None:
            info=self.s.snapshot()["collectors"].get("pool_io",{})
            if time.monotonic()-getattr(self,"pool_started",time.monotonic())>max(15,self.cfg["fast_interval"]*5) and (
                info.get("last_success") is None or time.time()-info["last_success"]>max(15,self.cfg["fast_interval"]*5)):
                proc.terminate()
        return {"running":True}
    def start(self):
        f=self.cfg["fast_interval"]; h=self.cfg["health_interval"]; i=self.cfg["inventory_interval"]
        self.periodic("status",h,self.status); self.pool_stream(); self.periodic("watchdog",5,self.watchdog)
        for n,fn in (("dataset_io",self.dataset_io),("disk_io",self.disk_io),("arc",self.arc),("host",self.host),("network",self.network)): self.periodic(n,f,fn)
        for n,fn in (("capacity",self.capacity),("datasets",self.datasets),("snapshots",self.snapshots),("tasks",self.tasks)): self.periodic(n,i,fn)
        if self.cfg["smart"]: self.periodic("smart",self.cfg["smart_interval"],self.smart)
        if self.cfg["advanced"]: self.periodic("advanced",self.cfg["advanced_interval"],self.advanced)
        if self.cfg["history_db"]:
            t=threading.Thread(target=self.persist,daemon=True); t.start(); self.threads.append(t)
    def close(self):
        self.s.stop.set()
        p=getattr(self,"pool_proc",None)
        if p and p.poll() is None: p.terminate()
        for t in self.threads: t.join(timeout=.5)


def schedule_summary(raw):
    minute=str(raw.get("minute","0")); hour=str(raw.get("hour","*"))
    if all(str(raw.get(k,"*"))=="*" for k in ("dom","month","dow")):
        if hour=="*" and minute.startswith("*/"): return "Every "+minute[2:]+" minutes"
        if hour=="*" and minute.isdigit(): return "Hourly at :"+minute.zfill(2)
        if hour.isdigit() and minute.isdigit(): return "Daily at "+hour.zfill(2)+":"+minute.zfill(2)
    return "Custom cron schedule"


def protection_view(store,now=None):
    now=time.time() if now is None else now
    tz=timezone_for(store.cfg)
    tasks=store.get("tasks",[]) or []; snapshots=store.get("snapshots",[]) or []
    datasets=store.get("datasets",[]) or []
    by_dataset=collections.defaultdict(list)
    for s in snapshots: by_dataset[s["dataset"]].append(s)
    coverage=[]; task_rows=[]; timeline=[]; matches={}; stale_sources=[]
    states=store.snapshot()["collectors"]
    for src in ("snapshots","tasks","datasets"):
        if states.get(src,{}).get("status")!="ok" or states.get(src,{}).get("stale"): stale_sources.append(src)
    for task in tasks:
        row=dict(task,timezone=str(tz),next_ts=None,last_snapshot=None,schedule_error=None,coverage_count=0,summary=schedule_summary(task.get("schedule") or {}))
        sch=None
        if task.get("enabled"):
            try:
                sch=Schedule(task.get("schedule") or {})
                upcoming=sch.occurrences(now,tz,limit=1000,until=now+7*86400)
                next_one=upcoming[:1] or sch.occurrences(now,tz)
                row["next_ts"]=next_one[0] if next_one else None
                for ts in upcoming:
                    timeline.append(dict(ts=ts,task_id=task["id"],dataset=task["dataset"]))
            except (TypeError,ValueError,OverflowError) as e: row["schedule_error"]=str(e)
        matched=[s for s in snapshots if snapshot_match(task,s)]
        valid=[s for s in matched if s["creation"] is not None]
        if valid: row["last_snapshot"]=max(valid,key=lambda s:s["creation"])
        matches[task["id"]]={}
        for s in valid:
            prior=matches[task["id"]].get(s["dataset"])
            if prior is None or s["creation"]>prior["creation"]: matches[task["id"]][s["dataset"]]=s
        row["coverage_count"]=sum(applies(task,d["name"]) for d in datasets)
        task_rows.append(row)
    for ds in datasets:
        name=ds["name"]; snaps=by_dataset[name]; times=[s["creation"] for s in snaps if s["creation"] is not None]
        policies=[t for t in task_rows if t.get("enabled") and applies(t,name)]
        status="unknown" if stale_sources else "unconfigured" if not policies else "observed" if all(matches[t["id"]].get(name) for t in policies) else "no matching snapshot"
        # Conservative freshness: inspect predicted occurrences after each latest observed matching snapshot.
        # Empty-snapshot policies may legitimately skip executions, so flag only possible lateness.
        late=[]
        if status!="unknown":
            for t in policies:
                last=matches[t["id"]].get(name)
                if last and t.get("allow_empty") is True and not t.get("schedule_error"):
                    try:
                        cutoff=now-store.cfg["snapshot_grace_minutes"]*60
                        occurrence=Schedule(t["schedule"]).occurrences(last["creation"],tz,limit=1,until=cutoff)
                        if occurrence: late.append(t["id"])
                    except (ValueError,TypeError): pass
            if late: status="possibly late"
        coverage.append(dict(name=name,count=len(snaps),oldest=min(times) if times else None,
            newest=max(times) if times else None,created_24h=sum(x>=now-86400 for x in times),usedbysnapshots=ds.get("usedbysnapshots"),
            task_ids=[t["id"] for t in policies],status=status,possible_late_tasks=late))
    timeline.sort(key=lambda x:(x["ts"],str(x["task_id"])))
    # Retention candidate only if every matching enabled policy has a fixed-duration expiry
    # and the snapshot has no known dependency. Overlaps use longest retention.
    retention=[]
    for s in snapshots:
        if s.get("creation") is None or s.get("userrefs")!=0 or s.get("clones") not in ("-","") or s.get("defer_destroy")!="off": continue
        policies=[t for t in tasks if snapshot_match(t,s)]
        values=[retention_seconds(t) for t in policies]
        if values and all(v is not None for v in values) and now-s["creation"]>max(values):
            retention.append(s["name"])
    return dict(tasks=task_rows,timeline=timeline[:5000],timeline_truncated=len(timeline)>5000 or any(
        sum(1 for x in timeline if x["task_id"]==t["id"])>=1000 for t in task_rows),
        snapshot_count=len(snapshots),created_24h=sum(1 for x in snapshots if x.get("creation") is not None and x["creation"]>=now-86400),coverage=coverage,retention_candidates=retention[:500],retention_count=len(retention),
        stale_sources=stale_sources,timezone=str(tz),computed_at=now)


def alerts(s):
    data=s.snapshot(); cfg=s.cfg; rows=[]
    def add(level,source,msg): rows.append(dict(severity=level,source=source,message=msg))
    for name,col in data["collectors"].items():
        if col["status"]!="ok" or col["stale"]: add("warning",name,col.get("error") or "Stale data")
    for p in data.get("status",{}).get("pools",[]):
        if p["health"]!="ONLINE": add("critical","zfs",p["name"]+": "+p["health"])
        for d in p["devices"]:
            if any((d[k] or 0)>0 for k in ("read","write","checksum")): add("warning","zfs",p["name"]+"/"+d["name"]+" has errors")
    for r in data.get("capacity",[]):
        if r["cap"] is not None and r["cap"]>=cfg["capacity_warn"]:
            add("critical" if r["cap"]>=cfg["capacity_critical"] else "warning","capacity",f"{r['name']} {r['cap']}% allocated")
    for r in data.get("smart",[]):
        if r["status"]=="failed" or any((r.get(k) or 0)>0 for k in ("pending","uncorrectable","critical_warning","media_errors")):
            add("warning","smart",r["name"]+" reports health concern")
    for r in data.get("disk_io",[]):
        if max(r.get("read_latency_ms") or 0,r.get("write_latency_ms") or 0)>=cfg["latency_warn_ms"]:
            add("warning","disk",r["name"]+" elevated average latency (single sample)")
    for r in data.get("datasets",[]):
        if r.get("usedbysnapshots") is not None and r.get("used") and r["usedbysnapshots"]/r["used"]*100>=cfg["snapshot_space_warn"]:
            add("info","snapshot",r["name"]+" snapshot footprint exceeds configured share of dataset used space")
    protection=data.get("protection",{})
    for r in protection.get("coverage",[]):
        if r["status"] in ("possibly late","no matching snapshot"): add("warning","snapshot",r["name"]+": "+r["status"])
    return rows[:1000]


def prometheus(s):
    data=s.snapshot(); lines=[]
    def emit(metric,v,labels):
        if not isinstance(v,(int,float)) or isinstance(v,bool) or not math.isfinite(v): return
        label=",".join(k+'="'+str(x).replace("\\","\\\\").replace("\n","\\n").replace('"','\\"')+'"' for k,x in labels.items())
        lines.append(f"zfsdash_{metric}"+("{"+label+"}" if label else "")+f" {v}")
    for group in ("pool_io","dataset_io","disk_io","capacity","datasets","network","smart"):
        for r in data.get(group,[])[:s.cfg["max_entities"]]:
            labels={"entity":r.get("name",""),"pool":r.get("pool","")}
            for k,v in r.items():
                if k in ("read_bytes","write_bytes","rx_bytes","tx_bytes","read_ops","write_ops") and group.endswith("_io") or group=="network" and k in ("rx_bytes","tx_bytes","rx_errors","tx_errors","rx_drop","tx_drop"):
                    k+="_per_second"
                if re.fullmatch("[a-zA-Z_][a-zA-Z0-9_]*",k): emit(group+"_"+k,v,labels)
    for group in ("arc","host"):
        for k,v in data.get(group,{}).items(): emit(group+"_"+k,v,{})
    for n,c in data["collectors"].items(): emit("collector_up",int(c["status"]=="ok" and not c["stale"]),{"collector":n})
    # OpenMetrics text format: rate observations are gauges, without misleading counter semantics.
    return "\n".join(lines)+"\n"


class Server(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,addr,store):
        self.store=store; self.slots=threading.BoundedSemaphore(16)
        super().__init__(addr,Handler)
    def process_request(self,request,address):
        if not self.slots.acquire(blocking=False):
            try: request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            finally: self.shutdown_request(request)
            return
        try: super().process_request(request,address)
        except BaseException: self.slots.release(); raise
    def process_request_thread(self,*args):
        try: super().process_request_thread(*args)
        finally: self.slots.release()


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup(); self.connection.settimeout(10)
    def reply(self,code,body,ctype="application/json; charset=utf-8"):
        if not isinstance(body,bytes): body=json.dumps(body,allow_nan=False,separators=(",",":")).encode()
        self.send_response(code)
        self.send_header("Content-Type",ctype); self.send_header("Content-Length",str(len(body)))
        self.send_header("Cache-Control","no-store"); self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("X-Frame-Options","DENY"); self.send_header("Referrer-Policy","no-referrer")
        self.send_header("Content-Security-Policy","default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        try: self.wfile.write(body)
        except (BrokenPipeError,ConnectionResetError): pass
    def do_GET(self):
        s=self.server.store
        try:
            if len(self.path)>2048: return self.reply(414,{"error":"URI too long"})
            u=urlsplit(self.path); q=parse_qs(u.query,max_num_fields=15)
            def arg(k,default): return q.get(k,[default])[0]
            path=u.path
            if path in ("/","/index.html"): return self.reply(200,HTML.encode(),"text/html; charset=utf-8")
            if path=="/api/status":
                status=s.get("status")
                return self.reply(200 if status else 503,dict(status,collector=s.snapshot()["collectors"].get("status")) if status else {"error":"status unavailable","collector":s.snapshot()["collectors"].get("status")})
            if path=="/api/metrics":
                data=s.snapshot()
                # Large inventories use their own paged endpoint.
                data.pop("snapshots",None); data.pop("tasks",None)
                return self.reply(200,data)
            if path=="/api/health": return self.reply(200,{"version":VERSION,"collectors":s.snapshot()["collectors"]})
            if path=="/api/inventory": return self.reply(200,{k:s.get(k,[]) for k in ("datasets","capacity","disk_io","status")})
            if path=="/api/history":
                group=arg("group","pool"); identity=arg("id","")
                seconds=max(1,min(86400*7,int(arg("seconds","3600")))); limit=max(2,min(2000,int(arg("limit","600"))))
                return self.reply(200,{"samples":s.history_query(group,identity,seconds,limit)})
            if path=="/api/snapshots":
                rows=s.get("snapshots",[]); query=arg("q","").lower()
                rows=[x for x in rows if query in x["name"].lower()]
                sort=arg("sort","creation")
                if sort not in ("creation","name","used","refer","written"): raise ValueError("unsupported sort")
                rows=sorted(rows,key=lambda x:(x.get(sort) is not None,x.get(sort) if x.get(sort) is not None else 0),reverse=arg("order","desc")=="desc")
                start=max(0,int(arg("offset","0"))); limit=max(1,min(500,int(arg("limit","100"))))
                return self.reply(200,{"total":len(rows),"rows":rows[start:start+limit],"collector":s.snapshot()["collectors"].get("snapshots")})
            if path in ("/api/snapshot-tasks","/api/snapshot-timeline"):
                p=s.get("protection",{})
                if path.endswith("timeline"):
                    until=time.time()+max(1,min(604800,int(arg("seconds","86400"))))
                    p=dict(timeline=[r for r in p.get("timeline",[]) if time.time()<=r["ts"]<=until],timezone=p.get("timezone"),truncated=p.get("timeline_truncated"))
                return self.reply(200,p)
            if path=="/api/events":
                with s.lock: events=list(s.events)
                return self.reply(200,{"events":events,"alerts":alerts(s)})
            if path=="/metrics" and s.cfg["prometheus"]: return self.reply(200,prometheus(s).encode(),"text/plain; version=0.0.4; charset=utf-8")
            return self.reply(404,{"error":"not found"})
        except (ValueError,TypeError,OverflowError): return self.reply(400,{"error":"invalid query"})
        except Exception:
            LOG.exception("request failed")
            return self.reply(500,{"error":"internal error"})
    def log_message(self,fmt,*args): LOG.debug(fmt,*args)


HTML=r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ZFSDash</title><style>
:root{color-scheme:light;--bg:#f3f5f7;--panel:#fff;--text:#18232e;--muted:#526577;--line:#d8e0e6;--accent:#136b94;--good:#18764b;--warn:#a65300;--bad:#a61732;--read:#1689c4;--write:#c98223}
:root[data-theme=dark]{color-scheme:dark;--bg:#101820;--panel:#182530;--text:#ebf2f6;--muted:#a3b6c3;--line:#344654;--accent:#82c8ee;--good:#73d7a1;--warn:#ffbe77;--bad:#ff91a3;--read:#62c6f5;--write:#ffba66}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 system-ui,sans-serif}header{position:sticky;top:0;z-index:5;background:var(--panel);border-bottom:1px solid var(--line);padding:12px 24px;display:flex;flex-wrap:wrap;align-items:center;gap:12px}h1{font-size:20px;margin:0}h2{font-size:17px;margin:0 0 12px}h3{font-size:14px;margin:8px 0}nav{display:flex;gap:8px;flex-wrap:wrap}nav a{color:var(--accent);text-decoration:none;padding:4px 8px}button,select,input{font:inherit;background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:6px;padding:6px 9px}button{cursor:pointer}button:focus-visible,a:focus-visible,input:focus-visible,select:focus-visible{outline:2px solid var(--accent);outline-offset:2px}main{max-width:1500px;margin:auto;padding:18px 24px 40px;display:grid;gap:14px}section{scroll-margin-top:120px}.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px;min-width:0}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}.two{display:grid;grid-template-columns:1.3fr 1fr;gap:14px}.value{font-size:25px;font-weight:650;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}.muted,small{color:var(--muted)}.good{color:var(--good)}.warn{color:var(--warn)}.bad{color:var(--bad)}.bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.push{margin-left:auto}.scroll{overflow:auto;max-height:480px}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}th,td{padding:7px 9px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}th{position:sticky;top:0;background:var(--panel);font-weight:600;color:var(--muted)}tr:last-child td{border-bottom:0}details summary{cursor:pointer;font-weight:600}pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px}canvas{width:100%;height:240px;display:block}.tag{border:1px solid var(--line);border-radius:20px;padding:2px 8px;display:inline-block}.alert{border-left:3px solid var(--warn);padding:5px 9px;margin:5px 0;background:var(--bg)}.countdown{font-size:30px;font-weight:650;color:var(--accent);font-variant-numeric:tabular-nums}.meter{height:6px;background:var(--line);border-radius:4px;overflow:hidden}.meter span{display:block;height:100%;background:var(--accent)}@media(max-width:800px){main{padding:12px}header{padding:10px}.two{grid-template-columns:1fr}section{scroll-margin-top:180px}th,td{padding:6px}}
</style></head><body>
<header><h1>ZFSDash <small id="hostname"></small></h1><nav><a href="#overview">Overview</a><a href="#storage">Storage</a><a href="#disks">Disks</a><a href="#snapshots">Snapshots</a><a href="#system">System</a><a href="#events">Events</a></nav><div class="bar push"><span id="stamp" class="muted" aria-live="polite">Connecting…</span><button id="refresh">Refresh</button><label>Refresh <select id="interval"><option value="0">Off</option><option value="1">1s</option><option value="2">2s</option><option value="5" selected>5s</option><option value="10">10s</option><option value="30">30s</option></select></label><button id="theme">Theme</button></div></header>
<main>
<section id="overview" class="grid"><div class="panel"><small>Pool health</small><div class="value" id="health">—</div><small id="healthDetail"></small></div><div class="panel"><small>Pool read / write</small><div class="value" id="throughput">—</div><small id="iops"></small></div><div class="panel"><small>ARC hit ratio</small><div class="value" id="arcHit">—</div><small id="arcSize"></small></div><div class="panel"><small>Next scheduled snapshot</small><div id="next" class="countdown">—</div><small id="nextDetail"></small></div></section>
<div class="panel"><div class="bar"><h2>Historical performance</h2><label>Source <select id="chartGroup"><option value="pool">Pool throughput</option><option value="dataset">Dataset throughput</option><option value="vdev">Vdev throughput</option><option value="disk">Disk throughput</option><option value="network">Network throughput</option><option value="capacity">Pool capacity</option><option value="dataset_capacity">Snapshot space</option><option value="arc">ARC size</option><option value="host">CPU and I/O wait</option></select></label><label>Entity <select id="chartId"></select></label><label>Range <select id="range"><option value="60">1 min</option><option value="300" selected>5 min</option><option value="900">15 min</option><option value="3600">1 hr</option><option value="86400">24 hr</option></select></label></div><canvas id="chart" role="img" aria-label="Historical metric chart"></canvas><div class="bar"><span style="color:var(--read)">■ <span id="legend1">Read</span></span><span style="color:var(--write)">■ <span id="legend2">Write</span></span><span id="chartSummary" class="muted"></span></div></div>
<section id="storage" class="two"><div class="panel"><h2>Pools and scan activity</h2><div id="pools"></div><div id="caps"></div></div><div class="panel"><h2>Pool and vdev I/O</h2><div id="poolIO" class="scroll"></div></div></section>
<div class="panel"><div class="bar"><h2>Dataset activity and capacity</h2><input id="datasetFilter" placeholder="Filter datasets" aria-label="Filter datasets"><label>Sort <select id="datasetSort"><option value="activity">Activity</option><option value="used">Used space</option><option value="snap">Snapshot space</option><option value="name">Name</option></select></label></div><div id="datasets" class="scroll"></div></div>
<section id="disks" class="panel"><h2>Physical disk performance and SMART</h2><div id="disksTable" class="scroll"></div><details><summary>Pool device topology and errors</summary><div id="topology" class="scroll"></div></details></section>
<section id="snapshots" class="panel"><h2>Snapshots and protection</h2><div id="snapshotSummary" class="grid"></div><h3>Periodic snapshot schedule</h3><div id="snapshotStatus" class="muted"></div><div id="tasks" class="scroll"></div><h3>Upcoming executions</h3><label>Window <select id="timelineRange"><option value="7200">Next 2 hours</option><option value="86400" selected>Next 24 hours</option><option value="604800">Next 7 days</option></select></label><div id="timeline" class="scroll"></div><details open><summary>Dataset protection coverage</summary><div id="coverage" class="scroll"></div></details><details open><summary>Snapshot inventory</summary><div class="bar"><input id="snapshotFilter" aria-label="Search snapshots" placeholder="Search snapshots"><label>Sort <select id="snapshotSort"><option value="creation">Newest</option><option value="used">Used space</option><option value="name">Name</option></select></label><button id="prevPage">Previous</button><button id="nextPage">Next</button><span id="page"></span></div><div id="inventory" class="scroll"></div></details></section>
<section id="system" class="two"><div class="panel"><h2>System resources and pressure</h2><div id="hostTable"></div></div><div class="panel"><h2>ARC statistics</h2><div id="arcTable"></div></div></section>
<div class="panel"><h2>Network interfaces</h2><div id="network" class="scroll"></div></div>
<section id="events" class="two"><div class="panel"><h2>Current warnings</h2><div id="alerts"></div></div><div class="panel"><h2>Event timeline</h2><div id="eventTable" class="scroll"></div></div></section>
<div class="panel"><details><summary>Advanced diagnostics and service status</summary><div id="advanced"></div></details><details><summary>Collector status and freshness</summary><div id="collectors"></div></details><details><summary>Raw ZFS status</summary><pre id="raw">Waiting for data</pre></details></div>
</main>
<script>
"use strict";
const $=id=>document.getElementById(id), el=(tag,text,cls)=>{const e=document.createElement(tag);if(text!==undefined)e.textContent=String(text);if(cls)e.className=cls;return e};
const fmt=(v,d=1)=>v===null||v===undefined||!Number.isFinite(Number(v))?"—":Number(v).toLocaleString(undefined,{maximumFractionDigits:d});
const mib=v=>v==null?"—":fmt(v/1048576)+" MiB/s", bytes=v=>v==null?"—":Math.abs(v)>=1099511627776?fmt(v/1099511627776,2)+" TiB":fmt(v/1073741824,2)+" GiB";
const pct=v=>v==null?"—":fmt(v)+"%", date=t=>t==null?"—":new Date(t*1000).toLocaleString(), age=t=>t==null?"—":duration(Math.max(0,clock()-t));
function duration(s){s=Math.max(0,Math.floor(s));let d=Math.floor(s/86400),h=Math.floor(s/3600)%24,m=Math.floor(s/60)%60;return(d?d+"d ":"")+[h,m,s%60].map(x=>String(x).padStart(2,"0")).join(":")}
let data={}, serverTime=0,sync=0,offset=0, busy=false,timer, page=0, invTotal=0, invSeq=0,chartSeq=0,chartBusy=false,history=[],snapshotSeq=0,events={}, protection={};
function clock(){return serverTime?(serverTime+(performance.now()-sync)/1000):Date.now()/1000}
function put(id,text){$(id).textContent=text}
function table(id,headers,rows,empty="No data available"){const div=$(id);div.replaceChildren();if(!rows.length){div.append(el("p",empty,"muted"));return}const t=el("table"),head=el("thead"),tr=el("tr");headers.forEach(h=>tr.append(el("th",h)));head.append(tr);t.append(head);const body=el("tbody");for(const row of rows){let tr=el("tr");for(const value of row){let td=el("td");if(value instanceof Node)td.append(value);else td.textContent=value==null?"—":String(value);tr.append(td)}body.append(tr)}t.append(body);div.append(t)}
function statusText(value){return el("span",value,["ONLINE","healthy","ok","observed"].includes(value)?"good":["FAILED","FAULTED","failed","critical"].includes(value)?"bad":"warn")}
function valid(name){let c=data.collectors?.[name];return c?.status==="ok"&&!c?.stale}
function freshness(name){let c=data.collectors?.[name];return !c?"waiting":valid(name)?"live":c.error||"stale"}
function sum(rows,key){let v=rows.map(r=>r[key]).filter(x=>x!=null);return v.length?v.reduce((a,b)=>a+b,0):null}
async function json(url){let r=await fetch(url,{cache:"no-store",signal:AbortSignal.timeout(8000)});if(!r.ok)throw Error("HTTP "+r.status);return r.json()}
function render(){
 put("hostname",data.hostname||""); const pools=data.status?.pools||[],pi=data.pool_io||[],ar=data.arc||{},host=data.host||{};
 put("health",!valid("status")?"Unknown":pools.length?(pools.every(p=>p.health==="ONLINE")?"Online":"Attention"):"No pools");
 $("health").className="value "+(valid("status")&&pools.length&&pools.every(p=>p.health==="ONLINE")?"good":"warn");
 put("healthDetail",pools.length+" pools · "+freshness("status"));
 let totals=pi.filter(r=>r.is_pool);put("throughput",valid("pool_io")?mib(sum(totals,"read_bytes"))+" / "+mib(sum(totals,"write_bytes")):"Unavailable");
 put("iops",valid("pool_io")?fmt(sum(totals,"read_ops"))+" read / "+fmt(sum(totals,"write_ops"))+" write IOPS":freshness("pool_io"));
 put("arcHit",valid("arc")?pct(ar.hit_pct):"Unavailable");put("arcSize",bytes(ar.size)+" / "+bytes(ar.c_max)+" · "+freshness("arc"));
 $("pools").replaceChildren();for(const p of pools){let d=el("div");d.append(el("h3",p.name+" · "+p.health));let s=p.scan;d.append(el("p",s?s.text:"No scan information","muted"));if(s?.percent!=null){let m=el("div",undefined,"meter"),b=el("span");b.style.width=Math.max(0,Math.min(100,s.percent))+"%";m.append(b);d.append(m)}for(let k of ["last_scrub","last_resilver"])if(p[k]&&p[k]!==s)d.append(el("small",k.replace("_"," ")+": "+p[k].text));$("pools").append(d)}
 table("caps",["Pool","Allocated","Free","Capacity","Fragmentation"],(data.capacity||[]).map(p=>[p.name,bytes(p.alloc),bytes(p.free),pct(p.cap),pct(p.frag)]),freshness("capacity"));
 table("poolIO",["Pool / vdev","Read","Write","R IOPS","W IOPS","Read wait","Write wait"],pi.map(r=>[(r.is_pool?"":r.pool+" / ")+r.name,mib(r.read_bytes),mib(r.write_bytes),fmt(r.read_ops),fmt(r.write_ops),r.total_wait_read_ns==null?"—":fmt(r.total_wait_read_ns/1e6)+" ms",r.total_wait_write_ns==null?"—":fmt(r.total_wait_write_ns/1e6)+" ms"]),freshness("pool_io"));
 renderDatasets(); let smart=new Map((data.smart||[]).map(x=>[x.name,x]));
 table("disksTable",["Disk","Read","Write","R IOPS","W IOPS","Read ms","Write ms","Queue","Busy","SMART","Temp","Power-on hours","Reallocated","Pending","Uncorrectable","CRC","Media errors","NVMe wear","Spare","Unsafe shutdowns","Self-test","Serial"],(data.disk_io||[]).map(r=>{let a=smart.get(r.name)||{};return[r.name,mib(r.read_bytes),mib(r.write_bytes),fmt(r.read_ops),fmt(r.write_ops),fmt(r.read_latency_ms),fmt(r.write_latency_ms),fmt(r.queue_depth),pct(r.busy_pct),statusText(a.status||"unknown"),a.temperature==null?"—":a.temperature+" °C",a.power_on_hours,a.reallocated,a.pending,a.uncorrectable,a.crc,a.media_errors,a.wear,a.spare,a.unsafe_shutdowns,a.self_test,a.serial||r.serial]}),freshness("disk_io"));
 table("topology",["Pool","Device","Physical disk","Parent","Class","State","Read errors","Write errors","Checksum"],pools.flatMap(p=>p.devices.map(d=>[p.name,d.name,d.physical_disk,d.parent,d.section,statusText(d.state),d.read,d.write,d.checksum])));
 table("hostTable",["Metric","Value"],Object.entries(host).map(([k,v])=>[k,k.includes("pct")||k.startsWith("psi")?pct(v):k.startsWith("memory")||k.startsWith("swap")?bytes(v):fmt(v)]),freshness("host"));
 table("arcTable",["Metric","Value"],Object.entries(ar).map(([k,v])=>[k,k.includes("pct")?pct(v):["size","c","c_max","compressed_size","uncompressed_size","l2_size","l2_asize"].includes(k)?bytes(v):fmt(v)]),freshness("arc"));
 table("network",["Interface","Receive","Transmit","RX errors/s","TX errors/s","RX drops/s","TX drops/s"],(data.network||[]).map(r=>[r.name,r.rx_bytes==null?"—":fmt(r.rx_bytes*8/1e6)+" Mbps",r.tx_bytes==null?"—":fmt(r.tx_bytes*8/1e6)+" Mbps",fmt(r.rx_errors),fmt(r.tx_errors),fmt(r.rx_drop),fmt(r.tx_drop)]),freshness("network"));
 table("collectors",["Source","State","Last successful sample","Detail"],Object.entries(data.collectors||{}).map(([k,v])=>[k,statusText(v.stale?"stale":v.status),date(v.last_success),v.error||""]));
 put("raw",data.status?.output||"Unavailable");$("advanced").replaceChildren();for(let [k,v] of Object.entries(data.advanced||{})){$("advanced").append(el("h3",k),el("pre",typeof v==="string"?v:JSON.stringify(v,null,2)))}
 protection=data.protection||{};renderProtection();refreshChartEntities();
 for(const [id,names] of [["pools",["status"]],["poolIO",["pool_io"]],["caps",["capacity"]],["datasets",["dataset_io","datasets"]],["disksTable",["disk_io","smart"]],["hostTable",["host"]],["arcTable",["arc"]],["network",["network"]]]){let stale=names.filter(n=>!valid(n));if(stale.length)$(id).prepend(el("p","Not live: "+stale.map(n=>n+" ("+freshness(n)+")").join("; "),"warn"))}

}
function renderDatasets(){let io=new Map((data.dataset_io||[]).map(r=>[r.name,r])), cap=new Map((data.datasets||[]).map(r=>[r.name,r]));let names=[...new Set([...io.keys(),...cap.keys()])].filter(n=>n.toLowerCase().includes($("datasetFilter").value.toLowerCase()));let key=$("datasetSort").value;names.sort((a,b)=>key==="name"?a.localeCompare(b):key==="activity"?((io.get(b)?.read_bytes||0)+(io.get(b)?.write_bytes||0))-((io.get(a)?.read_bytes||0)+(io.get(a)?.write_bytes||0)):(cap.get(b)?.[key==="snap"?"usedbysnapshots":"used"]||0)-(cap.get(a)?.[key==="snap"?"usedbysnapshots":"used"]||0));table("datasets",["Dataset","Type","Read","Write","Read IOPS","Write IOPS","Used","Available","Snapshots","Compression"],names.map(n=>{let a=io.get(n)||{},b=cap.get(n)||{};return[n,b.type,mib(a.read_bytes),mib(a.write_bytes),fmt(a.read_ops),fmt(a.write_ops),bytes(b.used),bytes(b.avail),bytes(b.usedbysnapshots),b.compressratio]}),freshness("dataset_io"))}
function hostDate(ts){if(ts==null)return "—";try{return new Date(ts*1000).toLocaleString(undefined,{timeZone:protection.timezone,timeZoneName:"short"})}catch{return date(ts)+" (browser time)"}}
function countdownNode(ts){if(ts==null)return el("span","—");let n=el("span",duration(ts-clock()),"count");n.dataset.ts=ts;return n}
function renderProtection(){
 let tasks=protection.tasks||[],coverage=protection.coverage||[];
 put("snapshotStatus",protection.stale_sources?.length?"Stale or unavailable: "+protection.stale_sources.join(", "):"Predicted using host timezone: "+(protection.timezone||"unknown")+"; execution is not guaranteed.");
 let next=tasks.filter(t=>t.enabled&&t.next_ts!=null).sort((a,b)=>a.next_ts-b.next_ts)[0];
 $("next").replaceChildren(next?countdownNode(next.next_ts):el("span","—"));
 put("nextDetail",next?next.dataset+" · "+hostDate(next.next_ts)+(protection.stale_sources?.length?" · stale":""):"No known scheduled execution");
 $("snapshotSummary").replaceChildren();for(let [label,value] of [["Snapshots",valid("snapshots")?protection.snapshot_count:null],["Created in 24h",valid("snapshots")?protection.created_24h:null],["Enabled tasks",valid("tasks")?tasks.filter(t=>t.enabled).length:null],["Potential retention candidates",protection.retention_count]]){let b=el("div","", "panel");b.append(el("small",label),el("div",fmt(value,0),"value"));$("snapshotSummary").append(b)}
 table("tasks",["Dataset / task","State","Schedule (cron)","Window","Retention","Recursive / coverage","Exclusions","Naming","Allow empty","Last observed","Next scheduled","Countdown"],tasks.map(t=>[t.dataset+" / "+t.id,t.enabled?(t.state?.state||"enabled"):"disabled",t.schedule?t.summary+" ("+[t.schedule.minute,t.schedule.hour,t.schedule.dom,t.schedule.month,t.schedule.dow].join(" ")+")":"—",t.schedule?((t.schedule.begin||"00:00")+"–"+(t.schedule.end||"23:59")):"—",t.lifetime_value+" "+t.lifetime_unit,t.recursive?"Yes · "+t.coverage_count:"No",(t.exclude||[]).join(", "),t.naming_schema,t.allow_empty==null?"—":t.allow_empty?"Yes":"No",date(t.last_snapshot?.creation),t.schedule_error||hostDate(t.next_ts),countdownNode(t.next_ts)]),"No task data");
 renderTimeline();table("coverage",["Dataset","Count","Newest","Oldest","Snapshot space","Tasks","Coverage"],coverage.map(r=>[r.name,r.count,date(r.newest),date(r.oldest),bytes(r.usedbysnapshots),r.task_ids.join(", "),statusText(r.status)]));
}
function renderTimeline(){let rows=(protection.timeline||[]).filter(r=>r.ts>=clock()&&r.ts<=clock()+Number($("timelineRange").value)),group=new Map();for(let r of rows){if(!group.has(r.ts))group.set(r.ts,[]);group.get(r.ts).push(r.dataset+" (#"+r.task_id+")")}table("timeline",["Scheduled time","Countdown","Tasks"],[...group].slice(0,500).map(([ts,n])=>[hostDate(ts),countdownNode(ts),n.join(", ")]), "No upcoming occurrences in range");if(protection.timeline_truncated||group.size>500)$("timeline").append(el("small","Timeline limited; additional occurrences may exist.","muted"))}
function tick(){document.querySelectorAll(".count").forEach(n=>{let remaining=Number(n.dataset.ts)-clock();n.textContent=remaining<=0?"Due / awaiting refresh":duration(remaining)})}
async function loadInventory(){const seq=++invSeq;try{let r=await json("/api/snapshots?limit=100&offset="+page*100+"&q="+encodeURIComponent($("snapshotFilter").value)+"&sort="+$("snapshotSort").value);if(seq!==invSeq)return;invTotal=r.total;put("page",(r.total?Math.min(page*100+1,r.total):0)+"–"+Math.min((page+1)*100,r.total)+" of "+r.total);table("inventory",["Snapshot","Created","Age","Used","Referenced","Written","Holds","Deferred","Clones"],r.rows.map(s=>[s.name,date(s.creation),age(s.creation),bytes(s.used),bytes(s.refer),bytes(s.written),s.userrefs,s.defer_destroy,s.clones]),r.collector?.error||"No snapshots")}catch(e){if(seq===invSeq)put("inventory","Unavailable: "+e.message)}}
function refreshChartEntities(){let group=$("chartGroup").value,old=$("chartId").value,items=group==="pool"?(data.pool_io||[]).filter(x=>x.is_pool).map(x=>[x.name,x.name]):group==="vdev"?(data.pool_io||[]).filter(x=>!x.is_pool).map(x=>[x.pool+"/"+x.name,x.pool+"/"+x.name]):group==="dataset"?(data.dataset_io||[]).map(x=>[x.name,x.name]):group==="dataset_capacity"?(data.datasets||[]).map(x=>[x.name,x.name]):group==="capacity"?(data.capacity||[]).map(x=>[x.name,x.name]):group==="disk"?(data.disk_io||[]).map(x=>[x.id,x.name]):group==="network"?(data.network||[]).map(x=>[x.name,x.name]):[["host","Host"]];$("chartId").replaceChildren(...items.map(([id,label])=>{let o=el("option",label);o.value=id;return o}));if(items.some(x=>x[0]===old))$("chartId").value=old}
async function loadChart(){if(chartBusy)return;let seq=++chartSeq;chartBusy=true;let group=$("chartGroup").value,id=$("chartId").value,range=$("range").value;try{if(!id){history=[];draw();return}let r=await json("/api/history?group="+encodeURIComponent(group)+"&id="+encodeURIComponent(id)+"&seconds="+range);if(seq!==chartSeq||group!==$("chartGroup").value||id!==$("chartId").value||range!==$("range").value)return;history=r.samples;draw()}catch(e){put("chartSummary","History unavailable: "+e.message)}finally{chartBusy=false}}
function draw(){let c=$("chart"),w=c.clientWidth,h=240,dpr=window.devicePixelRatio||1;c.width=w*dpr;c.height=h*dpr;let ctx=c.getContext("2d");ctx.scale(dpr,dpr);let g=$("chartGroup").value,keys=g==="host"?["cpu_pct","iowait_pct"]:g==="capacity"?["alloc","free"]:g==="dataset_capacity"?["usedbysnapshots","used"]:g==="arc"?["size","c"]:g==="network"?["rx_bytes","tx_bytes"]:["read_bytes","write_bytes"];let scale=g==="host"?1: ["capacity","dataset_capacity","arc"].includes(g)?1073741824:1048576;let unit=g==="host"?"%":scale===1073741824?" GiB":" MiB/s";put("legend1",keys[0]);put("legend2",keys[1]);let css=getComputedStyle(document.documentElement),muted=css.getPropertyValue("--muted"),line=css.getPropertyValue("--line");const end=clock(),range=Number($("range").value),start=end-range;const rows=history.filter(r=>r.ts>=start);let ymax=Math.max(1,...rows.flatMap(r=>keys.map(k=>(r.values[k]||0)/scale)))*1.1;const x=t=>55+(t-start)/range*(w-70),y=v=>h-25-v/scale/ymax*(h-45);ctx.font="11px system-ui";ctx.fillStyle=muted;ctx.strokeStyle=line;for(let i=0;i<=4;i++){let yy=20+(h-45)*i/4;ctx.beginPath();ctx.moveTo(55,yy);ctx.lineTo(w-15,yy);ctx.stroke();ctx.fillText(fmt(ymax*(4-i)/4,1),3,yy+4)}ctx.fillText(unit,3,12);ctx.fillText(new Date(start*1000).toLocaleTimeString(),55,h-7);ctx.fillText("Now",w-43,h-7);let deltas=rows.slice(1).map((r,i)=>r.ts-rows[i].ts).sort((a,b)=>a-b),gap=Math.max(3,(deltas[Math.floor(deltas.length/2)]||1)*3);keys.forEach((k,i)=>{ctx.strokeStyle=css.getPropertyValue(i?"--write":"--read");ctx.lineWidth=2;ctx.beginPath();let last=null;for(let r of rows){let v=r.values[k];if(v==null){last=null;continue}if(last!=null&&r.ts-last<=gap)ctx.lineTo(x(r.ts),y(v));else ctx.moveTo(x(r.ts),y(v));last=r.ts}ctx.stroke()});put("chartSummary",rows.length?rows.length+" samples · "+unit:"No valid samples in range");c.setAttribute("aria-label",keys.join(" and ")+" history, "+rows.length+" samples, units "+unit)}
async function refresh(){if(busy)return;busy=true;try{data=await json("/api/metrics");serverTime=data.server_ts;sync=performance.now();put("stamp","Updated "+date(serverTime));render();const e=await json("/api/events");table("eventTable",["Time","Source","Event"],e.events.slice(-100).reverse().map(x=>[date(x.ts),x.source,x.message]),"No observed events");$("alerts").replaceChildren(...(e.alerts.length?e.alerts.map(x=>el("div",x.severity.toUpperCase()+" · "+x.message,"alert")):[el("p","No current warnings","good")]));await Promise.all([loadChart(),loadInventory()])}catch(e){put("stamp","Connection error · "+e.message+" (last displayed data may be stale)")}finally{busy=false}}
function setTimer(){clearInterval(timer);let v=Number($("interval").value);if(v)timer=setInterval(refresh,v*1000)}
let theme;try{theme=localStorage.getItem("zfsdash-theme")}catch{};document.documentElement.dataset.theme=theme||(matchMedia("(prefers-color-scheme: dark)").matches?"dark":"light");$("theme").onclick=()=>{let t=document.documentElement.dataset.theme==="dark"?"light":"dark";document.documentElement.dataset.theme=t;try{localStorage.setItem("zfsdash-theme",t)}catch{}draw()};$("refresh").onclick=refresh;$("interval").onchange=()=>{setTimer();refresh()};$("datasetFilter").oninput=renderDatasets;$("datasetSort").onchange=renderDatasets;$("timelineRange").onchange=renderTimeline;$("snapshotFilter").oninput=()=>{page=0;loadInventory()};$("snapshotSort").onchange=()=>{page=0;loadInventory()};$("prevPage").onclick=()=>{page=Math.max(0,page-1);loadInventory()};$("nextPage").onclick=()=>{if((page+1)*100<invTotal)page++;loadInventory()};$("chartGroup").onchange=()=>{refreshChartEntities();history=[];draw();loadChart()};$("chartId").onchange=()=>{history=[];draw();loadChart()};$("range").onchange=loadChart;window.addEventListener("resize",draw);setInterval(tick,1000);setTimer();refresh();
</script></body></html>"""


def config(args):
    cfg=DEFAULTS.copy()
    if args.config:
        try: import tomllib
        except ImportError: raise SystemExit("TOML requires Python 3.11+")
        with open(args.config,"rb") as f: loaded=tomllib.load(f)
        unknown=set(loaded)-set(cfg)
        if unknown: raise SystemExit("Unknown configuration: "+", ".join(sorted(unknown)))
        cfg.update(loaded)
    if args.host is not None: cfg["host"]=args.host
    if args.port is not None: cfg["port"]=args.port
    for k,v in DEFAULTS.items():
        if type(cfg[k]) is not type(v): raise SystemExit(f"Invalid type for {k}")
        if isinstance(v,int) and v>0 and cfg[k]<=0: raise SystemExit(f"{k} must be positive")
    if cfg["port"]>65535: raise SystemExit("Invalid port")
    if not 1<=cfg["capacity_warn"]<cfg["capacity_critical"]<=100: raise SystemExit("Invalid capacity thresholds")
    return cfg


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config"); parser.add_argument("--host"); parser.add_argument("--port",type=int)
    parser.add_argument("--check",action="store_true"); parser.add_argument("--version",action="version",version=VERSION)
    args=parser.parse_args(); cfg=config(args)
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
    if args.check:
        print(json.dumps({"version":VERSION,"commands":{k:executable(k) for k in ("zpool","zfs","midclt","smartctl")},
            "zfs_kstats":ROOT.exists(),"diskstats":Path("/proc/diskstats").exists(),
            "timezone":str(timezone_for(cfg)),"bind":cfg["host"],"port":cfg["port"]},indent=2)); return
    if cfg["host"] not in ("127.0.0.1","localhost","::1"): LOG.warning("Non-loopback bind: require trusted management network or authenticated reverse proxy. Built-in authentication is not provided.")
    s=Store(cfg); collectors=Collectors(s); server=Server((cfg["host"],cfg["port"]),s)
    collectors.start(); collectors.periodic("protection",max(5,min(30,cfg["inventory_interval"])),lambda:protection_view(s))
    def stop(*_): threading.Thread(target=server.shutdown,daemon=True).start()
    signal.signal(signal.SIGTERM,stop); signal.signal(signal.SIGINT,stop)
    LOG.info("ZFSDash %s listening at http://%s:%s",VERSION,cfg["host"],cfg["port"])
    try: server.serve_forever()
    finally: server.server_close(); collectors.close()


if __name__=="__main__": main()
