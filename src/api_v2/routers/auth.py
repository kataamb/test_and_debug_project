import os
from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel

from api_v2.dependencies import get_service_locator
from core.create_jwt import get_current_user
from service_locator import ServiceLocator
from services.auth_2f_service import (
    AccountLockedError,
    TooManyAttemptsError,
    InvalidAuthInputError,
)

api_v2_router_auth = APIRouter(prefix="/auth", tags=["Auth v2 (2FA)"])


class LoginStep1Request(BaseModel):
    email: str
    password: str


class LoginStep1Response(BaseModel):
    status: str = "2fa_required"
    message: str


class Verify2FARequest(BaseModel):
    email: str
    code: str


class TokenV2Response(BaseModel):
    access_token: str
    token_type: str = "Bearer"


class UnlockRequest(BaseModel):
    email: str


class UnlockConfirmRequest(BaseModel):
    email: str
    recovery_code: str


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str
    confirm_password: str


@api_v2_router_auth.post(
    "/login",
    response_model=LoginStep1Response,
    status_code=status.HTTP_202_ACCEPTED,
)
async def login_step1(
    data: LoginStep1Request,
    response: Response,
    locator: ServiceLocator = Depends(get_service_locator),
):
    try:
        otp_code = await locator.auth_v2_service().initiate_login(data.email, data.password)
        # В тестовом/dev режиме отдаем OTP в заголовке для удобства автотестов без внешнего SMTP
        if os.getenv("APP_ENV", "test") == "test":
            response.headers["X-Test-OTP"] = otp_code
        return LoginStep1Response(message="2FA verification code sent to email")
    except (AccountLockedError, TooManyAttemptsError) as e:
        raise HTTPException(status_code=status.HTTP_423_LOCKED, detail=str(e))
    except InvalidAuthInputError as e:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(e))


@api_v2_router_auth.post("/verify-2fa", response_model=TokenV2Response)
async def verify_2fa(
    data: Verify2FARequest,
    locator: ServiceLocator = Depends(get_service_locator),
):
    try:
        token = await locator.auth_v2_service().verify_2fa(data.email, data.code)
        return TokenV2Response(access_token=token)
    except (AccountLockedError, TooManyAttemptsError) as e:
        raise HTTPException(status_code=status.HTTP_423_LOCKED, detail=str(e))
    except InvalidAuthInputError as e:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(e))


@api_v2_router_auth.post("/unlock-request", status_code=status.HTTP_202_ACCEPTED)
async def request_unlock(
    data: UnlockRequest,
    response: Response,
    locator: ServiceLocator = Depends(get_service_locator),
):
    try:
        recovery_code = await locator.auth_v2_service().request_unlock(data.email)
        if os.getenv("APP_ENV", "test") == "test":
            response.headers["X-Test-Recovery-Code"] = recovery_code
        return {"status": "recovery_sent", "message": "Recovery code sent to email"}
    except InvalidAuthInputError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))


@api_v2_router_auth.post("/unlock-confirm")
async def confirm_unlock(
    data: UnlockConfirmRequest,
    locator: ServiceLocator = Depends(get_service_locator),
):
    try:
        await locator.auth_v2_service().confirm_unlock(data.email, data.recovery_code)
        return {"status": "unlocked", "message": "Account unlocked successfully"}
    except InvalidAuthInputError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@api_v2_router_auth.post("/change-password")
async def change_password(
    data: ChangePasswordRequest,
    locator: ServiceLocator = Depends(get_service_locator),
    current_user: dict = Depends(get_current_user),
):
    try:
        await locator.auth_v2_service().change_password(
            user_id=current_user["id"],
            email=current_user["email"],
            old_password=data.old_password,
            new_password=data.new_password,
            confirm_password=data.confirm_password,
        )
        return {"status": "password_changed", "message": "Password updated successfully"}
    except InvalidAuthInputError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
