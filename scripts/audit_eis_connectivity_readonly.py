"""DNS, TCP and verified TLS only; no HTTP request, token or provider quota."""
import json, socket, ssl, time, sys
from concurrent.futures import ThreadPoolExecutor
from urllib.request import getproxies, proxy_bypass

def check(host):
    started=time.monotonic()
    result={"host":host,"proxy_configured":bool(getproxies().get("https")),"proxy_bypass":proxy_bypass(host)}
    stage="dns"
    try:
        result["addresses"]=sorted({a[4][0] for a in socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)})
        stage="tcp"
        with socket.create_connection((host,443),timeout=5) as conn:
            result["peer"]=conn.getpeername()[0]
            stage="tls"
            with ssl.create_default_context().wrap_socket(conn,server_hostname=host) as secure:
                result["tls"]=secure.version()
        result["ok"]=True
    except Exception as exc:
        result.update(ok=False,stage=stage,error=type(exc).__name__,errno=getattr(exc,"errno",None),reason=str(exc)[:240])
    result["elapsed"]=round(time.monotonic()-started,3)
    return result

with ThreadPoolExecutor(max_workers=2) as pool:
    for data in pool.map(check,["int.zakupki.gov.ru","zakupki.gov.ru"]):
        print("CONNECTIVITY",json.dumps(data,ensure_ascii=False),flush=True)
