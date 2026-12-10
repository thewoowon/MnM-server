from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from app.services.user_service import create_user
from app.core.security import decode_token
import requests
import jwt
from datetime import datetime, timedelta, timezone
from settings import (
    DEFAULT_PROFILE_PIC,
    GOOGLE_TOKEN_INFO_URL,
    ACCESS_TOKEN_EXPIRE_MINUTES,
    REFRESH_TOKEN_EXPIRE_DAYS,
)
from app.models.user import User
from app.schemas.user import UserCreate
from app.models.token import Token
import os
import base64
import json
import logging
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization

logger = logging.getLogger(__name__)

JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY")
JWT_ALGORITHM = os.getenv("JWT_ALGORITHM")
GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")
# id_token의 aud로 허용할 OAuth client id (iOS, Android). 공개값이며 앱 바이너리에도 포함됨.
GOOGLE_CLIENT_IDS = [
    c.strip()
    for c in os.getenv(
        "GOOGLE_CLIENT_IDS",
        "713683694099-ufm73jvspgq56394lat5cmce9tdq3tgd.apps.googleusercontent.com,"
        "713683694099-t5qt2u9qrhdsg5a3uvg6e5mqq0miupf5.apps.googleusercontent.com",
    ).split(",")
    if c.strip()
]


def allow_legacy_google_login() -> bool:
    """email-only 구글 로그인(1.0.1 이하 앱) 허용 여부. 새 앱 보급 후 false로 전환."""
    return os.getenv("ALLOW_LEGACY_GOOGLE_LOGIN", "true").lower() == "true"
APPLE_PUBLIC_KEYS_URL = "https://appleid.apple.com/auth/keys"
# iOS 앱의 실제 bundle id. Apple identity token의 aud(audience)와 일치해야 한다.
APPLE_BUNDLE_ID = os.getenv("APPLE_BUNDLE_ID", "com.lululala.mnm")


def create_access_token(data: dict, expires_delta: timedelta):
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + expires_delta
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)
    return encoded_jwt


def create_refresh_token(data: dict, expires_delta: timedelta):
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + expires_delta
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)
    return encoded_jwt


def issue_login_response(db: Session, user: User, is_new_user: bool) -> JSONResponse:
    """access/refresh 토큰을 발급·저장하고, RN 앱 형식(헤더)으로 응답한다."""
    access_token = create_access_token(
        data={"sub": user.email, "user_id": user.id},
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    refresh_token = create_refresh_token(
        data={"sub": user.email, "user_id": user.id},
        expires_delta=timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS),
    )

    existing_token = db.query(Token).filter(Token.user_id == user.id).first()
    if existing_token:
        existing_token.refresh_token = refresh_token
        existing_token.is_active = True
    else:
        db.add(Token(user_id=user.id, refresh_token=refresh_token, is_active=True))
    db.commit()

    user_data = {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "profile_pic": user.profile_pic,
        "provider": user.provider,
    }

    return JSONResponse(
        # is_new_user: 앱이 /users/verify 없이 회원가입 화면 이동 여부를 판단하는 용도
        content={"user": user_data, "is_new_user": is_new_user},
        status_code=200,
        headers={
            "Authorization": f"Bearer {access_token}",
            "RefreshToken": f"RefreshToken {refresh_token}",
        },
    )


def verify_google_id_token(id_token: str) -> dict:
    """
    Google id_token의 서명(Google 공개키), aud(우리 앱 client id), iss, 만료를 검증한다.
    """
    try:
        signing_key = _google_jwks_client().get_signing_key_from_jwt(id_token)
        claims = jwt.decode(
            id_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=GOOGLE_CLIENT_IDS,
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=400, detail="Google token has expired")
    except Exception as e:
        logger.warning("google token verify failed: %s", type(e).__name__)
        raise HTTPException(status_code=400, detail="Invalid Google token")

    if claims.get("iss") not in GOOGLE_ISSUERS:
        raise HTTPException(status_code=400, detail="Invalid Google token")
    if not claims.get("email") or not claims.get("email_verified"):
        raise HTTPException(status_code=400, detail="Google email is not verified")
    if not claims.get("sub"):
        raise HTTPException(status_code=400, detail="Invalid Google token")
    return claims


