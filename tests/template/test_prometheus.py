"""Renders the chart with `helm template` and checks the Prometheus resources. Needs `helm`, but no cluster.

    uv run --no-project --with-requirements requirements.txt pytest
"""

import subprocess
from pathlib import Path

import pytest
import yaml

CHART_DIR = Path(__file__).resolve().parents[2]
POD_MONITOR = "metrics.prometheus.podMonitor.enabled=true"
INGRESS_MONITOR = "metrics.prometheus.ingressMonitor.enabled=true"
CONTROLLERS = {
    "nginx": [],
    "traefik": ["ingress.controller=traefik"],
    "gateway": ["ingress.controller=gateway", "ingress.gateway.parentRefs[0].name=gateway"],
    "custom": ["ingress.controller=custom"],
}


def helm_template(*settings, release="nifi", namespace="nifi"):
    args = ["helm", "template", release, str(CHART_DIR), "--namespace", namespace]
    for setting in settings:
        args += ["--set", setting]
    return subprocess.run(args, capture_output=True, text=True)


def render(*settings, **kwargs):
    """Rendered objects by (kind, name)"""
    result = helm_template(*settings, **kwargs)
    assert result.returncode == 0, result.stderr
    return {(o["kind"], o["metadata"]["name"]): o for o in yaml.safe_load_all(result.stdout) if o}


def endpoint(monitor):
    [result] = monitor["spec"]["podMetricsEndpoints"]
    return result


def relabel(monitor, pod):
    """Labels that the monitor's relabelings set for a pod"""
    return {r["targetLabel"]: r["replacement"].replace("${1}", pod) for r in endpoint(monitor)["relabelings"]}


def secret_names(tls_config):
    return {tls_config["ca"]["secret"]["name"], tls_config["cert"]["secret"]["name"], tls_config["keySecret"]["name"]}


@pytest.mark.parametrize("controller", CONTROLLERS)
def test_disabled_by_default(controller):
    objects = render(*CONTROLLERS[controller])
    assert not [key for key in objects if key[0] == "PodMonitor"]
    assert [key for key in objects if key[0] == "Certificate"] == [("Certificate", "nifi")]
    assert "Prometheus" not in objects["ConfigMap", "nifi"]["data"]["custom-startup.sh"]


@pytest.mark.parametrize("controller", CONTROLLERS)
@pytest.mark.parametrize("settings, added", [
    ([POD_MONITOR], {("PodMonitor", "nifi"), ("Certificate", "nifi-prometheus")}),
    ([INGRESS_MONITOR], {("PodMonitor", "nifi-ingress")}),
    ([POD_MONITOR, INGRESS_MONITOR],
     {("PodMonitor", "nifi"), ("PodMonitor", "nifi-ingress"), ("Certificate", "nifi-prometheus")}),
])
def test_enabling_only_adds_monitoring(controller, settings, added):
    """Existing resources (including the StatefulSet) don't change, so NiFi doesn't restart"""
    before = render(*CONTROLLERS[controller])
    after = render(*CONTROLLERS[controller], *settings)
    if controller == "nginx" and INGRESS_MONITOR in settings:
        # See `test_nginx_metrics_connections_are_separate`
        added = added | {("Service", "nifi-0-metrics")}
        del before["Ingress", "nifi-metrics"]
    assert set(after) - set(before) - {("Ingress", "nifi-metrics")} == added
    assert {key: after[key] for key in before} == before


def test_values_from_an_older_release():
    """`helm upgrade --reuse-values` renders without the `metrics.prometheus` defaults"""
    assert ("StatefulSet", "nifi") in render("metrics.prometheus=null")


@pytest.mark.parametrize("name", ["nifi", "nifi-ingress"])
def test_selects_the_nifi_https_port(name):
    objects = render(POD_MONITOR, INGRESS_MONITOR, "metrics.prometheus.labels.release=monitoring",
                     "metrics.prometheus.interval=60s", "metrics.prometheus.scrapeTimeout=45s")
    monitor = objects["PodMonitor", name]
    pod = objects["StatefulSet", "nifi"]["spec"]["template"]
    assert monitor["metadata"]["labels"]["release"] == "monitoring"
    assert monitor["spec"]["selector"]["matchLabels"].items() <= pod["metadata"]["labels"].items()
    assert endpoint(monitor)["port"] in [p["name"] for p in pod["spec"]["containers"][0]["ports"]]
    assert (endpoint(monitor)["scheme"], endpoint(monitor)["interval"], endpoint(monitor)["scrapeTimeout"]) == (
        "https", "60s", "45s")
    assert "insecureSkipVerify" not in endpoint(monitor)["tlsConfig"]


@pytest.mark.parametrize("nodes", [1, 3])
def test_pod_address_is_in_the_node_certificate(nodes):
    objects = render(POD_MONITOR, f"global.nifi.nodeCount={nodes}", "ports.https=9443",
                     release="prod", namespace="data")
    volumes = objects["StatefulSet", "prod-nifi"]["spec"]["template"]["spec"]["volumes"]
    [attributes] = [v["csi"]["volumeAttributes"] for v in volumes if v["name"] == "certs"]
    for i in range(nodes):
        pod = f"prod-nifi-{i}"
        host, port = relabel(objects["PodMonitor", "prod-nifi"], pod)["__address__"].split(":")
        assert (host, port) == (f"{pod}.prod-nifi.data", "9443")
        assert host in attributes["csi.cert-manager.io/dns-names"].replace("${POD_NAME}", pod).split(",")


