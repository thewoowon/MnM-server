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
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")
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


async def google_auth(request: Request, db: Session):
    # TODO(security): 현재는 요청 본문의 email만으로 로그인시킨다 (검증 없음).
    # 앱 1.0.2가 id_token을 보내기 시작하면, 여기서 Google id_token을 검증하고
    # email-only 요청은 거부하도록 바꿔야 한다.
    try:
        data = await request.json()

        email = data.get("email")

        if not email:
            raise HTTPException(status_code=400, detail="Email is missing in token")

        # 사용자 조회 또는 생성
        user = db.query(User).filter(User.email == email).first()

        if not user:
            # 새로운 사용자 생성
            user = create_user(
                db=db,
                user=UserCreate(
                    name=data.get("name", "Unknown"),
                    email=email,
                    profile_pic=data.get("photoUrl",DEFAULT_PROFILE_PIC),
                    provider="google",
                    provider_id=data.get("sub", ""),
                ),
            )

        # 토큰 생성
        access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
        refresh_token_expires = timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)

        access_token = create_access_token(
            data={"sub": user.email, "user_id": user.id},
            expires_delta=access_token_expires,
        )

        refresh_token = create_refresh_token(
            data={"sub": user.email, "user_id": user.id},
            expires_delta=refresh_token_expires,
        )

        # Refresh Token을 DB에 저장
        existing_token = db.query(Token).filter(Token.user_id == user.id).first()
        if existing_token:
            existing_token.refresh_token = refresh_token
            existing_token.is_active = True
        else:
            new_token = Token(
                user_id=user.id, refresh_token=refresh_token, is_active=True
            )
            db.add(new_token)
        db.commit()

        # 사용자 데이터 및 토큰 반환
        user_data = {
            "id": user.id,
            "name": user.name,
            "email": user.email,
            "profile_pic": user.profile_pic,
            "provider": user.provider,
        }

        # RN 앱 형식에 맞게 헤더로 토큰 반환
        return JSONResponse(
            content={"user": user_data},
            status_code=200,
            headers={
                "Authorization": f"Bearer {access_token}",
                "RefreshToken": f"RefreshToken {refresh_token}",
            },
        )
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

        if not user:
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

        # Generate tokens
        access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
        refresh_token_expires = timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)

        access_token = create_access_token(
            data={"sub": user.email, "user_id": user.id},
            expires_delta=access_token_expires,
        )

        refresh_token = create_refresh_token(
            data={"sub": user.email, "user_id": user.id},
            expires_delta=refresh_token_expires,
        )

        # Save refresh token to database
        existing_token = db.query(Token).filter(Token.user_id == user.id).first()
        if existing_token:
            existing_token.refresh_token = refresh_token
            existing_token.is_active = True
        else:
            new_token = Token(
                user_id=user.id, refresh_token=refresh_token, is_active=True
            )
            db.add(new_token)
        db.commit()

        # Return user data and tokens
        user_data = {
            "id": user.id,
            "name": user.name,
            "email": user.email,
            "profile_pic": user.profile_pic,
            "provider": user.provider,
        }

        # Return tokens in headers (matching Google auth format)
        return JSONResponse(
            content={"user": user_data},
            status_code=200,
            headers={
                "Authorization": f"Bearer {access_token}",
                "RefreshToken": f"RefreshToken {refresh_token}",
            },
        )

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
