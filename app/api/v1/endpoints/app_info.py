"""
앱 버전 정보 (강제 업데이트용).

앱은 시작할 때 이 값을 조회해서, 자기 버전이 min_version 보다 낮으면
업데이트 안내를 띄우고 스토어로 보낸다. 값은 Railway 환경변수로 바꾼다
(코드 배포 없이 강제 업데이트를 켤 수 있음).
"""
import os

from fastapi import APIRouter

router = APIRouter()

ANDROID_PACKAGE = "com.lululala.mnm"
IOS_APP_STORE_ID = "6755650023"


def _platform_info(prefix: str, default_store_url: str) -> dict:
    return {
        # 이 버전 미만은 사용 불가 (업데이트 필수)
        "min_version": os.getenv(f"{prefix}_MIN_APP_VERSION", "0.0.0"),
        "store_url": os.getenv(f"{prefix}_STORE_URL", default_store_url),
    }


@router.get("/version")
def app_version():
    return {
        "ios": _platform_info(
            "IOS", f"https://apps.apple.com/app/id{IOS_APP_STORE_ID}"
        ),
        "android": _platform_info(
            "ANDROID",
            f"https://play.google.com/store/apps/details?id={ANDROID_PACKAGE}",
        ),
    }
