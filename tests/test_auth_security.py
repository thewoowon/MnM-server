"""
인증 보안 회귀 테스트.

Apple 공개키 조회(requests.get)를 테스트용 RSA 키로 바꿔치기해서,
실제 Apple 서버 없이 identity token 검증 흐름 전체를 검사한다.
"""
import base64
import os
import tempfile
import time

# app 모듈 import 전에 환경을 고정해야 한다 (모듈 로드 시점에 읽음).
_db_file = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_db_file.name}"
os.environ["JWT_SECRET_KEY"] = "test-secret"
os.environ["JWT_ALGORITHM"] = "HS256"
os.environ["APPLE_BUNDLE_ID"] = "com.lululala.mnm"

import jwt  # noqa: E402
import pytest  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db.base import Base  # noqa: E402
from app.db.session import SyncSessionLocal, sync_engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import User  # noqa: E402
from app.services import auth_service  # noqa: E402

KID = "test-kid"
_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _b64url_uint(n: int) -> str:
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


_pub = _private_key.public_key().public_numbers()
JWKS = {
    "keys": [
        {
            "kty": "RSA",
            "kid": KID,
            "alg": "RS256",
            "use": "sig",
            "n": _b64url_uint(_pub.n),
            "e": _b64url_uint(_pub.e),
        }
    ]
}


def apple_token(sub: str, email: str | None, aud: str = "com.lululala.mnm") -> str:
    claims = {
        "iss": "https://appleid.apple.com",
        "aud": aud,
        "sub": sub,
        "iat": int(time.time()),
        "exp": int(time.time()) + 600,
    }
    if email:
        claims["email"] = email
    return jwt.encode(claims, _private_key, algorithm="RS256", headers={"kid": KID})


class _FakeResponse:
    def json(self):
        return JWKS


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setattr(auth_service.requests, "get", lambda *a, **k: _FakeResponse())
    Base.metadata.drop_all(bind=sync_engine)
    Base.metadata.create_all(bind=sync_engine)
    yield


@pytest.fixture
def client():
    return TestClient(app)


def add_user(email: str, provider: str = "google", provider_id: str = "") -> int:
    db = SyncSessionLocal()
    try:
        u = User(name="victim", email=email, provider=provider, provider_id=provider_id)
        db.add(u)
        db.commit()
        return u.id
    finally:
        db.close()


def user_id_from_response(res) -> int:
    token = res.headers["authorization"].removeprefix("Bearer ")
    return jwt.decode(token, "test-secret", algorithms=["HS256"])["user_id"]


# --- Apple: 요청 본문 email로 남의 계정에 들어갈 수 없어야 한다 ---


def test_apple_body_email_cannot_take_over_other_account(client):
    victim_id = add_user("victim@example.com")

    # 공격자는 자기 Apple 계정으로 받은 정상 토큰 + 피해자 email을 본문에 넣는다
    token = apple_token(sub="attacker-sub", email="attacker@privaterelay.appleid.com")
    res = client.post(
        "/api/v1/auth/apple",
        json={"identityToken": token, "email": "victim@example.com"},
    )

    assert res.status_code == 200
    assert user_id_from_response(res) != victim_id
    assert res.json()["user"]["email"] == "attacker@privaterelay.appleid.com"


def test_apple_without_token_email_cannot_use_body_email(client):
    add_user("victim@example.com")

    token = apple_token(sub="attacker-sub", email=None)
    res = client.post(
        "/api/v1/auth/apple",
        json={"identityToken": token, "email": "victim@example.com"},
    )

    assert res.status_code == 400


# --- Apple: 정상 사용자는 계속 로그인되어야 한다 (기존 앱 호환) ---


def test_apple_existing_user_found_by_sub_even_without_email(client):
    uid = add_user("me@privaterelay.appleid.com", provider="apple", provider_id="my-sub")

    # 재로그인 시 Apple은 email을 안 줄 수 있다 → sub로 찾아야 한다
    res = client.post(
        "/api/v1/auth/apple", json={"identityToken": apple_token("my-sub", None)}
    )

    assert res.status_code == 200
    assert user_id_from_response(res) == uid


def test_apple_new_user_created_from_token_email(client):
    res = client.post(
        "/api/v1/auth/apple",
        json={"identityToken": apple_token("new-sub", "new@example.com"), "name": "새 사용자"},
    )

    assert res.status_code == 200
    assert res.json()["user"]["email"] == "new@example.com"
    assert res.json()["user"]["name"] == "새 사용자"


def test_apple_token_for_other_app_rejected(client):
    res = client.post(
        "/api/v1/auth/apple",
        json={"identityToken": apple_token("s", "a@b.com", aud="com.other.app")},
    )
    assert res.status_code == 400


def test_apple_forged_token_rejected(client):
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    forged = jwt.encode(
        {
            "iss": "https://appleid.apple.com",
            "aud": "com.lululala.mnm",
            "sub": "x",
            "email": "victim@example.com",
            "exp": int(time.time()) + 600,
        },
        other_key,
        algorithm="RS256",
        headers={"kid": KID},
    )
    res = client.post("/api/v1/auth/apple", json={"identityToken": forged})
    assert res.status_code == 400


# --- 이메일로 사용자 정보를 조회하는 공개 API는 없어야 한다 ---


def test_user_lookup_by_email_removed(client):
    add_user("victim@example.com")
    res = client.get("/api/v1/users/email/victim@example.com")
    assert res.status_code in (401, 404, 405)


# --- 서명 키/토큰이 로그에 찍히지 않아야 한다 ---


