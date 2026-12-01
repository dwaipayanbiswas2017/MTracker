import io
import json

import app as mtracker_app
from tests.conftest import extract_csrf


def test_security_headers_and_pwa_assets(client):
    res = client.get('/manifest.json')
    assert res.status_code == 200
    data = res.get_json()
    assert data['name'].startswith('MTracker')
    assert res.headers.get('X-Content-Type-Options') == 'nosniff'
    assert res.headers.get('X-Frame-Options') == 'SAMEORIGIN'

    sw = client.get('/sw.js')
    assert sw.status_code == 200
    assert 'javascript' in sw.content_type


def test_registration_seeds_defaults(client, db):
    reg_page = client.get('/register')
    csrf_tok = extract_csrf(reg_page.data)
    res = client.post(
        '/register',
        data={
            'csrf_token': csrf_tok,
            'name': 'New User',
            'username': 'newuser@example.com',
            'password': 'Password123!',
        },
        follow_redirects=False,
    )
    assert res.status_code in (302, 200)
    u = db.get_user_by_identifier('newuser@example.com')
    assert u is not None
    assert len(db.get_accounts(u['id'])) >= 2
    assert len(db.get_categories(u['id'])) >= 4


def test_login_rate_limiting(client, test_user):
    mtracker_app.app.config['DISABLE_RATE_LIMIT'] = False
    login_page = client.get('/login')
    csrf_tok = extract_csrf(login_page.data)
    statuses = []
    for _ in range(17):
        r = client.post(
            '/login',
            data={'csrf_token': csrf_tok, 'username': test_user['email'], 'password': 'wrong'},
            follow_redirects=False,
        )
        statuses.append(r.status_code)
    assert 429 in statuses


def test_svg_avatar_blocked(auth_client):
    res = auth_client.post(
        '/profile',
        headers={'X-CSRFToken': auth_client._csrf_token},
        data={
            'name': 'Test User',
            'currency_pref': 'INR',
            'profile_pic': (io.BytesIO(b'<svg onload="alert(1)"></svg>'), 'evil.svg'),
        },
        content_type='multipart/form-data',
        follow_redirects=True,
    )
    assert res.status_code == 200
    assert b'Invalid image type' in res.data


