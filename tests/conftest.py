import os
import re
import sys
import uuid

_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

# MUST be set before importing app so dotenv.load_dotenv(override=False) keeps m_tracker_test
os.environ['database'] = 'm_tracker_test'
os.environ.setdefault('FLASK_SECRET_KEY', 'test-secret-key-for-pytest')

import pytest
from werkzeug.security import generate_password_hash

import app as mtracker_app


assert mtracker_app.DB_CONFIG['database'] == 'm_tracker_test', (
    f"Refusing to run tests against non-test DB: {mtracker_app.DB_CONFIG['database']}"
)
assert mtracker_app.db.config['database'] == 'm_tracker_test'


def _clean_test_db():
    conn = mtracker_app.db.get_connection()
    assert conn is not None, "Could not connect to m_tracker_test"
    try:
        cur = conn.cursor()
        cur.execute("SET FOREIGN_KEY_CHECKS = 0")
        for tbl in (
            'chat_messages',
            'category_budgets',
            'audit_log',
            'personal_access_tokens',
            'long_pending_payments',
            'long_pending',
            'notes',
            'pending_expenses',
            'paid_expenses',
            'income',
            'opening_balances',
            'months',
            'categories',
            'accounts',
            'users',
        ):
            cur.execute(f"TRUNCATE TABLE `{tbl}`")
        cur.execute("SET FOREIGN_KEY_CHECKS = 1")
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def reset_rate_limiter_and_db():
    mtracker_app.app.config['TESTING'] = True
    mtracker_app.app.config['DISABLE_RATE_LIMIT'] = True
    mtracker_app._rate_limit_buckets.clear()
    _clean_test_db()
    yield
    mtracker_app._rate_limit_buckets.clear()
    _clean_test_db()


@pytest.fixture
def db():
    return mtracker_app.db


@pytest.fixture
def test_user(db):
    uid = f"u-{uuid.uuid4().hex[:12]}"
    pw_hash = generate_password_hash("StrongPass123!")
    assert db.create_user(uid, "Test User", pw_hash, "testuser@example.com", "9999999999", registration_method="email")
    assert db.seed_user_defaults(uid)
    return {
        "id": uid,
        "name": "Test User",
        "email": "testuser@example.com",
        "phone": "9999999999",
        "password": "StrongPass123!",
    }


@pytest.fixture
def client():
    with mtracker_app.app.test_client() as c:
        yield c


def extract_csrf(html_bytes: bytes) -> str:
    html = html_bytes.decode("utf-8", errors="replace")
    m = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html)
    if m:
        return m.group(1)
    m = re.search(r'<meta[^>]*name="csrf-token"[^>]*content="([^"]+)"', html)
    if m:
        return m.group(1)
    m = re.search(r'csrf_token["\']?\s*[:=]\s*["\']([^"\']+)["\']', html)
    return m.group(1) if m else ""


@pytest.fixture
def auth_client(client, test_user):
    res = client.get("/login")
    assert res.status_code == 200
    csrf_tok = extract_csrf(res.data)
    login_res = client.post(
        "/login",
        data={
            "csrf_token": csrf_tok,
            "username": test_user["email"],
            "password": test_user["password"],
        },
        follow_redirects=False,
    )
    assert login_res.status_code in (302, 200)
    dash = client.get("/")
    assert dash.status_code == 200
    client._csrf_token = extract_csrf(dash.data)
    return client
