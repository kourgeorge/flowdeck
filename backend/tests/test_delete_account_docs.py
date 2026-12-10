"""DELETE /api/auth/account must be documented with its body and error answers.

The spec used to list only 204 and 422 and SKILL.md showed the request with
no body, so a caller following the docs got 422 and never heard of the 409
guard (analysis/chat still running, last administrator).
"""

import re
import sys
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")
BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

import main

OP = main.app.openapi()["paths"]["/api/auth/account"]["delete"]


def test_openapi_lists_every_answer():
    assert {"204", "400", "401", "403", "409", "422"} <= set(OP["responses"])


def test_openapi_error_answers_have_examples():
    for code in ("400", "401", "403", "409"):
        example = OP["responses"][code]["content"]["application/json"]["example"]
        assert example["detail"]


def test_openapi_body_is_required():
    assert OP["requestBody"]["required"] is True


def test_skill_md_delete_section_mentions_password_and_409():
    text = (BACKEND / "SKILL.md").read_text()
    match = re.search(r"### Delete account\n(.*?)\n##", text, re.S)
    assert match, "Delete account section not found"
    section = match.group(1)
    assert "password" in section
    assert "409" in section
    assert "-d '" in section