def test_ingress_monitor_matches_the_metrics_ingress():
    objects = render(INGRESS_MONITOR, "global.nifi.nodeCount=3", "ingress.hostName=nifi.example.org")
    [rule] = objects["Ingress", "nifi-metrics"]["spec"]["rules"]
    targets = [relabel(objects["PodMonitor", "nifi-ingress"], f"nifi-{i}") for i in range(3)]
    assert {t["__address__"] for t in targets} == {rule["host"]}
    assert [t["__metrics_path__"] for t in targets] == [p["path"] for p in rule["http"]["paths"]]
    assert len({t["instance"] for t in targets}) == 3


def test_nginx_metrics_connections_are_separate():
    """ingress-nginx connects to the metrics Services' cluster IPs, and to pod IPs for everything else"""
    objects = render(INGRESS_MONITOR, "global.nifi.nodeCount=2")
    ingress = objects["Ingress", "nifi-metrics"]
    assert ingress["metadata"]["annotations"]["nginx.ingress.kubernetes.io/service-upstream"] == "true"
    for i, path in enumerate(ingress["spec"]["rules"][0]["http"]["paths"]):
        service = objects["Service", path["backend"]["service"]["name"]]
        assert service["metadata"]["name"] == f"nifi-{i}-metrics"
        assert service["spec"].get("clusterIP") != "None"
        assert service["spec"]["selector"]["statefulset.kubernetes.io/pod-name"] == f"nifi-{i}"


def test_nginx_does_not_support_required_client_certificates():
    result = helm_template(INGRESS_MONITOR, "metrics.ingress.requireClientCertificate=true")
    assert result.returncode != 0
    assert "requireClientCertificate" in result.stderr


def test_ingress_monitor_ca():
    assert endpoint(render(INGRESS_MONITOR)["PodMonitor", "nifi-ingress"])["tlsConfig"] == {
        "ca": {"secret": {"name": "nifi-tls", "key": "ca.crt"}}}
    objects = render(INGRESS_MONITOR, "metrics.prometheus.ingressMonitor.ca.configMap.name=corporate",
                     "metrics.prometheus.ingressMonitor.ca.configMap.key=ca-bundle.crt")
    assert endpoint(objects["PodMonitor", "nifi-ingress"])["tlsConfig"] == {
        "ca": {"configMap": {"name": "corporate", "key": "ca-bundle.crt"}}}


def test_ingress_monitor_presents_a_required_client_certificate():
    objects = render(INGRESS_MONITOR, "metrics.ingress.requireClientCertificate=true", *CONTROLLERS["traefik"])
    tls_config = endpoint(objects["PodMonitor", "nifi-ingress"])["tlsConfig"]
    assert tls_config["ca"]["secret"]["name"] == "nifi-tls"
    assert tls_config["cert"]["secret"]["name"] == tls_config["keySecret"]["name"] == "nifi-prometheus-client"
    assert ("Certificate", "nifi-prometheus") in objects


def test_ingress_monitor_requires_the_metrics_ingress():
    result = helm_template(INGRESS_MONITOR, "metrics.enabled=false")
    assert result.returncode != 0
    assert "requires metrics.enabled" in result.stderr


def test_client_certificate():
    objects = render(POD_MONITOR, "global.tls.certificate.issuerRef.name=ca",
                     "metrics.prometheus.clientCertificate.duration=720h",
                     "metrics.prometheus.clientCertificate.renewBefore=240h")
    spec = objects["Certificate", "nifi-prometheus"]["spec"]
    assert spec == {
        "secretName": "nifi-prometheus-client",
        "commonName": "nifi-prometheus.nifi",
        "usages": ["client auth"],
        "duration": "720h",
        "renewBefore": "240h",
        "issuerRef": {"name": "ca", "kind": "ClusterIssuer"},
    }
    # Has its own key, rather than NiFi's
    assert spec["secretName"] != objects["Certificate", "nifi"]["spec"]["secretName"]
    assert secret_names(endpoint(objects["PodMonitor", "nifi"])["tlsConfig"]) == {spec["secretName"]}


def test_existing_client_certificate():
    objects = render(POD_MONITOR, "metrics.prometheus.clientCertificate.create=false",
                     "metrics.prometheus.clientCertificate.secretName=my-secret")
    assert ("Certificate", "nifi-prometheus") not in objects
    assert secret_names(endpoint(objects["PodMonitor", "nifi"])["tlsConfig"]) == {"my-secret"}


def test_create_user_adds_an_initial_user_only():
    """The identity must never become a node identity, as NiFi lets those act on behalf of any user"""
    script = render(POD_MONITOR, "metrics.prometheus.createUser=true")["ConfigMap", "nifi"]["data"]["custom-startup.sh"]
    [line] = [line for line in script.splitlines() if "Prometheus" in line]
    assert '<property name="Initial User Identity Prometheus">CN=nifi-prometheus.nifi</property>' in line
