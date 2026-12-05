"""Shared live resource measurement and adaptive concurrency (provider-neutral)."""
from pathlib import Path
import ctypes,gc,math,os,resource,shutil,tempfile,threading
from django.db import connections

# A single XML tree at a time keeps decompression/parser peaks isolated even
# when many network requests are in flight. Archives are streamed to disk.
PARSE_LOCK=threading.Lock()
# Linux/glibc: free completely unused heap pages after archive processing.
# gc.collect alone frees Python objects, but does not guarantee that RSS drops.
try:
    _malloc_trim=ctypes.CDLL(None).malloc_trim
    _malloc_trim.argtypes=[ctypes.c_size_t]
    _malloc_trim.restype=ctypes.c_int
except (AttributeError,OSError):
    _malloc_trim=None

def release_memory(close_connections=None,collect=None,trim=None):
    # Called outside the archive/parser frame and outside DB transactions.
    # No parsed record, raw XML, ZIP or cursor is deliberately retained.
    (close_connections or connections.close_all)()
    with PARSE_LOCK:
        (collect or gc.collect)()
        callback=trim if trim is not None else _malloc_trim
        if callback is not None:callback(0)


def read_int(path):
    try:
        return int(Path(path).read_text().strip())
    except (OSError,ValueError):
        return None

def host_available():
    try:
        return int(next(line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines() if line.startswith("MemAvailable:")))*1024
    except (OSError,ValueError,StopIteration):
        return None

def resources():
    used=read_int("/sys/fs/cgroup/memory.current")
    limit=read_int("/sys/fs/cgroup/memory.max")
    if used is None:
        used=read_int("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    if limit is None:
        limit=read_int("/sys/fs/cgroup/memory/memory.limit_in_bytes")
    headroom=[x for x in (host_available(),limit-used if limit is not None and used is not None else None) if x is not None]
    # Current resident memory rather than the process lifetime peak.
    try:
        rss=int(Path("/proc/self/statm").read_text().split()[1])*os.sysconf("SC_PAGE_SIZE")
    except (OSError,ValueError,IndexError):
        rss=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*1024
    try:
        cpu_busy=os.getloadavg()[0]>=len(os.sched_getaffinity(0))
    except (OSError,AttributeError):
        cpu_busy=False
    return {"memory_used":used or rss,"headroom":min(headroom) if headroom else None,
            "rss_mb":round(rss/1024**2,1),"cpu_busy":cpu_busy,
            "disk_free":shutil.disk_usage(tempfile.gettempdir()).free}

def database_capacity():
    # The server's actual PostgreSQL connection capacity, not an arbitrary
    # worker count. Reserved PostgreSQL connections are excluded.
    with connections["default"].cursor() as c:
        c.execute("SELECT current_setting('max_connections')::int, current_setting('superuser_reserved_connections')::int, "
                  "(SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend')")
        maximum,reserved,used=c.fetchone()
    return max(0,maximum-reserved-used)

class Adaptive:
    """Estimate quota-compatible concurrency from the whole observed mix.
    Fast empty responses must not reset the concurrency of slow archive tasks.
    Resource and provider pressure, not one successful sample, drives decreases.
    """
    def __init__(self, ceiling, policy, measure=None):
        self.policy=policy
        self.measure=measure or resources
        self.target=1
        self.ceiling=max(1,ceiling)
        self.memory_per_task=os.sysconf("SC_PAGE_SIZE")
        self.baseline=self.measure()["memory_used"]
        self.last_peak=self.baseline
        self.samples=0
        self.elapsed=0.0
        self.calls=0

    def sample(self,active,pressure):
        used=pressure["memory_used"]
        self.last_peak=max(self.last_peak,used)
        if active:
            self.memory_per_task=max(self.memory_per_task,math.ceil(max(0,used-self.baseline)/active))
        else:
            self.baseline=used
            self.memory_per_task=max(os.sysconf("SC_PAGE_SIZE"),math.ceil(self.memory_per_task/2))

    def adjust(self,result,active,pressure):
        self.sample(active,pressure)
        error=result.get("error","")
        headroom=pressure["headroom"]
        if not error and result.get("requests",0):
            self.samples+=1
            self.elapsed+=result.get("elapsed",0)
            self.calls+=result["requests"]
        # A too-recent EIS period (30) is a scheduling issue, not load pressure.
        # Quota or access blocks and explicit resource failures reduce parallelism.
        severe=error in self.policy.pressure_errors or error in ("insufficient temporary disk","insufficient memory for XML")
        if severe or pressure["cpu_busy"] or (headroom is not None and headroom<=self.memory_per_task):
            self.target=max(1,self.target//2)
        elif not error:
            rate=self.policy.rate
            desired=1 if self.policy.serial_until_verified or rate is None else max(1,math.ceil(rate*self.elapsed/max(1,self.calls)))
            capacity=self.ceiling if headroom is None else active+int(headroom//self.memory_per_task)
            # Grow toward measured demand. Do not collapse after an empty reply:
            # excess requests are already serialized by the rolling quota ledger.
            self.target=max(1,min(max(self.target,min(self.target+1,desired)),capacity,self.ceiling))
        return self.target

    def allowed(self,active,pressure=None,db_slots=None):
        r=pressure or self.measure()
        self.sample(active,r)
        if r["cpu_busy"] or r.get("disk_free",0)<=0:
            return False
        if r["headroom"] is None or r["headroom"]<=self.memory_per_task:
            return False
        slots=database_capacity() if db_slots is None else db_slots
        return active<self.target and active<slots


