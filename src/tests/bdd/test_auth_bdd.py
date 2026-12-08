import asyncio
import functools
import os
import uuid
import pytest
import httpx
from pytest_bdd import scenarios, given, when, then
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

scenarios("auth_lifecycle.feature")

APP_URL = os.getenv("APP_URL", "http://localhost:8001")
TEST_DB_URL = os.getenv(
    "TEST_DB_URL",
    "postgresql+asyncpg://postgres:1234@localhost:5438/adverts_db",
)

# Учетные данные читаются строго из переменных окружения / GitHub Secrets
BASE_EMAIL = os.environ["TEST_USER_EMAIL"]
INITIAL_PASSWORD = os.environ["TEST_USER_PASSWORD"]
UPDATED_PASSWORD = os.environ["TEST_USER_NEW_PASSWORD"]


def async_step(fn):
    """Обертка для запуска async def шагов внутри pytest-bdd."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


async def _delete_user_from_db(user_id: str) -> None:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.execute(
            text("DELETE FROM adv_uuid.profiles WHERE id = :uid"),
            {"uid": user_id},
        )
    await engine.dispose()


@pytest.fixture
def context():
    return {}


@pytest.fixture(autouse=True)
def managed_technical_user(context):
    """
    Создание уникального технического пользователя перед каждым сценарием
    и его гарантированная утилизация (удаление из БД) после завершения.
    """
    suffix = uuid.uuid4().hex[:8]
    local, domain = BASE_EMAIL.split("@")
    email = f"{local}_{suffix}@{domain}"
    username = f"tech_{suffix}"

    context["email"] = email
    context["username"] = username
    context["password"] = INITIAL_PASSWORD
    context["new_password"] = UPDATED_PASSWORD
    context["user_id"] = None

    yield

    if context.get("user_id"):
        asyncio.run(_delete_user_from_db(str(context["user_id"])))


@given("технический пользователь зарегистрирован в системе")
@async_step
async def register_technical_user(context):
    async with httpx.AsyncClient(base_url=APP_URL, timeout=15.0) as client:
        resp = await client.post(
            "/api/v1/users/register",
            json={
                "username": context["username"],
                "email": context["email"],
                "full_name": "BDD Technical User",
                "phone": "+79990000001",
                "password": context["password"],
                "rep_password": context["password"],
            },
        )
    assert resp.status_code == 201, f"Ошибка создания тех. пользователя: {resp.text}"
    context["user_id"] = resp.json()["id"]


@when("пользователь вводит корректные логин и пароль на этапе 1")
@async_step
async def login_step1_valid(context):
    async with httpx.AsyncClient(base_url=APP_URL, timeout=15.0) as client:
        resp = await client.post(
            "/api/v2/auth/login",
            json={"email": context["email"], "password": context["password"]},
        )
    context["last_response"] = resp
    context["otp_code"] = resp.headers.get("X-Test-OTP")


@then("система запрашивает код подтверждения 2FA")
def check_2fa_requested(context):
    resp = context["last_response"]
    assert resp.status_code == 202, f"Ожидался статус 202, получено {resp.status_code}: {resp.text}"
    assert resp.json()["status"] == "2fa_required"
    assert context["otp_code"] is not None


@when("пользователь вводит полученный одноразовый код 2FA")
@async_step
async def submit_2fa_code(context):
    async with httpx.AsyncClient(base_url=APP_URL, timeout=15.0) as client:
        resp = await client.post(
            "/api/v2/auth/verify-2fa",
            json={"email": context["email"], "code": context["otp_code"]},
        )
    context["last_response"] = resp


@then("система выдает валидный JWT токен доступа")
def check_jwt_issued(context):
    resp = context["last_response"]
    assert resp.status_code == 200, f"2FA не пройдена: {resp.text}"
    token = resp.json().get("access_token")
    assert token
    context["access_token"] = token


@when("авторизованный пользователь выполняет плановую смену пароля")
@async_step
async def change_password_step(context):
    async with httpx.AsyncClient(base_url=APP_URL, timeout=15.0) as client:
        resp = await client.post(
            "/api/v2/auth/change-password",
            headers={"Authorization": f"Bearer {context['access_token']}"},
            json={
                "old_password": context["password"],
                "new_password": context["new_password"],
                "confirm_password": context["new_password"],
            },
        )
    assert resp.status_code == 200, f"Ошибка смены пароля: {resp.text}"


@then("пароль успешно изменен и вход по новому паролю с 2FA проходит успешно")
@async_step
async def login_with_new_password(context):
    async with httpx.AsyncClient(base_url=APP_URL, timeout=15.0) as client:
        step1 = await client.post(
            "/api/v2/auth/login",
            json={"email": context["email"], "password": context["new_password"]},
        )
        assert step1.status_code == 202, f"Ошибка этапа 1 с новым паролем: {step1.text}"
        otp = step1.headers["X-Test-OTP"]

        step2 = await client.post(
            "/api/v2/auth/verify-2fa",
            json={"email": context["email"], "code": otp},
        )
        assert step2.status_code == 200, f"Ошибка этапа 2 с новым паролем: {step2.text}"
        assert step2.json().get("access_token")


@when("пользователь 3 раза подряд вводит неверный пароль")
@async_step
async def fail_login_three_times(context):
    async with httpx.AsyncClient(base_url=APP_URL, timeout=15.0) as client:
        for _ in range(3):
            resp = await client.post(
                "/api/v2/auth/login",
                json={"email": context["email"], "password": "WrongPassword!"},
            )
            context["last_response"] = resp


@then("учетная запись пользователя блокируется")
def check_account_locked(context):
    assert context["last_response"].status_code == 423


@then("попытка входа даже с верным паролем отклоняется из-за блокировки")
@async_step
async def check_valid_password_rejected_while_locked(context):
    async with httpx.AsyncClient(base_url=APP_URL, timeout=15.0) as client:
        resp = await client.post(
            "/api/v2/auth/login",
            json={"email": context["email"], "password": context["password"]},
        )
    assert resp.status_code == 423


@when("пользователь запрашивает код восстановления доступа и подтверждает разблокировку")
@async_step
async def unlock_account_flow(context):
    async with httpx.AsyncClient(base_url=APP_URL, timeout=15.0) as client:
        req_resp = await client.post(
            "/api/v2/auth/unlock-request",
            json={"email": context["email"]},
        )
        assert req_resp.status_code == 202, f"Ошибка запроса восстановления: {req_resp.text}"
        rec_code = req_resp.headers["X-Test-Recovery-Code"]

        conf_resp = await client.post(
            "/api/v2/auth/unlock-confirm",
            json={"email": context["email"], "recovery_code": rec_code},
        )
        context["last_response"] = conf_resp


@then("блокировка с учетной записи снята")
def check_unlocked(context):
    assert context["last_response"].status_code == 200


@then("пользователь может снова войти с верным паролем и кодом 2FA")
@async_step
async def login_after_unlock(context):
    async with httpx.AsyncClient(base_url=APP_URL, timeout=15.0) as client:
        step1 = await client.post(
            "/api/v2/auth/login",
            json={"email": context["email"], "password": context["password"]},
        )
        assert step1.status_code == 202
        otp = step1.headers["X-Test-OTP"]

        step2 = await client.post(
            "/api/v2/auth/verify-2fa",
            json={"email": context["email"], "code": otp},
        )
        assert step2.status_code == 200
        assert step2.json().get("access_token")
