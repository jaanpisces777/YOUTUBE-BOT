import os, subprocess, logging
log = logging.getLogger("servers")

SERVICES = ["sshd", "caddy", "deploy-yy"]

def service_status(name):
    try:
        out = subprocess.run(["pgrep", "-f", name], capture_output=True, text=True, timeout=5)
        pids = [p for p in out.stdout.split() if p.strip()]
        return {"name": name, "running": bool(pids), "restarts": 0, "pids": pids}
    except Exception as e:
        log.warning("service_status(%s): %s", name, e)
        return {"name": name, "running": False, "restarts": 0, "error": str(e)}

def all_services():
    return [service_status(s) for s in SERVICES]

def server_running():
    return True
