"""Compute host metrics and system routes."""

import time
import socket
import datetime
import subprocess


def host_resources(cpu_interval=None):
    import psutil

    return psutil.cpu_percent(interval=cpu_interval), psutil.virtual_memory(), psutil.disk_usage("/")


def host_utilization():
    """Take a short host sample without starting Docker processes."""
    cpu, memory, disk = host_resources(cpu_interval=0.1)
    return {'cpu_percent': cpu, 'memory_percent': memory.percent, 'disk_percent': disk.percent}


def getMetricsJson():
    """Report host, CPU, RAM, disk and Docker metrics."""
    import psutil

    now = int(time.time())
    timestamp = datetime.datetime.fromtimestamp(now).strftime("%Y-%m-%dT%H:%M:%S")
    cpu, memory, disk = host_resources()
    load = psutil.getloadavg()
    hostname = socket.gethostname()
    addresses = [address.address for interface in psutil.net_if_addrs().values() for address in interface
                 if address.family == socket.AF_INET and not address.address.startswith("127.")]
    ip = addresses[0] if addresses else "127.0.0.1"
    temperature = 0.0
    if hasattr(psutil, "sensors_temperatures"):
        try:
            sensors = psutil.sensors_temperatures()
            temperatures = [reading.current for readings in sensors.values() for reading in readings]
            temperature = temperatures[0] if temperatures else 0.0
        except (OSError, NotImplementedError):
            pass

    def docker_count(*arguments):
        try:
            result = subprocess.run(["docker", *arguments], capture_output=True, text=True, timeout=2, check=False)
            return str(len(set(result.stdout.splitlines()))) if result.returncode == 0 else "0"
        except (OSError, subprocess.TimeoutExpired):
            return "0"

    return {
        "@timestamp": timestamp, "timestamp": timestamp, "unixtime": now,
        "host_name": hostname, "host_ip": ip, "cpu_count": psutil.cpu_count(),
        "cpu_temp_celsius": temperature, "cpu_load_1": load[0], "cpu_load_5": load[1],
        "cpu_load_15": load[2], "cpu_usage_percent": cpu,
        "disk_total_gb": disk.total / 2**30, "disk_free_gb": disk.free / 2**30,
        "disk_used_gb": disk.used / 2**30, "disk_percent": int(disk.percent),
        "ram_total_gb": round(memory.total / 2**30, 3), "ram_free_gb": round(memory.free / 2**30, 3),
        "ram_available_gb": round(memory.available / 2**30, 3), "ram_used_gb": round(memory.used / 2**30, 3),
        "ram_percent": int(memory.percent), "docker_images": docker_count("images", "-q"),
        "docker_all_container": docker_count("ps", "-aq"), "docker_running_container": docker_count("ps", "-q"),
        "message": f"CPU load {load[0]}, {cpu}%, {temperature} Celsius",
        "agent_type": "telemetry", "agent_id": ip + "/" + hostname,
    }


def install_system_routes(app):
    """Keep Compute metrics outside shared HTTP code."""
    prefix = "/api/v1/compute"

    @app.get(prefix + "/system/ready.json", operation_id="compute__system_ready", summary="Check service health", tags=["System"])
    def original_ready() -> dict:
        """Return health: ok while the HTTP service is running."""
        return {"health": "ok"}

    @app.get(prefix + "/system/status.json", operation_id="compute__metrics", tags=["System"])
    def system_metrics() -> dict:
        """Read host/IP, CPU count/load/usage/temperature, disk/RAM sizes and usage, timestamps and Docker counts. Unavailable temperature and Docker counts are zero. Docker calls have a two-second timeout each."""
        return getMetricsJson()
