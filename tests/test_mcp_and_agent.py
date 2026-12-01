import types
from pydantic_ai.messages import FunctionToolCallEvent, PartDeltaEvent, TextPartDelta, ToolCallPart
from pydantic_ai.run import AgentRunResultEvent

import agent as mtracker_agent
import app as mtracker_app
from mcp_server import MTrackerMCPServer


def test_mcp_all_tools_and_closed_month_guards(db, test_user):
    uid = test_user['id']
    srv = MTrackerMCPServer(db)
    assert len(srv._tools) == 16

    # Create month via MCP
    res = srv.call_tool('manage_months', {'action': 'create', 'month_key': '2026-06'}, user_id=uid, user_name=test_user['name'])
    assert res['status'] == 'success'

    # Read-only scope enforcement
    ro_err = srv.call_tool('manage_months', {'action': 'close', 'month_key': '2026-06'}, user_id=uid, user_name=test_user['name'], scope='read')
    assert 'error' in ro_err

    # Add debt + pay + check history (RO allowed)
    d_add = srv.call_tool('manage_debts', {'action': 'add', 'reason': 'Phone', 'total_amount': 500}, user_id=uid, user_name=test_user['name'])
    assert d_add['status'] == 'success'
    debt_id = d_add['id']

    pay = srv.call_tool('manage_debts', {'action': 'pay', 'id': debt_id, 'amount': 200, 'account': 'Bank', 'month_key': '2026-06'}, user_id=uid, user_name=test_user['name'])
    assert pay['status'] == 'success'

    hist = srv.call_tool('manage_debts', {'action': 'history', 'id': debt_id}, user_id=uid, user_name=test_user['name'], scope='read')
    assert len(hist['payments']) == 1
    assert hist['payments'][0]['amount'] == 200.0

    # Summary includes is_closed, savings_rate, and budgets
    db.set_budget(uid, '2026-06', 'Bills', 500.0)
    summary = srv.call_tool('get_summary', {'month_key': '2026-06'}, user_id=uid, user_name=test_user['name'], scope='read')
    assert summary['is_closed'] is False
    assert 'savings_rate' in summary
    assert len(summary['budgets']) == 1

    # Close month -> MCP write blocked, summary still works
    assert srv.call_tool('manage_months', {'action': 'close', 'month_key': '2026-06'}, user_id=uid, user_name=test_user['name'])['status'] == 'success'
    closed_write = srv.call_tool(
        'manage_expenses',
        {'action': 'add_paid', 'month_key': '2026-06', 'reason': 'Test', 'amount': 10, 'category': 'Food', 'account': 'Cash'},
        user_id=uid,
        user_name=test_user['name'],
    )
    assert 'error' in closed_write

    # Reopen month -> MCP write succeeds again
    assert srv.call_tool('manage_months', {'action': 'reopen', 'month_key': '2026-06'}, user_id=uid, user_name=test_user['name'])['status'] == 'success'
    reopened_write = srv.call_tool(
        'manage_expenses',
        {'action': 'add_paid', 'month_key': '2026-06', 'reason': 'Lunch', 'amount': 120, 'category': 'Food', 'account': 'Cash'},
        user_id=uid,
        user_name=test_user['name'],
    )
    assert reopened_write['status'] == 'success'


