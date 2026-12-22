"""Reads scrape results from Prometheus' HTTP API."""

import requests

from .shell import PortForward, wait_for


class Prometheus:
    def __init__(self, namespace, service):
        self.port_forward = PortForward(namespace, f"svc/{service}", 9090)

    def _get(self, path, **params):
        response = requests.get(f"http://127.0.0.1:{self.port_forward.ensure_running()}/api/v1/{path}",
                                params=params, timeout=30)
        response.raise_for_status()
        return response.json()["data"]

    def query(self, expression):
        return self._get("query", query=expression)["result"]

    def targets(self, monitor):
        """Active targets of a PodMonitor (`<namespace>/<name>`), by pod name"""
        targets = self._get("targets", state="active", scrapePool=f"podMonitor/{monitor}/0")["activeTargets"]
        return {target["labels"]["pod"]: target for target in targets}

    def wait_for_targets(self, monitor, pods, *, health="up", error="", timeout=300):
        """Wait until the monitor's targets are exactly `pods`, all with the given health and scrape error"""
        def ready():
            targets = self.targets(monitor)
            found = {pod: (t["health"], t["lastError"]) for pod, t in targets.items()}
            if set(found) == set(pods) and all(h == health and error in e for h, e in found.values()):
                return targets
            raise RuntimeError(found)

        return wait_for(f"targets of {monitor} to be {health}", ready, timeout=timeout)
