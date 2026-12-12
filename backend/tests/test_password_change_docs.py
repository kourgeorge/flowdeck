"""PATCH /api/me docs must say a password change signs out older login tokens (T-312).

Since T-307 the token that changed the password stops working and the reply
carries a fresh access_token. Scripts that followed the old docs kept using
the old token and got 401 on their next call.
"""

import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
sys.path.insert(0, str(BACKEND))

import api_docs


def _update_profile_section() -> str:
    text = (BACKEND / "SKILL.md").read_text()
    match = re.search(r"### Update profile\n(.*?)\n###", text, re.S)
    assert match, "Update profile section not found"
    return match.group(1)


def test_skill_md_shows_access_token_in_reply():
    assert '"access_token"' in _update_profile_section()


def test_skill_md_says_older_tokens_stop_working():
    section = _update_profile_section()
    assert "401" in section
    assert "including the one used for this" in section
    assert "API keys keep working" in section
    assert '"access_token": null' in section


def test_api_docs_intro_mentions_fresh_token():
    assert "signs out every JWT made before the change" in api_docs.API_DESCRIPTION
    assert "access_token" in api_docs.API_DESCRIPTION


def test_api_key_doc_mentions_fresh_token():
    text = (REPO / "docs" / "API_KEY_AUTHENTICATION.md").read_text()
    line = next(l for l in text.splitlines() if l.startswith("- `PATCH /api/me`"))
    assert "401" in line and "access_token" in line


def test_api_docs_jwt_lifetime_mentions_password_change():
    assert "or earlier, when the password is changed" in api_docs.API_DESCRIPTION


def test_api_docs_401_section_points_to_password_change():
    text = api_docs.API_DESCRIPTION
    section = text.split("### Why a 401 is ambiguous", 1)[1].split("###", 1)[0]
    assert "password change" in section
