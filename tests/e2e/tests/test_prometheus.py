"""Prometheus scrapes every node, directly (`podMonitor`) and through the ingress controller (`ingressMonitor`)."""

import base64
import json

import pytest
import requests

from support import environment as e
from support.shell import apply, kubectl, kubectl_json, wait_for

DIRECT = f"{e.TARGET_NAMESPACE}/{e.TARGET_FULLNAME}"
INGRESS = f"{DIRECT}-ingress"
PODS = [f"{e.TARGET_FULLNAME}-{i}" for i in range(e.TARGET_NODES)]
CLIENT_SECRET = f"{e.TARGET_FULLNAME}-prometheus-client"


def node_host(pod):
    return f"{pod}.{e.TARGET_FULLNAME}.{e.TARGET_NAMESPACE}"


def test_direct_targets(env):
    targets = env.prometheus.wait_for_targets(DIRECT, PODS)
    for pod, target in targets.items():
        assert target["scrapeUrl"] == f"https://{node_host(pod)}:8443/nifi-api/flow/metrics/prometheus"


def test_ingress_targets(env):
    targets = env.prometheus.wait_for_targets(INGRESS, PODS)
    for pod, target in targets.items():
        assert target["scrapeUrl"] == f"https://{e.METRICS_HOST}/{pod}"


def test_ingress_routes_each_target_to_its_node(env):
    """Both monitors get the same node's metrics for each pod. NiFi labels them with the node's ID."""
    def nodes(monitor):
        samples = env.prometheus.query(f'nifi_jvm_uptime{{job="{monitor}"}}')
        assert {s["metric"]["instance"] for s in samples} == {f"{node_host(p)}:8443" for p in PODS}
        return {s["metric"]["pod"]: s["metric"]["exported_instance"] for s in samples}

    direct = wait_for("metrics from both monitors", lambda: nodes(DIRECT) == nodes(INGRESS) and nodes(DIRECT), timeout=60)
    assert len(set(direct.values())) == e.TARGET_NODES


def test_ingress_metrics_work_alongside_ui_requests(env):
    """The controller doesn't send metrics requests over connections it opened for the UI, which NiFi would reject"""
    for _ in range(40):
        ui = requests.get(f"https://{e.HOST}/nifi-api/flow/current-user", verify=env.cafile, timeout=30)
        assert ui.status_code == 401
        for pod in PODS:
            metrics = requests.get(f"https://{e.METRICS_HOST}/{pod}", verify=env.cafile, timeout=30)
            assert metrics.status_code == 200


def test_certificate_does_not_grant_access(env):
    """A valid client certificate is rejected until its identity can read `/flow`, which is all it needs"""
    env.target.revoke("read", "/flow", e.PROMETHEUS_DN)
    try:
        env.prometheus.wait_for_targets(DIRECT, PODS, health="down", error="403")
        # The ingress controller has its own identity
        env.prometheus.wait_for_targets(INGRESS, PODS)
    finally:
        env.target.grant("read", "/flow", e.PROMETHEUS_DN)
    env.prometheus.wait_for_targets(DIRECT, PODS)

    user = env.target.get(f"/tenants/users/{env.target.user_id(e.PROMETHEUS_DN)}")["component"]
    assert [(p["component"]["action"], p["component"]["resource"]) for p in user["accessPolicies"]] == [("read", "/flow")]
    assert not user["userGroups"]


def test_host_names_are_verified(env):
    """Prometheus refuses to scrape a pod by an address that isn't in its certificate"""
    monitor = kubectl_json("-n", e.TARGET_NAMESPACE, "get", "podmonitor", e.TARGET_FULLNAME)
    name = "e2e-pod-ip"
    del monitor["spec"]["podMetricsEndpoints"][0]["relabelings"]
    apply(json.dumps({"apiVersion": monitor["apiVersion"], "kind": "PodMonitor", "spec": monitor["spec"], "metadata": {
        "name": name, "namespace": e.TARGET_NAMESPACE, "labels": monitor["metadata"]["labels"]}}))
    try:
        env.prometheus.wait_for_targets(f"{e.TARGET_NAMESPACE}/{name}", PODS, health="down", error="x509")
    finally:
        kubectl("-n", e.TARGET_NAMESPACE, "delete", "podmonitor", name)


def test_renewed_certificate_reaches_prometheus(env):
    def certificate():
        data = kubectl_json("-n", e.TARGET_NAMESPACE, "get", "secret", CLIENT_SECRET)["data"]
        return base64.b64decode(data["tls.crt"]).decode()

    def mounted_certificates():
        """The operator copies the certificates to a secret that it mounts in the Prometheus pod"""
        data = kubectl_json("-n", e.PROMETHEUS_NAMESPACE, "get", "secret",
                            f"prometheus-{e.PROMETHEUS_NAME}-tls-assets-0")["data"]
        return [base64.b64decode(value).decode() for value in data.values()]

    def prometheus_uid():
        return kubectl_json("-n", e.PROMETHEUS_NAMESPACE, "get", "pod", f"prometheus-{e.PROMETHEUS_NAME}-0")["metadata"]["uid"]

    before, uid = certificate(), prometheus_uid()
    # Same as `cmctl renew`
    kubectl("-n", e.TARGET_NAMESPACE, "patch", "certificate", f"{e.TARGET_FULLNAME}-prometheus", "--subresource=status",
            "--type=merge", "-p", json.dumps({"status": {"conditions": [
                {"type": "Issuing", "status": "True", "reason": "ManuallyTriggered", "message": "e2e test"}]}}))
    after = wait_for("the certificate to renew", lambda: (c := certificate()) != before and c, timeout=120)
    wait_for("Prometheus to receive the renewed certificate", lambda: after in mounted_certificates(), timeout=120)
    env.prometheus.wait_for_targets(DIRECT, PODS)
    assert prometheus_uid() == uid


@pytest.mark.slow
def test_new_node_is_scraped(env):
    """A node added without changing the Helm release is scraped directly. The metrics Ingress has no path for it."""
    def monitor_spec():
        return kubectl_json("-n", e.TARGET_NAMESPACE, "get", "podmonitor", e.TARGET_FULLNAME)["spec"]

    new_pod = f"{e.TARGET_FULLNAME}-{e.TARGET_NODES}"
    before = monitor_spec()
    kubectl("-n", e.TARGET_NAMESPACE, "scale", f"statefulset/{e.TARGET_FULLNAME}", f"--replicas={e.TARGET_NODES + 1}")
    try:
        env.target.wait_for_cluster(e.TARGET_NODES + 1)
        env.prometheus.wait_for_targets(DIRECT, [*PODS, new_pod])
        assert monitor_spec() == before
        assert env.prometheus.targets(INGRESS)[new_pod]["health"] == "down"
    finally:
        kubectl("-n", e.TARGET_NAMESPACE, "scale", f"statefulset/{e.TARGET_FULLNAME}", f"--replicas={e.TARGET_NODES}")
        kubectl("-n", e.TARGET_NAMESPACE, "wait", "--for=delete", f"pod/{new_pod}", "--timeout=300s", timeout=330)
        env.target.remove_node(node_host(new_pod))
        kubectl("-n", e.TARGET_NAMESPACE, "delete", "pvc", f"data-{new_pod}")
    env.target.wait_for_cluster(e.TARGET_NODES)
