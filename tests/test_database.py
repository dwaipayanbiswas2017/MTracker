def test_schema_migration_and_seed_defaults(db, test_user):
    accounts = [a['account_name'] for a in db.get_accounts(test_user['id'])]
    categories = db.get_categories(test_user['id'])
    assert 'Cash' in accounts
    assert 'Bank' in accounts
    assert 'Food' in categories
    assert 'Bills' in categories
    assert 'Personal' in categories


def test_create_month_carry_balances_and_copy_pending(db, test_user):
    uid = test_user['id']
    assert db.create_month(uid, '2026-01')
    assert db.save_month_data(uid, '2026-01', {
        'openingBalance': {'Cash': 1000.0, 'Bank': 5000.0},
        'income': [{'id': 'inc1', 'source': 'Salary', 'amount': 2000.0, 'account': 'Bank'}],
        'paidExpenses': [{'id': 'p1', 'reason': 'Rent', 'category': 'Bills', 'amount': 1500.0, 'date': '2026-01-05', 'account': 'Bank'}],
        'pendingExpenses': [{'id': 'pe1', 'reason': 'Internet', 'category': 'Bills', 'amount': 700.0}],
        'personalExpenses': [{'id': 'd1', 'reason': 'Coffee', 'category': 'Food', 'amount': 200.0, 'date': '2026-01-06', 'account': 'Cash'}],
        'notes': [],
    })

    # Create next month carrying closing balances (Cash: 800, Bank: 5500) + pending
    assert db.create_month(uid, '2026-02', copy_pending=True, carry_balances=True)
    feb = db.get_month_data(uid, '2026-02')
    assert feb is not None
    assert feb['openingBalance']['Cash'] == 800.0
    assert feb['openingBalance']['Bank'] == 5500.0
    assert len(feb['pendingExpenses']) == 1
    assert feb['pendingExpenses'][0]['reason'] == 'Internet'


def test_closed_month_and_optimistic_locking(db, test_user):
    uid = test_user['id']
    assert db.create_month(uid, '2026-03')
    data = db.get_month_data(uid, '2026-03')
    v1 = data['version']
    assert v1 is not None
    assert data['is_closed'] is False

    # Saving with stale version triggers version_conflict
    ok, err, _ = db.save_month_data_checked(uid, '2026-03', data, expected_version='1999-01-01T00:00:00')
    assert ok is False
    assert err == 'version_conflict'

    # Saving with valid version succeeds
    data['income'] = [{'id': 'i1', 'source': 'Bonus', 'amount': 500.0, 'account': 'Cash'}]
    ok, err, v2 = db.save_month_data_checked(uid, '2026-03', data, expected_version=v1)
    assert ok is True
    assert err is None
    assert v2 is not None

    # Close month -> edits blocked
    assert db.set_month_closed(uid, '2026-03', True)
    locked = db.get_month_data(uid, '2026-03')
    assert locked['is_closed'] is True
    ok, err, _ = db.save_month_data_checked(uid, '2026-03', locked)
    assert ok is False
    assert err == 'month_closed'

    # Reopen month -> edits allowed again
    assert db.set_month_closed(uid, '2026-03', False)
    ok, err, _ = db.save_month_data_checked(uid, '2026-03', locked)
    assert ok is True
    assert err is None


