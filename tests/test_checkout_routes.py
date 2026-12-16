"""Cross-check simulated repairs against the shop's two real HTTP handlers."""

from collections import Counter

import httpx
import pytest
from fastapi.testclient import TestClient
from investigator_agent.evaluation import hardset
from investigator_agent.evaluation.hardset import (
    DATABASE,
    DOWN,
    PORT,
)
from investigator_agent.evaluation.replay import USER_SERVICE_PORT
from order_service.main import app as orders
from order_service.models import OrderModel, ProductModel
from order_service.service import OrderService, get_order_service
from order_service.user_client import UserServiceClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from user_service.database import get_session
from user_service.main import app as users
from user_service.models import UserModel


@pytest.mark.parametrize("suite", ["hardset", "hardset2"])
def test_repairs_through_checkout_and_user_lookup(monkeypatch, suite):
    stock = 500
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        execution_options={
            "schema_translate_map": {"user_service": None, "order_service": None}
        },
    )
    ProductModel.metadata.create_all(engine)
    UserModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(UserModel(id=1, name="Test", email="test@example.com"))
        session.add(ProductModel(id=1, name="Test", price=10, stock=stock))
        session.commit()

    @event.listens_for(engine, "before_cursor_execute")
    def check_database(*args):
        if pool_busy:
            raise PoolTimeout()
        if db_down:
            raise OperationalError("test", None, ConnectionError())

    def database():
        with Session(engine) as session:
            yield session

    def send(request):
        assert request.headers["X-Request-ID"] == request_id
        if request.url.port != USER_SERVICE_PORT or user_down:
            raise httpx.ConnectError("unavailable")
        response = user_api.get(request.url.path, headers={"X-Request-ID": request_id})
        if pool_busy or slow_sql:
            # MockTransport does not enforce deadlines. Check the late reply
            # separately and give the client the earlier timeout.
            assert response.status_code == (503 if pool_busy else 200)
            raise httpx.ReadTimeout("deadline")
        return response

    def order_service():
        with (
            Session(engine) as session,
            httpx.Client(
                base_url=f"http://user-service:{port}",
                transport=httpx.MockTransport(send),
            ) as client,
        ):
            # Checkout does not need a product cache, even when Redis is down.
            yield OrderService(session, UserServiceClient(client))

    monkeypatch.setitem(users.dependency_overrides, get_session, database)
    monkeypatch.setitem(orders.dependency_overrides, get_order_service, order_service)
    counts = Counter()
    with TestClient(users) as user_api, TestClient(orders) as order_api:
        for world in hardset.worlds(suite):
            request_id = world.ids[0]
            state = world.window
            table = hardset.repair_table(state)
            original_port = state.port
            drain, crash = state.drain, state.crash
            busy, slow = state.busy, state.sql_ms > 2000
            for case in table:
                fix = case["fix"]
                port = USER_SERVICE_PORT if PORT in fix else original_port
                user_down = drain and DOWN not in fix
                db_down = crash and DATABASE not in fix
                pool_busy = busy and hardset.POOL not in fix
                slow_sql = slow and hardset.SQL not in fix
                response = order_api.post(
                    "/orders",
                    json={"user_id": 1, "product_id": 1, "quantity": 1},
                    headers={"X-Request-ID": request_id},
                )
                reason = case["outcome"]
                counts[reason] += 1
                if reason == "created":
                    assert response.status_code == 201
                    assert response.json()["status"] == "created"
                elif reason in ("pool_timeout", "slow_sql"):
                    assert response.status_code == 504
                    assert response.json()["detail"] == "User Service timed out"
                else:
                    assert response.status_code == 502
                    expected = (
                        "Unexpected response from User Service"
                        if reason == "user_503"
                        else "User Service unavailable"
                    )
                    assert response.json()["detail"] == expected
    db_down = pool_busy = False
    with Session(engine) as session:
        assert session.scalar(select(func.count(OrderModel.id))) == counts["created"]
        assert session.get(ProductModel, 1).stock == stock - counts["created"]
    assert len(counts) == 6 and counts.total() == 24 * 64
    assert counts["created"] == 8 * (32 + 16 + 8)
    engine.dispose()


def test_later_order_uses_valid_id(monkeypatch):
    def get_missing(request):
        assert request.url.path == "/users/2000000000"
        return httpx.Response(404)

    def order_service():
        with httpx.Client(
            base_url="http://user-service:8001",
            transport=httpx.MockTransport(get_missing),
        ) as client:
            with Session() as session:
                yield OrderService(session, UserServiceClient(client))

    monkeypatch.setitem(orders.dependency_overrides, get_order_service, order_service)
    with TestClient(orders) as order_api:
        response = order_api.post(
            "/orders", json={"user_id": 2000000000, "product_id": 1, "quantity": 1}
        )
        assert response.status_code == 404
        assert response.json()["detail"] == "User not found"
