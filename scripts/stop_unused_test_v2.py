"""Retire only the unused V2 TEST containers, preserving all volumes."""
import json
import subprocess


def docker(*args):
    return subprocess.check_output(["docker",*args],text=True).strip()


names=("psadmin-v2-test-web-1","psadmin-v2-test-db-1")
items=json.loads(docker("inspect",*names))
for name,item in zip(names,items):
    labels=item["Config"].get("Labels") or {}
    expected="test-web" if name.endswith("web-1") else "test-db"
    if labels.get("com.docker.compose.project")!="psadmin-v2" or labels.get("com.docker.compose.service")!=expected:
        raise SystemExit("Unexpected V2 project or service; nothing stopped.")
    if any(item["HostConfig"].get("PortBindings",{}).values()):
        raise SystemExit("V2 has published ports; nothing stopped.")
    if item["HostConfig"].get("RestartPolicy",{}).get("Name") not in ("unless-stopped","no",""):
        raise SystemExit("Unexpected restart policy; nothing stopped.")
# The live proxy must serve only the known current domains and upstreams.
cfg=json.loads(docker("exec","psadmin-caddy-1","wget","-qO-","http://127.0.0.1:2019/config/"))
servers=cfg.get("apps",{}).get("http",{}).get("servers",{})
hosts=set();upstreams=set()
def walk(value):
    if isinstance(value,dict):
        if "host" in value and isinstance(value["host"],list):
            hosts.update(value["host"])
        if value.get("handler")=="reverse_proxy":
            if value.get("dynamic_upstreams"):
                raise SystemExit("Dynamic proxy configuration; nothing stopped.")
            upstreams.update(x.get("dial") for x in value.get("upstreams",[]))
        for v in value.values():walk(v)
    elif isinstance(value,list):
        for v in value:walk(v)
walk(servers)
if hosts-{"admin.psodin.ru","test.admin.psodin.ru"} or upstreams!={"web:8000","test-web:8000"} or not {"admin.psodin.ru","test.admin.psodin.ru"}<=hosts:
    raise SystemExit("Unexpected live proxy routing; nothing stopped.")
for name in ("psadmin-web-1","psadmin-test-test-web-1","psadmin-test-test-db-1"):
    item=json.loads(docker("inspect",name))[0]
    if not item["State"]["Running"] or item["State"].get("Health",{}).get("Status")!="healthy":
        raise SystemExit("Current PROD or TEST is not healthy; nothing stopped.")
# Do not stop a database connected to another application network.
for network in items[1]["NetworkSettings"]["Networks"]:
    peers={v["Name"] for v in json.loads(docker("network","inspect",network))[0].get("Containers",{}).values()}
    if peers-set(names):
        raise SystemExit("V2 database network has another consumer; nothing stopped.")
for name,item in zip(names,items):
    if item["State"]["Running"]:
        docker("stop",name)
    print(name,"stopped; data and volumes retained")
for name in ("psadmin-web-1","psadmin-test-test-web-1","psadmin-test-test-db-1"):
    item=json.loads(docker("inspect",name))[0]
    assert item["State"]["Running"] and item["State"].get("Health",{}).get("Status")=="healthy"
print("Current PROD and TEST remain healthy.")
