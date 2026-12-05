import os
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def db_path():
    with tempfile.TemporaryDirectory() as d:
        yield os.path.join(d, "test.db")


def _make_client(db_path: str, policy: str = "print_complete") -> TestClient:
    os.environ["PRINT_DB_PATH"] = db_path
    os.environ["RETURN_SORTS_ON"] = policy
    # 只重建 app（读取新环境变量）；service/database 保持同一模块，
    # 保证 DomainError 类身份一致、异常处理器能接住
    sys.modules.pop("app.main", None)
    from app.main import create_app

    return TestClient(create_app())


@pytest.fixture
def client(db_path):
    with _make_client(db_path) as c:
        yield c


@pytest.fixture
def make_client(db_path):
    def _factory(policy: str = "print_complete"):
        return _make_client(db_path, policy)

    return _factory