def test_mcp_http_protocol_negotiation_and_scope(client, db, test_user):
    pat_rw = db.create_pat(test_user['id'], 'RW Test', scope='read_write')['token']
    pat_ro = db.create_pat(test_user['id'], 'RO Test', scope='read')['token']

    init_res = client.post(
        '/api/mcp/streamable-http',
        headers={'Authorization': f'Bearer {pat_ro}'},
        json={
            'jsonrpc': '2.0',
            'id': 1,
            'method': 'initialize',
            'params': {'protocolVersion': '2025-11-25', 'clientInfo': {'name': 'pytest'}},
        },
    )
    assert init_res.status_code == 200
    assert init_res.get_json()['result']['protocolVersion'] == '2025-11-25'

    # Read tool over HTTP works on RO token
    list_res = client.post(
        '/api/mcp/streamable-http',
        headers={'Authorization': f'Bearer {pat_ro}'},
        json={'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'manage_months', 'arguments': {'action': 'list'}}},
    )
    assert list_res.status_code == 200
    assert list_res.get_json()['result']['isError'] is False

    # Write tool rejected on RO token
    wr_res = client.post(
        '/api/mcp/streamable-http',
        headers={'Authorization': f'Bearer {pat_ro}'},
        json={'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'manage_months', 'arguments': {'action': 'create', 'month_key': '2026-07'}}},
    )
    assert wr_res.status_code == 200
    assert wr_res.get_json()['result']['isError'] is True

    # Write tool works on RW token
    rw_res = client.post(
        '/api/mcp/streamable-http',
        headers={'Authorization': f'Bearer {pat_rw}'},
        json={'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'manage_months', 'arguments': {'action': 'create', 'month_key': '2026-07'}}},
    )
    assert rw_res.status_code == 200
    assert rw_res.get_json()['result']['isError'] is False


def test_agent_model_resolution_history_isolation_and_streaming(db, test_user, monkeypatch):
    from pydantic_ai.models.google import GoogleModel
    from pydantic_ai.models.openai import OpenAIChatModel
    import pytest

    monkeypatch.setenv('GOOGLE_API_KEY', 'test-google-key')
    mtracker_agent._agent_cache.clear()

    srv = MTrackerMCPServer(db)
    ag_wrap = mtracker_agent.create_agent(mcp_server=srv)
    assert isinstance(ag_wrap, dict) and 'agent' in ag_wrap
    ag = ag_wrap['agent']
    assert isinstance(ag.model, GoogleModel)

    # Model resolution: Google Gemini models default + optional NVIDIA fallback
    assert mtracker_agent.MODEL_ID == 'gemini-3.5-flash-lite'
    assert mtracker_agent.resolve_model_id('gemini-4-argon') == 'gemini-4-argon'
    assert mtracker_agent.resolve_model_id('meta/llama-3.3-70b-instruct') == 'meta/llama-3.3-70b-instruct'
    assert mtracker_agent.resolve_model_id('unknown-model') == mtracker_agent.MODEL_ID

    # NVIDIA secondary model uses OpenAIChatModel when key present
    monkeypatch.setenv('NVIDIA_API_KEY', 'test-nvidia-key')
    assert isinstance(mtracker_agent._make_model('meta/llama-3.3-70b-instruct'), OpenAIChatModel)

    # Clear missing Google key error
    monkeypatch.delenv('GOOGLE_API_KEY', raising=False)
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    with pytest.raises(ValueError, match='GOOGLE_API_KEY'):
        mtracker_agent._make_model('gemini-3.5-flash-lite')
    monkeypatch.setenv('GOOGLE_API_KEY', 'test-google-key')

    # Tool list has 16 tools including manage_profile
    assert len(ag._function_toolset.tools) == 16
    assert 'manage_profile' in ag._function_toolset.tools

    # Per-user history isolation
    mtracker_agent._user_histories.clear()
    mtracker_agent._user_histories[(id(srv), 'user-A')] = ['histA']
    mtracker_agent._user_histories[(id(srv), 'user-B')] = ['histB']
    mtracker_agent.clear_user_history('user-A', mcp_server=srv)
    assert (id(srv), 'user-A') not in mtracker_agent._user_histories
    assert (id(srv), 'user-B') in mtracker_agent._user_histories

    # Test iter_stream_response with mocked async event stream
    class _FakeStreamCtx:
        async def __aenter__(self):
            async def _gen():
                yield FunctionToolCallEvent(part=ToolCallPart(tool_name='manage_expenses', args='{}'))
                yield PartDeltaEvent(index=0, delta=TextPartDelta(content_delta='Added!'))
                res = types.SimpleNamespace(output='Added!', all_messages=lambda: ['m1'])
                yield AgentRunResultEvent(result=res)
            return _gen()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    def fake_run_stream_events(prompt, *, message_history=None, deps=None, instructions=None, model_settings=None, **kwargs):
        if deps:
            deps.tools_used.append('manage_expenses')
            deps.mutated = True
        return _FakeStreamCtx()

    monkeypatch.setattr(ag, 'run_stream_events', fake_run_stream_events)
    events = list(mtracker_agent.iter_stream_response('Add 10 food', user_id=test_user['id'], mcp_server=srv, db=db))
    assert any(e['type'] == 'tool' and e.get('name') == 'manage_expenses' for e in events)
    assert any(e['type'] == 'delta' and e['text'] == 'Added!' for e in events)
    done = [e for e in events if e['type'] == 'done'][-1]
    assert done['mutated'] is True
    assert done['reply'] == 'Added!'

    # Second consecutive turn must not hit Event loop is closed + tests 503 failover
    call_models = []

    class _FailThenOkCtx:
        def __init__(self, should_fail: bool):
            self._fail = should_fail

        async def __aenter__(self):
            async def _gen():
                if self._fail:
                    raise RuntimeError("503 UNAVAILABLE: This model is currently experiencing high demand.")
                yield PartDeltaEvent(index=0, delta=TextPartDelta(content_delta='Recovered!'))
                res = types.SimpleNamespace(output='Recovered!', all_messages=lambda: ['m2'])
                yield AgentRunResultEvent(result=res)
            return _gen()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    def fake_failover_stream(prompt, *, model=None, message_history=None, deps=None, instructions=None, model_settings=None, **kwargs):
        mname = getattr(model, 'model_name', str(model))
        call_models.append(mname)
        return _FailThenOkCtx(should_fail=(len(call_models) == 1))

    ag_h = mtracker_agent.create_agent(mcp_server=srv, model_id='gemini-4-hydrogen')['agent']
    monkeypatch.setattr(ag_h, 'run_stream_events', fake_failover_stream)
    events2 = list(mtracker_agent.iter_stream_response('hi again', user_id=test_user['id'], mcp_server=srv, db=db, model_id='gemini-4-hydrogen'))
    assert len(call_models) == 2
    assert call_models[0] == 'gemini-4-hydrogen'
    assert call_models[1] == 'gemini-3.5-flash-lite'
    done2 = [e for e in events2 if e['type'] == 'done'][-1]
    assert done2['reply'] == 'Recovered!'
    assert done2['model'] == 'gemini-3.5-flash-lite'
