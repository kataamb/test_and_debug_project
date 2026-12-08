from __future__ import annotations

import os
import random
import smtplib
import logging
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Dict, Any
from uuid import UUID

from abstract_repositories.iuser_repository import IUserRepository
from core.create_jwt import JWTManager

logger = logging.getLogger("uvicorn.error")

# Состояние в памяти (сохраняется между HTTP-запросами)
_SECURITY_STATE: Dict[str, Dict[str, Any]] = {}

MAX_FAILED_ATTEMPTS = 3
LOCK_DURATION_MINUTES = 15
OTP_TTL_MINUTES = 5


class AccountLockedError(Exception):
    pass


class TooManyAttemptsError(Exception):
    pass


class InvalidAuthInputError(Exception):
    pass


class AuthV2Service:
    def __init__(self, user_repo: IUserRepository):
        self.user_repo = user_repo

    def _get_state(self, email: str) -> Dict[str, Any]:
        return _SECURITY_STATE.setdefault(
            email,
            {
                "failed_attempts": 0,
                "locked_until": None,
                "otp_code": None,
                "otp_expires_at": None,
                "recovery_code": None,
            },
        )

    def _check_not_locked(self, state: Dict[str, Any]) -> None:
        locked_until = state.get("locked_until")
        if locked_until and datetime.now(timezone.utc) < locked_until:
            raise AccountLockedError("Account is locked due to too many failed attempts")
        if locked_until and datetime.now(timezone.utc) >= locked_until:
            state["locked_until"] = None
            state["failed_attempts"] = 0

    def _send_email_notification(self, to_email: str, subject: str, body: str) -> None:
        """
        Отправляет 2FA/recovery код на email через SMTP (если задан SMTP_HOST),
        либо логирует отправку (в тестовом/локальном окружении).
        """
        smtp_host = os.getenv("SMTP_HOST")
        if smtp_host:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = os.getenv("SMTP_FROM", "noreply@adverts.local")
            msg["To"] = to_email
            msg.set_content(body)
            with smtplib.SMTP(smtp_host, int(os.getenv("SMTP_PORT", "1025"))) as server:
                server.send_message(msg)
        logger.info(f"[2FA Email -> {to_email}] {subject}: {body}")

    async def initiate_login(self, email: str, password: str) -> str:
        """
        Шаг 1: Проверка пароля, контроль лимита попыток и генерация 2FA-кода.
        Возвращает сгенерированный 6-значный OTP-код.
        """
        state = self._get_state(email)
        self._check_not_locked(state)

        user = await self.user_repo.find_by_email(email)
        if not user or user.password != password:
            state["failed_attempts"] += 1
            if state["failed_attempts"] >= MAX_FAILED_ATTEMPTS:
                state["locked_until"] = datetime.now(timezone.utc) + timedelta(minutes=LOCK_DURATION_MINUTES)
                raise TooManyAttemptsError("Account locked after maximum failed login attempts")
            raise InvalidAuthInputError("Invalid email or password")

        # Пароль верный — сбрасываем счётчик и генерируем 6-значный OTP-код
        state["failed_attempts"] = 0
        otp_code = f"{random.randint(100000, 999999)}"
        state["otp_code"] = otp_code
        state["otp_expires_at"] = datetime.now(timezone.utc) + timedelta(minutes=OTP_TTL_MINUTES)

        self._send_email_notification(
            email,
            "Код подтверждения входа (2FA)",
            f"Ваш одноразовый код для входа: {otp_code}",
        )
        return otp_code

    async def verify_2fa(self, email: str, code: str) -> str:
        """
        Шаг 2: Проверка одноразового кода 2FA и выдача JWT-токена.
        """
        state = self._get_state(email)
        self._check_not_locked(state)

        expected_code = state.get("otp_code")
        expires_at = state.get("otp_expires_at")

        if not expected_code or not expires_at or datetime.now(timezone.utc) > expires_at:
            raise InvalidAuthInputError("2FA code expired or not requested")

        if code != expected_code:
            state["failed_attempts"] += 1
            if state["failed_attempts"] >= MAX_FAILED_ATTEMPTS:
                state["locked_until"] = datetime.now(timezone.utc) + timedelta(minutes=LOCK_DURATION_MINUTES)
                state["otp_code"] = None
                raise TooManyAttemptsError("Account locked after maximum failed 2FA attempts")
            raise InvalidAuthInputError("Invalid 2FA code")

        user = await self.user_repo.find_by_email(email)
        if not user:
            raise InvalidAuthInputError("User not found")

        # Успех — очищаем использованный OTP
        state["otp_code"] = None
        state["otp_expires_at"] = None
        state["failed_attempts"] = 0

        return JWTManager.create_access_token(
            {"sub": user.email, "id": str(user.id), "role": "authorized_user"}
        )

    async def request_unlock(self, email: str) -> str:
        """
        Запрос кода восстановления доступа для заблокированного пользователя.
        """
        user = await self.user_repo.find_by_email(email)
        if not user:
            raise InvalidAuthInputError("User not found")

        state = self._get_state(email)
        recovery_code = f"{random.randint(100000, 999999)}"
        state["recovery_code"] = recovery_code

        self._send_email_notification(
            email,
            "Восстановление доступа к аккаунту",
            f"Код для снятия блокировки: {recovery_code}",
        )
        return recovery_code

    async def confirm_unlock(self, email: str, recovery_code: str) -> bool:
        """
        Подтверждение разблокировки аккаунта по коду.
        """
        state = self._get_state(email)
        if not state.get("recovery_code") or state["recovery_code"] != recovery_code:
            raise InvalidAuthInputError("Invalid recovery code")

        state["locked_until"] = None
        state["failed_attempts"] = 0
        state["recovery_code"] = None
        return True

    async def change_password(
        self, user_id: UUID, email: str, old_password: str, new_password: str, confirm_password: str
    ) -> bool:
        """
        Плановая смена пароля авторизованного пользователя.
        """
        if new_password != confirm_password:
            raise InvalidAuthInputError("New passwords do not match")
        if new_password == old_password:
            raise InvalidAuthInputError("New password must differ from old password")

        user = await self.user_repo.find_by_email(email)
        if not user or user.password != old_password:
            raise InvalidAuthInputError("Old password is incorrect")

        return await self.user_repo.update_password(user_id, new_password)
