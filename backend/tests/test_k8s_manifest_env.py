"""Checks on the IBM Cloud Kubernetes manifest.

The backend container maps ConfigMap keys one by one (configMapKeyRef, no
envFrom), so a key added to the ConfigMap does nothing unless it is also mapped
into the container. FRONTEND_URL and ENABLE_DIGEST_SCHEDULER were missed this
way: links pointed at localhost and scheduled briefs never ran.
"""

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
