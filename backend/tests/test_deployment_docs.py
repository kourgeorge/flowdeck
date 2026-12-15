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
