import os
import random
import uuid
from locust import HttpUser, LoadTestShape, between, task

PROFILE = os.getenv("PROFILE", "step")  # step | spike | stable
ERROR_RATE = float(os.getenv("ERROR_RATE", "0.0"))  # 0.0 | 0.1 | 0.2
STABLE_USERS = int(os.getenv("STABLE_USERS", "40"))
CATEGORY_ID = os.getenv("CATEGORY_ID", "11111111-1111-1111-1111-111111111111")


class AdvertPlatformUser(HttpUser):
    wait_time = between(1, 2)

    def on_start(self):
        uid = uuid.uuid4().hex[:10]
        self.email = f"load_{uid}@example.com"
        self.password = "SecurePassword123!"
        self.headers = {}

        # 1. Регистрация
        reg_resp = self.client.post(
            "/api/v1/users/register",
            name="/api/v1/users/register",
            json={
                "id": str(uuid.uuid4()),
                "username": f"user_{uid}",
                "email": self.email,
                "full_name": f"Load User {uid}",
                "phone": f"+7999{random.randint(1000000, 9999999)}",
                "password": self.password,
                "rep_password": self.password,
            },
        )
        if reg_resp.status_code != 201:
            return

        # 2. Логин
        login_resp = self.client.post(
            "/api/v1/users/login",
            name="/api/v1/users/login",
            json={"email": self.email, "password": self.password},
        )
        if login_resp.status_code == 200:
            token = login_resp.json().get("access_token")
            if token:
                self.headers = {"Authorization": f"Bearer {token}"}

    @task
    def e2e_flow(self):
        if not self.headers:
            return

        # Сценарий с заданной долей ошибочных операций (пункт 4)
        if ERROR_RATE > 0 and random.random() < ERROR_RATE:
            if random.random() < 0.5:
                # Ошибка 404: запрос несуществующего объявления
                self.client.get(
                    f"/api/v2/adverts/{uuid.uuid4()}",
                    headers=self.headers,
                    name="/api/v2/adverts/[id] (error 404)",
                )
            else:
                # Ошибка 404/422: создание объявления с несуществующей категорией
                self.client.post(
                    "/api/v2/adverts/",
                    headers=self.headers,
                    name="/api/v2/adverts/ (error bad category)",
                    json={
                        "content": "Ошибочное объявление",
                        "description": "Несуществующая категория",
                        "price": 1000,
                        "id_category": str(uuid.uuid4()),
                    },
                )
            return

        # 3. Просмотр всех объявлений на витрине
        self.client.get(
            "/api/v2/adverts/",
            headers=self.headers,
            name="/api/v2/adverts/ (feed)",
        )

        # 4. Создание первого объявления
        self.client.post(
            "/api/v2/adverts/",
            headers=self.headers,
            name="/api/v2/adverts/ (create 1)",
            json={
                "content": "Наушники беспроводные",
                "description": "Отличное состояние",
                "price": random.randint(1000, 15000),
                "id_category": CATEGORY_ID,
            },
        )

        # 5. Создание второго объявления
        self.client.post(
            "/api/v2/adverts/",
            headers=self.headers,
            name="/api/v2/adverts/ (create 2)",
            json={
                "content": "Монитор 144 Гц",
                "description": "IPS матрица",
                "price": random.randint(15000, 40000),
                "id_category": CATEGORY_ID,
            },
        )

        # 6. Просмотр списка своих объявлений
        self.client.get(
            "/api/v2/adverts/created",
            headers=self.headers,
            name="/api/v2/adverts/created",
        )


class CustomLoadShape(LoadTestShape):
    """
    - step: ступенчатый рост (+10 VU каждые 20 сек до 150 VU, ~5 мин) для поиска точки отказа
    - spike: норма (STABLE_USERS) -> всплеск x3 -> возврат к норме (~4 мин)
    - stable: ровная нагрузка STABLE_USERS на 10 минут (600 сек)
    """

    def tick(self):
        run_time = self.get_run_time()

        if PROFILE == "step":
            if run_time > 300:
                return None
            step = int(run_time // 20) + 1
            users = step * 10
            return (users, 5)

        elif PROFILE == "spike":
            if run_time < 60:
                return (STABLE_USERS, 10)
            elif run_time < 150:
                return (STABLE_USERS * 3, 25)
            elif run_time < 240:
                return (STABLE_USERS, 15)
            return None

        elif PROFILE == "stable":
            if run_time < 600:
                return (STABLE_USERS, 10)
            return None

        return None
