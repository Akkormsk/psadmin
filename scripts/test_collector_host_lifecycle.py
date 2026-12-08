"""Runner-only real Docker stop/start; no production credentials or network."""
from pathlib import Path
import subprocess
import tempfile
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy.vds import collector_host as host
from tender_selection.collector_control_state import set_desired, snapshot

def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def main():
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder)
        # These fixed names are used only on the isolated CI runner.
        assert not any(name in docker("ps", "-a", "--format", "{{.Names}}").splitlines()
                       for name in (host.COLLECTOR, host.WEB))
        try:
            for name, service in ((host.WEB,"web"), (host.COLLECTOR,"source-collector")):
                docker("run","-d","--init","--network","none","--name",name,
                       "--label","com.docker.compose.project=psadmin",
                       "--label","com.docker.compose.service="+service,
                       "--restart","unless-stopped","busybox:1.36","sleep","3600")
            original = docker("inspect","-f","{{.Id}}",host.COLLECTOR)
            docker("exec",host.COLLECTOR,"sh","-c","printf preserved > /tmp/queue-state")
            set_desired(path,"run")
            host.reconcile(path)
            assert snapshot(path)["actual"]=="running"
            for _ in range(2):
                set_desired(path,"pause")
                host.reconcile(path)
                assert snapshot(path)["actual"]=="stopped"
                assert docker("inspect","-f","{{.State.Running}}",host.COLLECTOR)=="false"
                assert docker("inspect","-f","{{.State.Running}}",host.WEB)=="true"
                set_desired(path,"run")
                with patch.object(host,"available_mib",return_value=100):
                    host.reconcile(path)
                assert snapshot(path)["actual"]=="blocked"
                assert docker("inspect","-f","{{.State.Running}}",host.COLLECTOR)=="false"
                host.reconcile(path)
                assert snapshot(path)["actual"]=="running"
                assert docker("inspect","-f","{{.Id}}",host.COLLECTOR)==original
                assert docker("exec",host.COLLECTOR,"cat","/tmp/queue-state")=="preserved"
            print("PASS: two actual Docker stop/start cycles, same container, preserved state, RAM guard")
        finally:
            subprocess.run(["docker","rm","-f",host.COLLECTOR,host.WEB],check=False,capture_output=True)


if __name__=="__main__":
    main()