def test_month_lifecycle_export_budgets_search_and_csv(auth_client):
    hdr = {'X-CSRFToken': auth_client._csrf_token}

    # Create month with carry_balances
    r = auth_client.post('/api/create_month', headers=hdr, json={'month_input': '2026-05', 'copy_pending': False, 'carry_balances': True})
    assert r.status_code == 200

    m = auth_client.get('/api/month/2026-05').get_json()
    v1 = m['version']
    m['income'] = [{'id': 'i1', 'source': 'Payroll', 'amount': 5000.0, 'account': 'Bank'}]
    m['paidExpenses'] = [{'id': 'e1', 'reason': 'Fiber Net', 'category': 'Bills', 'amount': 900.0, 'date': '2026-05-03', 'account': 'Bank'}]

    # Save with stale version -> 409
    stale = auth_client.post('/api/save', headers=hdr, json={'id': '2026-05', 'data': m, 'version': 'stale'})
    assert stale.status_code == 409
    assert stale.get_json()['code'] == 'version_conflict'

    # Save with current version -> 200
    ok = auth_client.post('/api/save', headers=hdr, json={'id': '2026-05', 'data': m, 'version': v1})
    assert ok.status_code == 200
    assert ok.get_json()['version']

    # CSV preview & import merge
    csv_body = (
        b"INCOME IN CURRENT MONTH,,2500\n"
        b"PAYMENT REASON,CATEGORY,DATE,AMOUNT\n"
        b"Cafe Lunch,Food,2026-05-04,350\n"
    )
    prev = auth_client.post(
        '/api/import/preview',
        headers=hdr,
        data={'file': (io.BytesIO(csv_body), 'test.csv'), 'account': 'Cash'},
        content_type='multipart/form-data',
    )
    assert prev.status_code == 200
    assert prev.get_json()['counts']['paidExpenses'] == 1

    imp = auth_client.post(
        '/api/import',
        headers=hdr,
        data={'file': (io.BytesIO(csv_body), 'test.csv'), 'month_id': '2026-05', 'account': 'Cash', 'mode': 'merge'},
        content_type='multipart/form-data',
    )
    assert imp.status_code == 200
    assert len(imp.get_json()['data']['paidExpenses']) == 2

    # Export CSV & JSON
    exp_csv = auth_client.get('/api/month/2026-05/export?format=csv')
    assert exp_csv.status_code == 200
    assert b'Cafe Lunch' in exp_csv.data
    exp_json = auth_client.get('/api/month/2026-05/export?format=json')
    assert exp_json.status_code == 200
    assert exp_json.get_json()['month_id'] == '2026-05'

    # Budgets
    b_post = auth_client.post('/api/budgets/2026-05', headers=hdr, json={'category': 'Bills', 'amount': 1000.0})
    assert b_post.status_code == 200
    assert b_post.get_json()['budgets'][0]['spent_amount'] == 900.0
    assert auth_client.delete('/api/budgets/2026-05/Bills', headers=hdr).status_code == 200

    # Analytics, search, suggestions, audit
    assert len(auth_client.get('/api/analytics').get_json()['months']) == 1
    assert auth_client.get('/api/search?q=Fiber').get_json()['count'] == 1
    assert 'Fiber Net' in auth_client.get('/api/suggestions').get_json()['expenses']
    assert len(auth_client.get('/api/audit_log').get_json()['logs']) >= 1

    # Close month -> save blocked -> reopen -> save allowed
    assert auth_client.post('/api/month/2026-05/close', headers=hdr).status_code == 200
    blocked = auth_client.post('/api/save', headers=hdr, json={'id': '2026-05', 'data': m})
    assert blocked.status_code == 403
    assert blocked.get_json()['code'] == 'month_closed'
    assert auth_client.post('/api/month/2026-05/reopen', headers=hdr).status_code == 200


def test_chat_endpoints_with_mocked_agent(auth_client, monkeypatch):
    hdr = {'X-CSRFToken': auth_client._csrf_token}

    models_res = auth_client.get('/api/models')
    assert models_res.status_code == 200
    assert len(models_res.get_json()['models']) >= 1

    def fake_get_response_with_meta(message, *, user_id, mcp_server=None, db=None, model_id=None):
        return {
            'reply': f'Mock reply to: {message}',
            'mutated': True,
            'tools_used': ['manage_expenses'],
            'model': model_id or 'google/diffusiongemma-26b-a4b-it',
        }

    def fake_iter_stream(message, *, user_id, mcp_server=None, db=None, model_id=None):
        yield {'type': 'tool', 'name': 'get_summary', 'message': 'Using get_summary…'}
        yield {'type': 'delta', 'text': 'Hello '}
        yield {'type': 'delta', 'text': 'world'}
        yield {'type': 'done', 'reply': 'Hello world', 'mutated': False, 'tools_used': ['get_summary'], 'model': 'google/diffusiongemma-26b-a4b-it'}

    monkeypatch.setattr(mtracker_app, 'get_response_with_meta', fake_get_response_with_meta)
    monkeypatch.setattr(mtracker_app, 'iter_stream_response', fake_iter_stream)

    r1 = auth_client.post('/api/chat', headers=hdr, json={'message': 'Add coffee 50', 'model': 'google/diffusiongemma-26b-a4b-it'})
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1['mutated'] is True
    assert d1['tools_used'] == ['manage_expenses']

    r2 = auth_client.post('/api/chat/stream', headers=hdr, json={'message': 'Summary'})
    assert r2.status_code == 200
    assert b'data:' in r2.data
    assert b'Hello world' in r2.data

    hist = auth_client.get('/api/chat/history').get_json()['messages']
    assert len(hist) == 4  # 2 user + 2 assistant persisted messages

    del_res = auth_client.delete('/api/chat/history', headers=hdr)
    assert del_res.status_code == 200
    assert auth_client.get('/api/chat/history').get_json()['messages'] == []
