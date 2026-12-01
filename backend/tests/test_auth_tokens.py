import base64
import json
import time

import jwt as pyjwt

import auth


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _claims(delta=3600):
    return {"sub": "user-1", "exp": int(time.time()) + delta}


def test_round_trip():
    assert auth.decode_token(auth.create_access_token("user-42")) == "user-42"


def test_expired_token_rejected():
    token = pyjwt.encode(_claims(-60), auth.JWT_SECRET, algorithm="HS256")
    assert auth.decode_token(token) is None


def test_tampered_token_rejected():
    token = auth.create_access_token("user-1")
    head, payload, sig = token.split(".")
    forged = _b64(json.dumps({"sub": "admin", "exp": int(time.time()) + 3600}).encode())
    assert auth.decode_token(f"{head}.{forged}.{sig}") is None


def test_alg_none_rejected():
    head = _b64(json.dumps({"alg": "none", "typ": "JWT"}).encode())
    body = _b64(json.dumps(_claims()).encode())
    assert auth.decode_token(f"{head}.{body}.") is None


def test_wrong_algorithm_rejected():
    token = pyjwt.encode(_claims(), auth.JWT_SECRET, algorithm="HS512")
    assert auth.decode_token(token) is None


def test_garbage_rejected():
    assert auth.decode_token("not-a-token") is None


def test_token_from_old_code_path_still_decodes():
    # Built by hand the way python-jose did: compact JSON, HS256, sub + exp.
    import hashlib
    import hmac

    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64(json.dumps(_claims(), separators=(",", ":")).encode())
    sig = hmac.new(auth.JWT_SECRET.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    assert auth.decode_token(f"{head}.{body}.{_b64(sig)}") == "user-1"
