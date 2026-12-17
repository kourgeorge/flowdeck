from pathlib import Path

DOCS = Path(__file__).resolve().parents[2] / "docs"


def test_every_uvicorn_command_in_code_blocks_sets_log_config():
    # Without --log-config the token-redaction filter is not attached and
    # 7-day WebSocket login tokens end up in uvicorn's access log.
    missing = []
    for md in sorted(DOCS.glob("*.md")):
        in_block = False
        for n, line in enumerate(md.read_text().splitlines(), 1):
            if line.lstrip().startswith("```"):
                in_block = not in_block
                continue
            if in_block and "uvicorn main:app" in line and "--log-config" not in line:
                missing.append(f"{md.name}:{n}")
    assert not missing, missing


def _backend_unit_blocks():
    root = DOCS.parent
    blocks = {"template": (root / "scripts" / "flowdeck-backend.service").read_text()}
    for name in ("DEPLOYMENT.md", "DEPLOYMENT_UBUNTU.md"):
        text = (DOCS / name).read_text()
        found = [
            b for b in text.split("```")
            if "[Service]" in b and "uvicorn main:app" in b
        ]
        assert len(found) == 1, name
        blocks[name] = found[0]
    return blocks


def test_backend_units_match_template_limits_and_restart():
    # T-485: the default 1024 open-file limit took production down.
    for name, block in _backend_unit_blocks().items():
        lines = [l.strip() for l in block.splitlines()]
        for want in ("LimitNOFILE=65536", "Restart=always", "TimeoutStopSec=30",
                     "KillMode=control-group"):
            assert want in lines, f"{name} lacks {want}"