def test_secrets_not_logged(client, capsys, caplog):
    caplog.set_level("DEBUG")
    res = client.post(
        "/api/v1/auth/apple",
        json={"identityToken": apple_token("log-sub", "log@example.com")},
    )
    assert res.status_code == 200
    access = res.headers["authorization"].removeprefix("Bearer ")
    refresh = res.headers["refreshtoken"].removeprefix("RefreshToken ")

    out = capsys.readouterr().out + caplog.text
    assert "test-secret" not in out
    assert access not in out
    assert refresh not in out


# ===================== Google =====================

IOS_CLIENT_ID = "713683694099-ufm73jvspgq56394lat5cmce9tdq3tgd.apps.googleusercontent.com"


class _FakeJwksClient:
    class _Key:
        key = _private_key.public_key()

    def get_signing_key_from_jwt(self, token):
        return self._Key()


@pytest.fixture
def google_keys(monkeypatch):
    monkeypatch.setattr(auth_service, "_google_jwks_client", lambda: _FakeJwksClient())


def google_token(sub="g-sub", email="me@gmail.com", aud=IOS_CLIENT_ID, verified=True, key=None):
    claims = {
        "iss": "https://accounts.google.com",
        "aud": aud,
        "sub": sub,
        "email": email,
        "email_verified": verified,
        "name": "구글 사용자",
        "picture": "https://example.com/p.png",
        "iat": int(time.time()),
        "exp": int(time.time()) + 600,
    }
    return jwt.encode(claims, key or _private_key, algorithm="RS256", headers={"kid": KID})


def test_google_id_token_login_new_then_existing(client, google_keys):
    res = client.post("/api/v1/auth/google", json={"id_token": google_token()})
    assert res.status_code == 200
    assert res.json()["is_new_user"] is True
    assert res.json()["user"]["email"] == "me@gmail.com"
    first_id = user_id_from_response(res)

    res = client.post("/api/v1/auth/google", json={"id_token": google_token()})
    assert res.status_code == 200
    assert res.json()["is_new_user"] is False
    assert user_id_from_response(res) == first_id


def test_google_id_token_ignores_body_email(client, google_keys):
    victim_id = add_user("victim@example.com")
    res = client.post(
        "/api/v1/auth/google",
        json={"id_token": google_token(email="attacker@gmail.com"), "email": "victim@example.com"},
    )
    assert res.status_code == 200
    assert user_id_from_response(res) != victim_id


def test_google_legacy_user_linked_on_first_id_token_login(client, google_keys):
    uid = add_user("old@gmail.com", provider="google", provider_id="")
    res = client.post(
        "/api/v1/auth/google", json={"id_token": google_token(sub="old-sub", email="old@gmail.com")}
    )
    assert res.status_code == 200
    assert user_id_from_response(res) == uid
    db = SyncSessionLocal()
    assert db.get(User, uid).provider_id == "old-sub"
    db.close()


@pytest.mark.parametrize(
    "token_kwargs",
    [
        {"aud": "someone-else.apps.googleusercontent.com"},
        {"verified": False},
        {"key": rsa.generate_private_key(public_exponent=65537, key_size=2048)},
    ],
    ids=["wrong-audience", "unverified-email", "forged-signature"],
)
def test_google_bad_id_token_rejected(client, google_keys, token_kwargs):
    res = client.post("/api/v1/auth/google", json={"id_token": google_token(**token_kwargs)})
    assert res.status_code == 400


def test_google_legacy_email_login_still_works_by_default(client, monkeypatch):
    # 이미 배포된 1.0.1 앱 호환: 스위치를 끄기 전까지는 기존 방식 유지
    monkeypatch.delenv("ALLOW_LEGACY_GOOGLE_LOGIN", raising=False)
    res = client.post("/api/v1/auth/google", json={"email": "legacy@gmail.com"})
    assert res.status_code == 200


def test_google_legacy_email_login_blocked_when_switch_off(client, monkeypatch):
    victim_id = add_user("victim@example.com")
    monkeypatch.setenv("ALLOW_LEGACY_GOOGLE_LOGIN", "false")
    res = client.post("/api/v1/auth/google", json={"email": "victim@example.com"})
    assert res.status_code == 426
    assert "authorization" not in res.headers
    assert victim_id


# ===================== Diary =====================


def auth_header(user_id: int) -> dict:
    token = jwt.encode(
        {"sub": "u@example.com", "user_id": user_id, "exp": int(time.time()) + 600},
        "test-secret",
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


def test_diary_same_day_save_updates_content(client):
    uid = add_user("diary@example.com")
    h = auth_header(uid)
    body = {"content": "첫 번째", "diary_date": "2026-12-09"}
    assert client.post("/api/v1/diaries/", json=body, headers=h).status_code == 200

    body["content"] = "고쳐 쓴 내용"
    res = client.post("/api/v1/diaries/", json=body, headers=h)
    assert res.status_code == 200

    res = client.get("/api/v1/diaries/date/2026-12-09", headers=h)
    assert res.json()["content"] == "고쳐 쓴 내용"


# ===================== App version (강제 업데이트) =====================


def test_app_version_defaults_do_not_force_update(client, monkeypatch):
    monkeypatch.delenv("IOS_MIN_APP_VERSION", raising=False)
    res = client.get("/api/v1/app/version")
    assert res.status_code == 200
    assert res.json()["ios"]["min_version"] == "0.0.0"
    assert "com.lululala.mnm" in res.json()["android"]["store_url"]
    assert res.json()["ios"]["store_url"] == "https://apps.apple.com/app/id6755650023"


def test_app_version_from_env(client, monkeypatch):
    monkeypatch.setenv("IOS_MIN_APP_VERSION", "1.1.2")
    monkeypatch.setenv("IOS_STORE_URL", "https://apps.apple.com/app/id123")
    body = client.get("/api/v1/app/version").json()
    assert body["ios"] == {"min_version": "1.1.2", "store_url": "https://apps.apple.com/app/id123"}
