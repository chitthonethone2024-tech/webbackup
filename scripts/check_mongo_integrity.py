"""Opt-in real Mongo replica-set checks, using a fresh synthetic database only.
Run: TEST_MONGO_URI=mongodb://127.0.0.1:27018/?replicaSet=clean-test PYTHONPATH=. python scripts/check_mongo_integrity.py
"""
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import os
import time
import uuid
from contextlib import ExitStack
import db

uri = os.environ['TEST_MONGO_URI']
store = db.MongoWebDB(uri, 'cleanup_test_' + uuid.uuid4().hex)
try:
    store.ensure_user(42, 'Synthetic', '')
    card = {'id':'one','name':'Test','rarity':'⚪ Common'}
    for _ in range(3): store.add_char(42, card)
    store.prepare_clean_job(42, 'synthetic-clean-job', None, ['one'])
    # Separate instances, as on separate Vercel workers. Each writes with CAS.
    instances = [db.MongoWebDB(uri, store._users.database.name) for _ in range(12)]
    with ThreadPoolExecutor(max_workers=12) as pool:
        jobs = list(pool.map(lambda other: other.step_clean_job(42,'synthetic-clean-job',0), instances))
    assert all(job['done'] == 1 for job in jobs)
    assert len(store.get_harem(42)) == 2 and store.get_balance(42) == 80
    assert store.get_clean_job(42)['total_refund'] == 80
    # Simulate a bot catch between our read and CAS. The new card must survive.
    store.prepare_clean_job(42, 'synthetic-clean-job2', 'synthetic-clean-job', ['one'])
    original = store._clean_save
    def interleaved(*args, **kwargs):
        store.add_char(42, {'id':'caught','rarity':'⚜️ Divine'})
        return original(*args, **kwargs)
    calls = [0]
    def once(*args, **kwargs):
        calls[0] += 1
        return interleaved(*args, **kwargs) if calls[0] == 1 else original(*args, **kwargs)
    with patch.object(store, '_clean_save', side_effect=once):
        job = store.step_clean_job(42, 'synthetic-clean-job2', 0)
    assert job['done'] == 1 and calls[0] == 2
    assert sorted(c['id'] for c in store.get_harem(42)) == ['caught','one']
    assert store.get_balance(42) == 160
    # Global FIFO across separate clients, driven entirely by waiting users.
    for uid in (50, 51, 52):
        store.ensure_user(uid, 'Queued', '')
        for _ in range(2): store.add_char(uid, card)
        store.prepare_clean_job(uid, f'queue-{uid}', None, ['one', 'one'])
    assert store.get_clean_job(51)['status'] == 'waiting'
    assert store.get_clean_job(52)['position'] == 2
    # Queue write failure must roll back deletion/refund/checkpoint as well.
    with patch.object(store, '_save_clean_queue', side_effect=RuntimeError('injected queue failure')):
        try: store.step_clean_job(52, 'queue-52', 0)
        except RuntimeError: pass
        else: raise AssertionError('injected failure must escape')
    assert store.get_clean_job(50)['done'] == 0 and store.get_balance(50) == 0
    assert len(store.get_harem(50)) == 2
    def audit(other):
        save = other._clean_save
        def checked(uid, before, job, *args, **kwargs):
            # Inspect the same transaction snapshot before every card mutation.
            for predecessor in range(50, uid):
                previous = other._clean_user(predecessor, kwargs['session'])['clean_job']
                assert previous['done'] == len(previous['items']), 'FIFO overlap'
            return save(uid, before, job, *args, **kwargs)
        return checked
    with ExitStack() as stack:
        for other in instances:
            stack.enter_context(patch.object(other, '_clean_save', side_effect=audit(other)))
        for _ in range(6):
            with ThreadPoolExecutor(max_workers=12) as pool:
                jobs = list(pool.map(lambda pair: pair[1].step_clean_job(
                    51 + pair[0] % 2, f'queue-{51 + pair[0] % 2}',
                    store.get_clean_job(51 + pair[0] % 2)['done']), enumerate(instances)))
            assert all(j['id'] == f'queue-{51 + i % 2}' for i, j in enumerate(jobs))
            if store.get_clean_job(52)['done'] == 2:
                break
    assert store._clean_queue()['entries'] == []
    assert all(store.get_balance(uid) == 160 for uid in (50, 51, 52))
    # Concurrent enqueue transactions must retain every user exactly once.
    for uid in range(60, 72):
        store.ensure_user(uid, 'Enqueue', '')
        store.add_char(uid, card)
    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(lambda pair: pair[1].prepare_clean_job(
            60 + pair[0], f'enqueue-{pair[0]}', None, ['one']), enumerate(instances)))
    entries = store._clean_queue()['entries']
    assert len(entries) == 12 and {e['user_id'] for e in entries} == set(range(60, 72))
    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(lambda other: other.prepare_clean_job(60, 'enqueue-0', None, ['one']), instances))
    assert store._clean_queue()['entries'] == entries
    # Shared quotas: distinct users race for five uses; repeat identity claims once.
    store.add_redeem_code('five',5)
    with ThreadPoolExecutor(max_workers=12) as pool:
        results=list(pool.map(lambda uid: store.use_redeem_code('FIVE',uid),range(30)))
    assert sum(err is None for _,err in results) == 5
    store.add_redeem_code('unlimited',0)
    with ThreadPoolExecutor(max_workers=12) as pool:
        results=list(pool.map(lambda _: store.use_redeem_code('unlimited',42),range(30)))
    assert sum(err is None for _,err in results) == 1
    # Transaction rollback: missing wallet must leave pool and active bet intact.
    state={'round_id':'round-test','phase':'RUNNING','started_at':time.time()-5,
           'bets':{'42':{'amount':100,'status':'ACTIVE'},'99':{'amount':100,'status':'ACTIVE'}}}
    store.set_rocket_state(state); store.add_rocket_pool(10000)
    try: store.pay_rocket_cashout(99,state,2.1)
    except ValueError: pass
    else: raise AssertionError('missing wallet must fail')
    assert store.get_rocket_pool() == 10000
    assert store.get_rocket_state()['bets']['99']['status'] == 'ACTIVE'
    # Multiple simultaneous transactions cannot credit the same cashout twice.
    with ThreadPoolExecutor(max_workers=12) as pool:
        paid=list(pool.map(lambda other: other.pay_rocket_cashout(42,state,2.1),instances))
    assert all(item['payout'] == 210 for item in paid)
    assert store.get_balance(42) == 370 and store.get_rocket_pool() == 9790
    assert store.get_rocket_state()['bets']['42']['status'] == 'CASHED_OUT'
    print('Mongo replica-set integrity: clean replay/CAS, bot catch preservation, wheel shared/per-user quota, Rocket transaction rollback/replay passed')
finally:
    store._client.drop_database(store._users.database.name)
    for other in locals().get('instances', []): other._client.close()
    store._client.close()