def test_long_pending_payment_history_and_reversal(db, test_user):
    uid = test_user['id']
    assert db.create_month(uid, '2026-04')
    assert db.add_long_pending(uid, {
        'id': 'lp-100',
        'reason': 'Laptop EMI',
        'totalAmount': 1000.0,
        'paidAmount': 0.0,
        'category': 'EMI',
        'createdDate': '2026-04-01',
    })

    # Pay full amount so status becomes completed
    assert db.make_partial_payment(uid, 'lp-100', '2026-04', 1000.0, 'Bank', 'Online')
    debts = db.get_long_pending(uid)
    assert len(debts) == 1
    assert debts[0]['paidAmount'] == 1000.0
    assert debts[0]['status'] == 'completed'

    payments = db.get_long_pending_payments(uid, 'lp-100')
    assert len(payments) == 1
    assert payments[0]['amount'] == 1000.0
    linked_expense_id = payments[0]['linked_expense_id']

    # Closed month blocks delete_expense & make_partial_payment
    assert db.set_month_closed(uid, '2026-04', True)
    assert db.delete_expense(uid, '2026-04', linked_expense_id) is False
    assert db.make_partial_payment(uid, 'lp-100', '2026-04', 10.0, 'Bank', 'Online') is False

    # Reopen and reverse payment by deleting linked expense
    assert db.set_month_closed(uid, '2026-04', False)
    assert db.delete_expense(uid, '2026-04', linked_expense_id) is True

    debts_after = db.get_long_pending(uid)
    assert debts_after[0]['paidAmount'] == 0.0
    assert debts_after[0]['remainingAmount'] == 1000.0
    assert debts_after[0]['status'] == 'active'
    assert db.get_long_pending_payments(uid, 'lp-100') == []


def test_analytics_search_budgets_chat_and_suggestions(db, test_user):
    uid = test_user['id']
    db.create_month(uid, '2026-01')
    db.save_month_data(uid, '2026-01', {
        'openingBalance': {'Cash': 100.0},
        'income': [{'id': 'i1', 'source': 'Acme Corp', 'amount': 10000.0, 'account': 'Bank'}],
        'paidExpenses': [{'id': 'e1', 'reason': 'Whole Foods', 'category': 'Food', 'amount': 2000.0, 'date': '2026-01-10', 'account': 'Bank'}],
        'pendingExpenses': [],
        'personalExpenses': [],
        'notes': [{'id': 'n1', 'title': 'Grocery List', 'content': 'Buy apples', 'date': '2026-01-10'}],
    })
    db.create_month(uid, '2026-02')
    db.save_month_data(uid, '2026-02', {
        'openingBalance': {'Cash': 100.0},
        'income': [{'id': 'i2', 'source': 'Acme Corp', 'amount': 12000.0, 'account': 'Bank'}],
        'paidExpenses': [{'id': 'e2', 'reason': 'Power Bill', 'category': 'Bills', 'amount': 3000.0, 'date': '2026-02-12', 'account': 'Bank'}],
        'pendingExpenses': [],
        'personalExpenses': [],
        'notes': [],
    })

    analytics = db.get_multi_month_analytics(uid, months_limit=6)
    assert len(analytics['months']) == 2
    assert analytics['mom']['expense_diff'] == 1000.0
    assert analytics['mom']['expense_pct'] == 50.0
    assert analytics['mom']['current_savings_rate'] == 75.0

    # Global search
    food_hits = db.search_transactions(uid, query='Whole')
    assert len(food_hits) == 1
    assert food_hits[0]['month_key'] == '2026-01'
    note_hits = db.search_transactions(uid, query='apples', tx_type='note')
    assert len(note_hits) == 1

    # Suggestions
    sug = db.get_reason_suggestions(uid)
    assert 'Whole Foods' in sug['expenses']
    assert 'Acme Corp' in sug['income']

    # Budgets
    assert db.set_budget(uid, '2026-01', 'Food', 2500.0)
    budgets = db.get_budgets(uid, '2026-01')
    assert len(budgets) == 1
    assert budgets[0]['spent_amount'] == 2000.0
    assert budgets[0]['remaining_amount'] == 500.0
    assert budgets[0]['percent_used'] == 80.0
    assert db.delete_budget(uid, '2026-01', 'Food') is True

    # Chat history
    assert db.append_chat_message(uid, 'user', 'How much did I spend?', 'gemini-2.5-flash')
    assert db.append_chat_message(uid, 'assistant', 'You spent 2000.', 'gemini-2.5-flash')
    msgs = db.get_chat_history(uid)
    assert [m['role'] for m in msgs] == ['user', 'assistant']
    assert db.clear_chat_history(uid)
    assert db.get_chat_history(uid) == []
