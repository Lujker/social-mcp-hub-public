import pytest
from expectations import Expectations


def test_match_idempotent_and_outbox(tmp_path):
    s = Expectations(tmp_path / 'reactions.sqlite3')
    args = ('op', 'a', 'telegram', 'chat', 'user', 'Question')
    s.create(*args, handler='crm-first-lesson')
    s.create(*args, handler='crm-first-lesson')
    event = ('a', 'telegram', 'chat', 'user', 'in', 'answer', '2026-01-01T10:01:00Z')
    assert s.inbound(*event, reply_to='out')['status'] == 'deferred'
    s.delivery('op', 'sent', sent_at='2026-01-01T10:00:00Z', message_id='out')
    assert s.inbound(*event, reply_to='out')['expectation_id'] == 'op'
    assert s.list()[0]['answer_text'] == 'answer'
    dispatch = s.pending_dispatches()[0]
    assert s.claim_dispatch(dispatch['id'], now='2026-01-01T10:00:00Z')
    assert s.claim_dispatch(dispatch['id'], now='2026-01-01T10:00:01Z') is None
    assert s.claim_dispatch(dispatch['id'], now='2026-01-01T10:02:00Z')
    s.ack_dispatch(dispatch['id'])
    s.ack_dispatch(dispatch['id'])
    assert not Expectations(s.path).pending_dispatches()
    with pytest.raises(ValueError):
        s.create('op', 'a', 'telegram', 'chat', 'user', 'other')


def test_ambiguity_anchor_and_window(tmp_path):
    s = Expectations(tmp_path / 'db')
    for op in ('one', 'two'):
        s.create(op, 'a', 'max', 'c', 'u', '?', days=1)
        s.delivery(op, 'sent', sent_at='2026-01-01T00:00:00Z', message_id=op)
    assert s.inbound('a', 'max', 'c', 'u', 'x', 'x', '2026-01-01T01:00:00Z', reply_to='unknown')['status'] == 'unmatched'
    assert s.inbound('a', 'max', 'c', 'u', 'late', 'x', '2026-01-03T00:00:00Z')['status'] == 'unmatched'
    assert s.inbound('a', 'max', 'c', 'u', 'y', 'yes', '2026-01-01T01:00:00Z')['status'] == 'ambiguous'
    assert s.ambiguous()[0]['candidate_ids'] == ['one', 'two']
    s.resolve('a', 'max', 'c', 'u', 'y', 'one')
    assert s.inbound('a', 'max', 'c', 'u', 'z', 'yes', '2026-01-01T01:01:00Z', reply_to='two')['expectation_id'] == 'two'
    assert len(s.list_inbound()) == 2


def test_reject_unrelated_and_invalid(tmp_path):
    s = Expectations(tmp_path / 'db')
    assert not s.has_interest('a', 'max', 'c', 'u')
    assert s.inbound('a', 'max', 'c', 'u', 'i', 'x', '2026-01-01T00:00:00Z')['status'] == 'unmatched'
    assert not s.list_inbound()
    s.create('op', 'a', 'max', 'c', 'u', '?')
    assert s.has_interest('a', 'max', 'c', 'u')
    with pytest.raises(ValueError):
        s.inbound('a', 'max', 'c', 'u', 'i', 'x', '2026-01-01T00:00:00')
    s.retire('op')
    assert not s.has_interest('a', 'max', 'c', 'u')


def test_quote_arrives_before_recovery_of_outgoing_id(tmp_path):
    store = Expectations(tmp_path / 'db')
    store.create('crm', 'profile', 'max', 'chat', 'peer', 'question')
    sent_at = '2026-01-01T10:00:00Z'
    store.delivery('crm', 'sent', sent_at=sent_at)
    event = store.inbound('profile', 'max', 'chat', 'peer', '12', 'answer',
                          '2026-01-01T10:01:00Z', reply_to='11')
    assert event['status'] == 'deferred'
    store.delivery('crm', 'sent', sent_at=sent_at, message_id='11')
    assert store.list()[0]['answer_text'] == 'answer'
