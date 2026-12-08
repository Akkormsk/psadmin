"""Explicit TEST release activation. Secret arrives only through SSH stdin.

Keep native profile outside release directories. Fail closed on memory,
ambiguous owner, invalid key, missing image or failed health. No inference.
"""
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

ROOT = Path("/home/deploy")
APP = ROOT / "psadmin-test"
PROFILE = ROOT / "psadmin-test-hermes-profile"
ENV = ROOT / "psadmin-test.env"
WEB = "psadmin-test-test-web-1"
AGENT = "psadmin-test-hermes"
IMAGE = "nousresearch/hermes-agent@sha256:0baca7f8fc79c3cac0b06d3537e8d2e98b5ee1283f2d7d73a763d42cabfa579b"
MODEL = "anthropic/claude-haiku-5-5"
MEMORY = 448
RESERVE = 256
os.umask(0o077)


def command(args, *, data=None, timeout=60):
    result = subprocess.run(args, input=data, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError("Command failed: " + args[0] + " " + args[1])
    return result.stdout.strip()


def compose(*args):
    return command(["docker", "compose", "-f", str(APP / "deploy/vds/compose.test.yml"),
                    *args], timeout=180)


def write_private(path, value):
    temp = path.with_name(path.name + ".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(value)
    temp.replace(path)
    path.chmod(0o600)


def set_env(values):
    lines = [line for line in ENV.read_text().splitlines()
             if not line.startswith("PSADMIN_HERMES_")]
    lines.extend(k + "=" + json.dumps(str(v)) for k, v in values.items())
    write_private(ENV, "\n".join(lines) + "\n")


def available_mib():
    return int(re.search(r"^MemAvailable:\s+(\d+) kB", Path("/proc/meminfo").read_text(),
                         re.M).group(1)) // 1024


def exec_web(code):
    return command(["docker", "exec", "-i", WEB, "python", "-"], data=code)


def health():
    return exec_web("""import json,urllib.request as u
with u.urlopen('http://127.0.0.1:8642/health', timeout=3) as r:
    print(json.load(r)['status'])
""")


def main():
    if os.getuid() == 0 or Path.cwd() != APP / "deploy/vds":
        raise RuntimeError("Run only as deploy in TEST release")
    gateway_key = sys.stdin.read().strip()
    if not gateway_key or len(gateway_key) > 512 or any(c in gateway_key for c in "\r\n\0"):
        raise RuntimeError("Dedicated Timeweb pilot key missing")
    wanted = sys.argv[1] if len(sys.argv) > 1 else ""
    # No production access. Resolve unique active TEST superuser, or explicit ID.
    owner_code = """import os,json
os.environ.setdefault('DJANGO_SETTINGS_MODULE','mysite.settings')
import django; django.setup()
from django.contrib.auth import get_user_model
from django.conf import settings
assert os.environ.get('PSADMIN_MANUAL_SYNC_UI') == '1'
assert settings.DATABASES['default']['HOST'] == 'test-db'
print(json.dumps(list(get_user_model().objects.filter(is_active=True,is_superuser=True).values_list('pk',flat=True))))
"""
    ids = json.loads(exec_web(owner_code).splitlines()[-1])
    if wanted:
        if not wanted.isdecimal() or int(wanted) not in ids:
            raise RuntimeError("Configured TEST owner unavailable")
        owner = int(wanted)
    elif len(ids) == 1:
        owner = ids[0]
    else:
        raise RuntimeError("TEST has multiple/no active superusers; explicit pilot owner required")
    print("TEST owner verified; no credentials printed", flush=True)
    if available_mib() < MEMORY + RESERVE:
        raise RuntimeError("Insufficient VDS RAM: %s MiB available, need %s" %
                           (available_mib(), MEMORY + RESERVE))
    command(["docker", "image", "inspect", IMAGE, "--format", "{{.Id}}"])
    PROFILE.mkdir(mode=0o700, exist_ok=True)
    PROFILE.chmod(0o700)
    identity_file = PROFILE / "psadmin-profile.json"
    if identity_file.exists():
        identity = json.loads(identity_file.read_text())
        if identity["owner"] != owner:
            raise RuntimeError("Persistent profile belongs to another owner")
    else:
        identity = {"owner": owner, "profile": secrets.token_hex(16),
                    "api_key": secrets.token_urlsafe(48), "mcp_key": secrets.token_urlsafe(48)}
        write_private(identity_file, json.dumps(identity))
    config = {
        # Timeweb documents Claude cache_control on the OpenAI chat wire.
        # Use Hermes' canonical per-route/per-model capability, not a custom proxy.
        "model": {"provider": "custom:timeweb-test", "default": MODEL,
                  "api_mode": "chat_completions"},
        "providers": {"timeweb-test": {"api": "https://api.timeweb.ai/v1",
            "api_key": gateway_key, "default_model": MODEL, "transport": "openai_chat",
            "models": {MODEL: {"prompt_caching": True}}}},
        "agent": {"max_turns": 12, "api_max_retries": 0, "auto_recovery_cycles": 0,
                  "reasoning_effort": "medium"},
        "mcp_servers": {"psadmin": {"url": "http://127.0.0.1:8000/_hermes/mcp",
            "headers": {"Authorization": "Bearer " + identity["mcp_key"]},
            "supports_parallel_tool_calls": False, "timeout": 15, "connect_timeout": 10,
            "tools": {"prompts": False, "resources": False}}},
        "platform_toolsets": {"api_server": ["mcp-psadmin", "memory", "skills"]},
        # This dedicated business profile does not use arbitrary project skills.
        # Native memory and agent-created/edited skills remain available.
        "skills": {"project_discovery": False},
        # Let the pinned native agent manage context, deferral and caching
        # using its defaults. No workload-derived limits without evidence.
        # 388 proved that hiding the manifest caused three searches and a describe
        # before the first READ. Use the native adaptive short listing again.
        "tools": {"connectors": {"enabled": False},
                  "tool_search": {"listing": "auto"}},
        "plugins": {"enabled": ["psadmin-observer"]},
        "telemetry": {"shared_metrics": {"enabled": False, "send": False}},
        "fallback_providers": [],
        "auxiliary": {"transient_retries": 0, "free_only": True,
                      "title_generation": {"enabled": False, "model_upgrade_enabled": False},
                      # 388 launched an unsolicited background model review after the answer.
                      # Keep explicit skills and memory, not automatic paid reviews.
                      "background_review": {"enabled": False}},
        "gateway": {"api_server": {"max_concurrent_runs": 1}},
    }
    # The repository-owned extension uses the official Hermes lifecycle API.
    # No plugin installation from the network, external collector or AI analysis.
    source = APP / "deploy/vds/hermes_observer"
    destination = PROFILE / "plugins" / "psadmin-observer"
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ("plugin.yaml", "__init__.py"):
        content = (source / name).read_text()
        if name.endswith(".py"):
            compile(content, name, "exec")
        write_private(destination / name, content)
    write_private(PROFILE / "config.yaml", json.dumps(config))
    # SOUL.md is the native primary identity, not an extra system message or agent.
    # Keep the original profile identity recoverable, outside prompt discovery.
    soul = PROFILE / "SOUL.md"
    original_soul = PROFILE / ".psadmin-before-specialization-soul"
    if soul.is_file() and not original_soul.exists():
        write_private(original_soul, soul.read_text())
    write_private(soul, (APP / "deploy/vds/hermes_profile/SOUL.md").read_text())
    env = {"PSADMIN_HERMES_CHAT_ENABLED": 1, "PSADMIN_HERMES_ENVIRONMENT": "test",
        "PSADMIN_HERMES_PILOT_READY": 1, "PSADMIN_HERMES_PILOT_OWNER_ID": owner,
        "PSADMIN_HERMES_API_URL": "http://127.0.0.1:8642/v1/responses",
        "PSADMIN_HERMES_API_KEY": identity["api_key"], "PSADMIN_HERMES_MCP_KEY": identity["mcp_key"],
        "PSADMIN_HERMES_PROFILE_ID": identity["profile"], "PSADMIN_HERMES_BILLING_MODEL": MODEL}
    # Keep existing TEST app and DB. Recreate only test-web, not PROD or test-db.
    active = False
    try:
        subprocess.run(["docker", "rm", "-f", AGENT], capture_output=True, timeout=20)
        set_env(env)
        compose("up", "-d", "--no-deps", "--force-recreate", "test-web")
        for _ in range(45):
            state = command(["docker", "inspect", "-f", "{{.State.Health.Status}}", WEB])
            if state == "healthy":
                break
            time.sleep(2)
        else:
            raise RuntimeError("TEST web did not become healthy")
        if available_mib() < MEMORY + RESERVE:
            raise RuntimeError("Insufficient RAM after TEST web recreation")
        # Official native blank-slate migration: remove ONLY pristine bundled
        # skills; keep edited, installed and learned skills, and all memory/history.
        # Run offline in an isolated disposable container, sequentially before the gateway.
        command(["docker", "run", "--rm", "--network", "none", "--pull=never",
                 "--memory", str(MEMORY)+"m", "--memory-swap", str(MEMORY)+"m",
                 "--cpus", "0.5", "--pids-limit", "256", "--cap-drop=ALL",
                 "--security-opt=no-new-privileges", "--user", f"{os.getuid()}:{os.getgid()}",
                 "-e", "HOME=/profile", "-e", "HERMES_HOME=/profile",
                 "-v", str(PROFILE)+":/profile",
                 "-v", str(APP / "deploy/vds/hermes_profile/verify_cache.py")+":/fixture/verify_cache.py:ro",
                 "--entrypoint", "/bin/sh", IMAGE, "-ec",
                 "/opt/hermes/.venv/bin/hermes skills opt-out --remove --yes && "
                 "/opt/hermes/.venv/bin/python /fixture/verify_cache.py"], timeout=120)
        if not (PROFILE / ".no-bundled-skills").is_file():
            raise RuntimeError("Native bundled skills opt-out not verified")
        if available_mib() < MEMORY + RESERVE:
            raise RuntimeError("Insufficient RAM after native profile migration")
        print("PSADMIN_PROFILE_SPECIALIZED; native skills opt-out and Claude cache policy verified offline", flush=True)
        # Secrets are in private mounted profile and env-file, not command arguments.
        runtime_env = PROFILE / "gateway.env"
        observer_boot = secrets.token_hex(16)
        write_private(runtime_env, "\n".join([
            "HOME=/profile", "HERMES_HOME=/profile", "API_SERVER_ENABLED=true",
            "API_SERVER_HOST=127.0.0.1", "API_SERVER_KEY=" + identity["api_key"],
            "HERMES_GATEWAY_NO_SUPERVISE=1", "PSADMIN_OBSERVER_BOOT=" + observer_boot]) + "\n")
        command(["docker", "run", "-d", "--name", AGENT, "--init",
            "--network", "container:" + WEB, "--pull=never", "--restart", "no",
            "--memory", str(MEMORY)+"m", "--memory-swap", str(MEMORY)+"m",
            "--cpus", "0.5", "--pids-limit", "256", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--user", f"{os.getuid()}:{os.getgid()}",
            "--env-file", str(runtime_env), "-v", str(PROFILE)+":/profile",
            "--log-opt", "max-size=2m", "--log-opt", "max-file=1",
            "--entrypoint", "/opt/hermes/.venv/bin/hermes", IMAGE, "gateway", "run"])
        for _ in range(60):
            if command(["docker", "inspect", "-f", "{{.State.Running}}", AGENT]) != "true":
                raise RuntimeError("Hermes exited during startup")
            try:
                if health() == "ok":
                    break
            except RuntimeError:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("Hermes health timeout")
        # Inspect the live container, not only the launch arguments.
        inspected = json.loads(command(["docker", "inspect", AGENT]))[0]
        mounts = inspected["Mounts"]
        assert len(mounts) == 1 and mounts[0]["Source"] == str(PROFILE) and mounts[0]["Destination"] == "/profile", "Unexpected Hermes mount"
        host = inspected["HostConfig"]
        assert not host["Privileged"] and "ALL" in host["CapDrop"], "Unexpected container permissions"
        assert any("no-new-privileges" in flag for flag in host["SecurityOpt"]), "Unexpected container privilege escalation setting"
        assert host["Memory"] == MEMORY * 1024 * 1024 and host["MemorySwap"] == host["Memory"], "Unexpected RAM limit"
        assert host["NetworkMode"].startswith("container:"), "Unexpected Hermes network"
        assert host["NetworkMode"].split(":", 1)[1] in {WEB, command(["docker", "inspect", "-f", "{{.Id}}", WEB])}, "Wrong network namespace"
        assert not any(key.startswith(("DB_", "DJANGO_", "POSTGRES_", "TIMEWEB_AI_")) for key in (v.split("=", 1)[0] for v in inspected["Config"]["Env"])), "Application credentials leaked to Hermes"
        print("HERMES_RUNTIME_ISOLATION_OK: dedicated profile only; no app mount or app credentials", flush=True)
        # Read-only, actual deployment checks. No paid model invocation or synthetic dialog.
        check = """import os,json,urllib.request as u,urllib.error
base='http://127.0.0.1:8000/_hermes/mcp'
headers={'Authorization':'Bearer '+os.environ['PSADMIN_HERMES_MCP_KEY'],
         'Accept':'application/json, text/event-stream','Content-Type':'application/json'}
def rpc(method,params):
    body=json.dumps({'jsonrpc':'2.0','id':1,'method':method,'params':params}).encode()
    with u.urlopen(u.Request(base,data=body,headers=headers),timeout=15) as r:
        return json.load(r)
init=rpc('initialize',{'protocolVersion':'2025-11-25','capabilities':{},'clientInfo':{'name':'deployment-check','version':'1'}})
assert 'result' in init, init
tools=rpc('tools/list',{})['result']['tools']
names={t['name'] for t in tools}
assert {'read_cash_transactions','read_tender_selection_tender_history','action_cash_transaction_create','action_status','action_tender_pull_incoming','action_tender_analyze'} <= names
os.environ.setdefault('DJANGO_SETTINGS_MODULE','mysite.settings')
import importlib.abc,sys
class BlockLegacy(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'legacy_agent' or fullname.startswith('legacy_agent.') or fullname.startswith('tenders.assistant_'):
            raise AssertionError('Legacy dependency: '+fullname)
sys.meta_path.insert(0,BlockLegacy())
import django; django.setup()
from django.contrib.auth import get_user_model
from tenders.business_registry import available_resources, published_business_actions, tool_name
actor=get_user_model().objects.get(pk=int(os.environ['PSADMIN_HERMES_PILOT_OWNER_ID']))
expected={'describe_read','action_status'} | {tool_name('read:'+r['id']) for r in available_resources(actor)} | {tool_name('action:'+t['id']) for t in published_business_actions(actor)}
assert names == expected, 'Live catalogue differs from business registry'
assert not any(n=='legacy_agent' or n.startswith('legacy_agent.') for n in sys.modules)
assert 'confirm_action' not in names
denied=rpc('tools/call',{'name':'read_cash_transactions','arguments':{'plan':{'fields':['amount']}}})
assert 'error' in denied or denied.get('result',{}).get('isError'), 'Idle run accessed business data'
with u.urlopen(u.Request('http://127.0.0.1:8642/v1/models',headers={'Authorization':'Bearer '+os.environ['PSADMIN_HERMES_API_KEY']}),timeout=5) as r:
    assert json.load(r)['data']
with u.urlopen(u.Request('http://127.0.0.1:8642/v1/skills',headers={'Authorization':'Bearer '+os.environ['PSADMIN_HERMES_API_KEY']}),timeout=10) as r:
    skill_payload=json.load(r)
    skills=skill_payload if isinstance(skill_payload,list) else skill_payload.get('skills',skill_payload.get('data'))
    assert isinstance(skills,list), 'Unexpected native skills response'
with u.urlopen(u.Request('http://127.0.0.1:8642/v1/capabilities',headers={'Authorization':'Bearer '+os.environ['PSADMIN_HERMES_API_KEY']}),timeout=5) as r:
    capabilities=json.load(r)
    assert isinstance(capabilities,dict)
print(json.dumps({'native_gateway':True,'private_mcp_tools':len(names),'idle_denied':True,
                  'native_skill_catalog_count':len(skills),'native_capabilities_available':True}))
"""
        print(exec_web(check).splitlines()[-1], flush=True)
        # Registration evidence only, not a fabricated paid request.
        marker = PROFILE / "plugin-data" / "psadmin-observer" / "ready"
        loaded = marker.is_file() and marker.read_text().strip() == observer_boot
        if not loaded:
            raise RuntimeError("Native observer registration not verified")
        print(json.dumps({"native_observer_registered": loaded,
                          "real_request_receipts": "pending manual use"}), flush=True)
        if available_mib() < RESERVE:
            raise RuntimeError("RAM reserve breached during idle")
        active = True
        print("HERMES_TEST_ACTIVE; no inference executed", flush=True)
    finally:
        if not active:
            subprocess.run(["docker", "rm", "-f", AGENT], capture_output=True, timeout=20)
            set_env({})
            compose("up", "-d", "--no-deps", "--force-recreate", "test-web")
            print("Hermes unavailable; operator-selected PSADMIN_AGENT_MODE preserved", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Exception messages are defined above, not remote response bodies.
        print("HERMES_TEST_BLOCKED:", type(exc).__name__, str(exc)[:200], file=sys.stderr)
        sys.exit(1)
