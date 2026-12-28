"""System › Host (docs/architecture.md Part A): the host's state and the
power buttons. The agent does the work (`host.state`, `host.schedule`, `host.cancel`); this
module only words it, the same for the web fold, the native menu and the ops API."""
import time

# action -> (button, what the confirm says or None for no typed word)
ACTIONS = {"reboot": ("Reboot", "the host restarts in a minute; every app stops meanwhile"),
           "shutdown": ("Shut down", "the host powers off in a minute; it starts again only by hand"),
           "restart_hmc": ("Restart HMC", None)}
DONE = {"reboot": "Reboot", "shutdown": "Shutdown", "restart_hmc": "HMC restart"}


def _size(n) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def _span(s: int) -> str:
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    return f"{d}d {h}h" if d else f"{h}h {s // 60}m"


def uptime() -> str:
    """The host's own, which its containers see too: no question to the agent."""
    try:
        with open("/proc/uptime") as f:
            return _span(int(float(f.read().split()[0])))
    except (OSError, ValueError):
        return "?"


def scheduled(pending) -> str:
    if not pending:
        return "nothing"
    at = time.strftime("%H:%M:%S", time.localtime(pending["at"])) if pending.get("at") else "soon"
    return f"{DONE.get(pending['action'], pending['action'])} at {at}"


def shown(st: dict) -> dict:
    """The agent's answer, plus under `values` the words a facts screen shows (the native menu's
    facts contract) and ChatOps prints."""
    mem, disk = st.get("memory") or {}, st.get("disk")
    return {**st, "values": {
            "up": _span(st["uptime"]) if st.get("uptime") is not None else "unknown",
            "loadavg": " ".join(f"{x:.2f}" for x in st["load"]) if st.get("load") else "unknown",
            "mem": (f"{_size(mem['available'])} free of {_size(mem['total'])}"
                    if {"available", "total"} <= set(mem) else "unknown"),
            "root": f"{_size(disk['free'])} free of {_size(disk['total'])}" if disk else "unknown",
            "scheduled": scheduled(st.get("pending"))}}


FIELDS = (("up", "Up"), ("loadavg", "Load"), ("mem", "Memory"), ("root", "Disk"), ("scheduled", "Scheduled"))
