"""Checks on the IBM Cloud Kubernetes manifest.

The backend container maps ConfigMap keys one by one (configMapKeyRef, no
envFrom), so a key added to the ConfigMap does nothing unless it is also mapped
into the container. FRONTEND_URL and ENABLE_DIGEST_SCHEDULER were missed this
way: links pointed at localhost and scheduled briefs never ran.
"""

import ipaddress
import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST = REPO_ROOT / "ibm-cloud" / "kubernetes-deployment.yaml"
GUIDE = REPO_ROOT / "docs" / "IBM_CLOUD_DEPLOYMENT.md"


def _docs():
    with MANIFEST.open() as fh:
        return [d for d in yaml.safe_load_all(fh) if d]


def _configmap_data():
    for doc in _docs():
        if doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "flowdeck-config":
            return doc["data"]
    raise AssertionError("flowdeck-config ConfigMap not found in manifest")


def _backend_env():
    for doc in _docs():
        if doc.get("kind") == "Deployment" and doc["metadata"]["name"] == "flowdeck-backend":
            containers = doc["spec"]["template"]["spec"]["containers"]
            backend = next(c for c in containers if c["name"] == "backend")
            assert "envFrom" not in backend, "test assumes keys are mapped one by one"
            return backend.get("env", [])
    raise AssertionError("flowdeck-backend Deployment not found in manifest")


def test_every_configmap_key_reaches_backend():
    config_keys = set(_configmap_data())
    mapped = {}
    for entry in _backend_env():
        ref = (entry.get("valueFrom") or {}).get("configMapKeyRef")
        if ref and ref.get("name") == "flowdeck-config":
            mapped[ref["key"]] = entry["name"]

    assert config_keys - set(mapped) == set(), "ConfigMap keys not passed to backend"
    # Each key should arrive under its own name, since the backend reads it that way.
    assert {k: v for k, v in mapped.items() if k != v} == {}


def test_frontend_url_and_scheduler_defaults():
    data = _configmap_data()
    assert data["FRONTEND_URL"].startswith("https://")
    # Scheduled briefs stay off until the operator opts in.
    assert data["ENABLE_DIGEST_SCHEDULER"] == "false"


def test_guide_configmap_block_matches_manifest():
    text = GUIDE.read_text()
    match = re.search(r"```yaml\n(apiVersion: v1\nkind: ConfigMap\n.*?)```", text, re.S)
    assert match, "ConfigMap example not found in the IBM Cloud guide"
    guide_data = yaml.safe_load(match.group(1))["data"]
    assert guide_data == _configmap_data()


def test_alpha_vantage_secret_is_optional():
    # Alpha Vantage is only a backup; without optional: true a secret with no
    # ALPHA_VANTAGE_API_KEY stopped the backend pod from starting.
    refs = [
        (entry.get("valueFrom") or {}).get("secretKeyRef")
        for entry in _backend_env()
        if entry["name"] == "ALPHA_VANTAGE_API_KEY"
    ]
    assert len(refs) == 1 and refs[0], "ALPHA_VANTAGE_API_KEY secretKeyRef not found"
    assert refs[0]["key"] == "ALPHA_VANTAGE_API_KEY"
    assert refs[0].get("optional") is True


def _backend_service():
    for doc in _docs():
        if doc.get("kind") == "Service" and doc["metadata"]["name"] == "flowdeck-backend":
            return doc
    raise AssertionError("flowdeck-backend Service not found in manifest")


def test_backend_trusts_forwarded_ip_from_pod_network():
    # Without FORWARDED_ALLOW_IPS uvicorn trusts X-Forwarded-For only from
    # 127.0.0.1, so every request looked like it came from a frontend nginx pod
    # and the per-IP sign-up, login and contact limits were shared by everyone.
    refs = [
        (entry.get("valueFrom") or {}).get("configMapKeyRef")
        for entry in _backend_env()
        if entry["name"] == "FORWARDED_ALLOW_IPS"
    ]
    assert len(refs) == 1 and refs[0], "FORWARDED_ALLOW_IPS not passed to backend"
    assert refs[0] == {"name": "flowdeck-config", "key": "FORWARDED_ALLOW_IPS"}

    value = _configmap_data()["FORWARDED_ALLOW_IPS"]
    networks = [ipaddress.ip_network(part.strip()) for part in value.split(",")]
    # A range, not "*": trusting everyone would let any caller pick its own IP.
    assert networks and all(not net.is_global for net in networks)
    assert all(net.prefixlen > 0 for net in networks)


def test_backend_service_is_cluster_internal():
    # Trusting the pod network is only safe if nothing outside the cluster can
    # reach the backend directly and send its own X-Forwarded-For.
    spec = _backend_service()["spec"]
    assert spec.get("type", "ClusterIP") == "ClusterIP"
    assert "externalIPs" not in spec
    assert all("nodePort" not in port for port in spec["ports"])


def test_guide_explains_forwarded_allow_ips():
    text = GUIDE.read_text()
    assert "FORWARDED_ALLOW_IPS" in text
    assert "pod CIDR" in text
    assert "X-Forwarded-For" in text