_jwks_client = None


def _google_jwks_client() -> jwt.PyJWKClient:
    # 공개키를 캐시해서 매 로그인마다 Google에 요청하지 않도록 한다.
    global _jwks_client
    if _jwks_client is None:
        _jwks_client = jwt.PyJWKClient(GOOGLE_JWKS_URL)
    return _jwks_client


def find_google_user(db: Session, google_sub: str, email: str):
    user = (
        db.query(User)
        .filter(User.provider == "google", User.provider_id == google_sub)
        .first()
    )
    if user:
        return user
    user = db.query(User).filter(User.email == email).first()
    if user and user.provider == "google" and not user.provider_id:
        # 예전 email-only 방식으로 가입한 사용자: 이번에 검증된 Google ID를 연결해 둔다
        user.provider_id = google_sub
        db.commit()
    return user


async def google_auth(request: Request, db: Session):
    try:
        data = await request.json()
        id_token = data.get("id_token")

        if id_token:
            # 1.0.2 이후 앱: Google이 서명한 id_token을 검증하고 그 안의 값만 사용
            claims = verify_google_id_token(id_token)
            email = claims["email"]
            user = find_google_user(db, claims["sub"], email)
            is_new_user = user is None
            if is_new_user:
                user = create_user(
                    db=db,
                    user=UserCreate(
                        name=claims.get("name") or "Unknown",
                        email=email,
                        profile_pic=claims.get("picture") or DEFAULT_PROFILE_PIC,
                        provider="google",
                        provider_id=claims["sub"],
                    ),
                )
            return issue_login_response(db, user, is_new_user)

        # 1.0.1 이하 앱: 검증 없이 email만 보낸다.
        # 보안상 위험하므로 새 앱 보급 후 ALLOW_LEGACY_GOOGLE_LOGIN=false 로 차단한다.
        if not allow_legacy_google_login():
            raise HTTPException(
                status_code=426,
                detail="앱을 최신 버전으로 업데이트해주세요.",
            )

        email = data.get("email")
        if not email:
            raise HTTPException(status_code=400, detail="Email is missing in token")

        user = db.query(User).filter(User.email == email).first()
        is_new_user = user is None
        if is_new_user:
            user = create_user(
                db=db,
                user=UserCreate(
                    name=data.get("name", "Unknown"),
                    email=email,
                    profile_pic=data.get("photoUrl", DEFAULT_PROFILE_PIC),
                    provider="google",
                    provider_id=data.get("sub", ""),
                ),
            )
        return issue_login_response(db, user, is_new_user)

    except HTTPException:
        raise
    except Exception as e:
        logger.warning("auth error: %s", type(e).__name__)
        raise HTTPException(status_code=400, detail="Invalid token")


def verify_apple_identity_token(identity_token: str):
    """
    Verify Apple's identity token and extract user information
    """
    try:
        # Decode the token header to get the key ID (kid)
        unverified_header = jwt.get_unverified_header(identity_token)
        kid = unverified_header.get("kid")
        alg = unverified_header.get("alg")

        if not kid or not alg:
            raise HTTPException(status_code=400, detail="Invalid token header")

        # Fetch Apple's public keys
        response = requests.get(APPLE_PUBLIC_KEYS_URL)
        apple_keys = response.json().get("keys", [])

        # Find the matching public key
        public_key = None
        for key in apple_keys:
            if key.get("kid") == kid:
                # Convert JWK to PEM format
                n = int.from_bytes(
                    base64.urlsafe_b64decode(key["n"] + "=="), byteorder="big"
                )
                e = int.from_bytes(
                    base64.urlsafe_b64decode(key["e"] + "=="), byteorder="big"
                )
                public_numbers = RSAPublicNumbers(e, n)
                public_key_obj = public_numbers.public_key(default_backend())
                public_key = public_key_obj.public_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PublicFormat.SubjectPublicKeyInfo,
                )
                break

        if not public_key:
            raise HTTPException(status_code=400, detail="Public key not found")

        # Verify and decode the token
        decoded_token = jwt.decode(
            identity_token,
            public_key,
            algorithms=[alg],
            audience=APPLE_BUNDLE_ID,
            issuer="https://appleid.apple.com",
        )

        return decoded_token

    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=400, detail="Apple token has expired")
    except jwt.InvalidTokenError as e:
        logger.warning("auth error: %s", type(e).__name__)
        raise HTTPException(status_code=400, detail="Invalid Apple token")
    except Exception as e:
        logger.warning("auth error: %s", type(e).__name__)
        raise HTTPException(status_code=400, detail="Failed to verify Apple token")


