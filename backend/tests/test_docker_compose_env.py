"""Docker setup checks that need no Docker.

Compose only reads `.env` from the folder of compose.yml (docker/), and only
variables listed under the backend's `environment:` reach the container. The
guides once said to make a repo-root .env (start failed on JWT_SECRET) and
compose left out FRONTEND_URL / SHARE_SECRET_KEY, so Google login and email
links pointed at localhost.
"""

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
COMPOSE = REPO / "docker" / "compose.yml"
GUIDE = REPO / "docs" / "DOCKER_DEPLOYMENT.md"
SETUP = REPO / "docker" / "setup.sh"


def _backend_env_names():
    data = yaml.safe_load(COMPOSE.read_text())
    env = data["services"]["backend"]["environment"]
    if isinstance(env, dict):
        return set(env)
    return {item.split("=", 1)[0].strip() for item in env}


def _guide_required_vars():
    text = GUIDE.read_text()
    section = text.split("### Required Variables", 1)[1]
    block = section.split("```bash", 1)[1].split("```", 1)[0]
    names = set()
    for line in block.splitlines():
        # Commented lines like "# OPENAI_API_KEY=..." are still variables the
        # guide tells people to set, so they must be passed too.
        m = re.match(r"\s*#?\s*([A-Z][A-Z0-9_]+)=", line)
        if m:
            names.add(m.group(1))
    return names


def test_guide_required_vars_are_parsed():
    names = _guide_required_vars()
    assert {"JWT_SECRET", "FRONTEND_URL"} <= names


def test_alpha_vantage_key_is_optional():
    # The backend skips Alpha Vantage when the key is empty, so it is only a
    # backup. Listing it as required (with a placeholder) turned on a fallback
    # that always failed.
    assert "ALPHA_VANTAGE_API_KEY" not in _guide_required_vars()
    raw = COMPOSE.read_text()
    assert "ALPHA_VANTAGE_API_KEY=${ALPHA_VANTAGE_API_KEY:-}" in raw
    root_example = (REPO / ".env.example").read_text()
    assert not re.search(r"^\s*ALPHA_VANTAGE_API_KEY\s*=", root_example, re.M)
    assert "ALPHA_VANTAGE_API_KEY" not in SETUP.read_text()


def test_every_required_var_reaches_backend():
    missing = _guide_required_vars() - _backend_env_names()
    assert not missing, f"not passed to backend in compose.yml: {sorted(missing)}"


def test_frontend_url_and_share_key_passed():
    names = _backend_env_names()
    assert "FRONTEND_URL" in names
    assert "SHARE_SECRET_KEY" in names


def test_frontend_url_default_is_published_port():
    raw = COMPOSE.read_text()
    assert "FRONTEND_URL=${FRONTEND_URL:-http://localhost:3000}" in raw


def test_cors_origins_default_includes_published_port():
    raw = COMPOSE.read_text()
    match = re.search(r"CORS_ORIGINS=\$\{CORS_ORIGINS:-([^}]*)\}", raw)
    assert match
    origins = set(match.group(1).split(","))
    assert {
        "http://localhost:3003",
        "http://localhost:80",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    } <= origins


def test_setup_writes_docker_env_and_drops_8002():
    text = SETUP.read_text()
    assert 'ENV_FILE="docker/.env"' in text
    assert 'cp .env.example "$ENV_FILE"' in text
    assert "localhost:8002" not in text
    assert "http://localhost:3000/api" in text


def test_guides_copy_env_into_docker_folder():
    assert "cp .env.example docker/.env" in GUIDE.read_text()
    assert "`docker/.env`" in (REPO / "docker" / "README.md").read_text()


def _enable_flags_read_by_main():
    text = (REPO / "backend" / "main.py").read_text()
    return set(re.findall(r"os\.environ\.get\(\s*[\"'](ENABLE_[A-Z0-9_]+)[\"']", text))


def test_analysis_capacity_settings_reach_backend():
    # The guide says to raise FLOWDECK_ANALYSIS_WORKERS, but compose once left
    # it out, so Docker users always got analysis_executor.py's defaults.
    names = _backend_env_names()
    assert "FLOWDECK_ANALYSIS_WORKERS" in names
    assert "FLOWDECK_ANALYSIS_QUEUE_SIZE" in names


def test_every_enable_flag_in_main_reaches_backend():
    flags = _enable_flags_read_by_main()
    assert flags, "expected main.py to read at least one ENABLE_* flag"
    missing = flags - _backend_env_names()
    assert not missing, f"ENABLE_* flags not passed through compose.yml: {sorted(missing)}"