def find_apple_user(db: Session, apple_user_id: str, token_email: str | None):
    """
    검증된 Apple 토큰 값으로만 사용자를 찾는다.
    1) Apple 고유 ID(sub)로 조회 — 가장 확실한 식별자
    2) 없으면 토큰에 담긴(Apple이 검증한) email로 조회
    """
    user = (
        db.query(User)
        .filter(User.provider == "apple", User.provider_id == apple_user_id)
        .first()
    )
    if user:
        return user
    if token_email:
        return db.query(User).filter(User.email == token_email).first()
    return None


async def apple_auth(request: Request, db: Session):
    """
    Apple Sign In authentication
    """
    try:
        data = await request.json()

        identity_token = data.get("identityToken")
        # 요청 본문의 email은 신뢰하지 않는다 (누구나 임의 값을 넣을 수 있음).
        # 계정 식별에는 Apple이 서명한 identity token의 sub / email만 사용한다.
        name = data.get("name")

        if not identity_token:
            raise HTTPException(
                status_code=400, detail="Identity token is required"
            )

        # Verify Apple's identity token
        decoded_token = verify_apple_identity_token(identity_token)

        token_email = decoded_token.get("email")
        apple_user_id = decoded_token.get("sub")

        if not apple_user_id:
            raise HTTPException(status_code=400, detail="Invalid Apple token")

        user = find_apple_user(db, apple_user_id, token_email)
        is_new_user = user is None

        if is_new_user:
            if not token_email:
                raise HTTPException(
                    status_code=400, detail="Email not found in Apple token"
                )
            user = create_user(
                db=db,
                user=UserCreate(
                    name=name or "Apple User",
                    email=token_email,
                    profile_pic=DEFAULT_PROFILE_PIC,
                    provider="apple",
                    provider_id=apple_user_id,
                ),
            )

        return issue_login_response(db, user, is_new_user)

    except HTTPException as e:
        raise e
    except Exception as e:
        logger.warning("auth error: %s", type(e).__name__)
        raise HTTPException(status_code=400, detail="Apple authentication failed")


async def refresh_token_func(request: Request, db: Session):
    try:
        # Request Body에서 refreshToken 추출
        data = await request.json()
        refresh_token = data.get("refreshToken")

        if not refresh_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Refresh token is required",
            )

        # Refresh Token 디코딩 및 검증
        try:
            payload = jwt.decode(
                refresh_token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM]
            )
        except jwt.ExpiredSignatureError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Refresh token has expired",
            )
        except jwt.InvalidTokenError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid refresh token",
            )

        user_id = payload.get("user_id")
        email = payload.get("sub")

        if user_id is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid refresh token",
            )

        # DB에서 refresh_token 조회
        token_obj = (
            db.query(Token)
            .filter(Token.user_id == user_id, Token.refresh_token == refresh_token)
            .first()
        )

        if not token_obj:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid refresh token",
            )

        if not token_obj.is_active:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Inactive refresh token",
            )

        # 새로운 Access Token & Refresh Token 발급
        access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
        refresh_token_expires = timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)

        new_access_token = create_access_token(
            data={"sub": email, "user_id": user_id}, expires_delta=access_token_expires
        )
        new_refresh_token = create_refresh_token(
            data={"sub": email, "user_id": user_id},
            expires_delta=refresh_token_expires,
        )

        # DB의 refresh_token 업데이트
        token_obj.refresh_token = new_refresh_token
        db.commit()

        # RN 앱 형식에 맞게 헤더로 반환
        return JSONResponse(
            content={"message": "Token refreshed successfully"},
            status_code=200,
            headers={
                "Authorization": f"Bearer {new_access_token}",
                "RefreshToken": f"RefreshToken {new_refresh_token}",
            },
        )

    except HTTPException as e:
        raise e
    except Exception as e:
        logger.warning("auth error: %s", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token",
        )
