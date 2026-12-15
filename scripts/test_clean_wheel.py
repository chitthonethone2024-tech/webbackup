"""Money/card integrity, resume/replay, wheel quota and capacity admission."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as web
import db
from cleaning import clean_price
from scripts import test_admin_branding as branding


class CleanWheelTests(unittest.TestCase):
    def setUp(self):
        self.fixture = branding.BrandingTests(); self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = db.get_db(); self.client = self.fixture.client
        self.store.ensure_user(42, 'Owner', '')
        self.store.set_clean_show(True)
        self.card = {'id': 'one', 'name': 'Card', 'rarity': '⚪ Common'}
        for _ in range(3): self.store.add_char(42, dict(self.card))
        with self.client.session_transaction() as session: session['csrf_token'] = 'test'
        self.headers = {'X-CSRF-Token': 'test'}

    def post(self, **data):
        return self.client.post('/api/clean', json=data, headers=self.headers)

    def start(self, selected=None, **kwargs):
        return self.post(action='start', job_id='synthetic-job-0001', selected=selected or ['one'], **kwargs)

    def test_exactly_one_copy_and_atomic_refund_replayed_once(self):
        self.assertTrue(self.start().json['ok'])
        def step(): return self.store.step_clean_job(42, 'synthetic-job-0001', 0)
        with ThreadPoolExecutor(max_workers=8) as pool:
            jobs = list(pool.map(lambda _: step(), range(8)))
        self.assertTrue(all(j['done'] == 1 for j in jobs))
        self.assertEqual(len(self.store.get_harem(42)), 2)
        self.assertEqual(self.store.get_balance(42), 80)
        self.assertTrue(self.start().json['ok'])
        self.assertEqual(self.store.get_balance(42), 80)

    def test_resume_without_delay_and_skip_missing_card(self):
        self.start(['one', 'one', 'one'])
        self.assertEqual(self.post(action='step', job_id='synthetic-job-0001', index=1).status_code, 409)
        first = self.post(action='step', job_id='synthetic-job-0001', index=0).json['job']
        self.assertEqual(first['done'], 1)
        self.assertEqual(self.post(action='step', job_id=first['id'], index=1).json['job']['done'], 2)
        self.store.remove_char(42, 'one'); self.store.remove_char(42, 'one')
        second = self.post(action='step', job_id=first['id'], index=2).json['job']
        self.assertEqual(second['results'][2]['status'], 'unavailable')
        self.assertEqual(self.store.get_balance(42), 160)
        self.assertEqual(self.client.get('/api/clean').json['job']['done'], 3)

    def test_prices_unsupported_and_stale_job(self):
        for rarity, price in [('⚪ Common',80), ('🔵 Rare',100), ('🟤 Medium',130),
                              ('🟡 Legend',150), ('Legendary',150), ('💮 Mythical',180), ('⚜️ Divine',250)]:
            self.assertEqual(clean_price(rarity), price)
        for rarity in ['Uncommon', '⚡️ CrossVerse', '⛩️ Universal', 'Supreme']:
            self.assertEqual(clean_price(rarity), 0)
        self.assertEqual(self.start(['missing']).status_code, 409)
        self.start(); self.post(action='step', job_id='synthetic-job-0001', index=0)
        self.assertEqual(self.post(action='start', job_id='synthetic-job-0002', selected=['one']).status_code, 409)
        self.assertEqual(self.store.get_balance(42),80)

    def test_all_refunds_and_legacy_delay_ignored(self):
        rarities = ['Common', 'Rare', 'Medium', 'Legendary', 'Mythical', 'Divine']
        for rarity in rarities:
            self.store.add_char(42, {'id': rarity, 'rarity': rarity})
        job = self.start(rarities).json['job']
        self.assertEqual([i['refund'] for i in job['items']], [80, 100, 130, 150, 180, 250])
        # Old persisted timestamps must not block processing after deployment.
        users = self.store._load('users')
        users['42']['clean_job']['next_at'] = 9999999999
        self.store._u('users', users)
        queue = self.store._clean_queue(); queue['next_at'] = 9999999999
        self.store._u('clean_queue', queue)
        for index in range(6):
            result = self.post(action='step', job_id=job['id'], index=index).json['job']
            self.assertEqual(result['done'], index + 1)
        self.assertEqual(self.store.get_balance(42), 890)

    def test_visibility_authentication_and_csrf(self):
        self.assertEqual(self.client.post('/api/clean',json={}).status_code,403)
        guest = web.app.test_client()
        with guest.session_transaction() as session: session['csrf_token'] = 'guest-test'
        self.assertEqual(guest.get('/clean').status_code,302)
        self.assertEqual(guest.get('/api/clean').status_code,401)
        self.assertEqual(guest.post('/api/clean',json={},headers={'X-CSRF-Token':'guest-test'}).status_code,401)
        self.store.set_clean_show(False)
        self.assertEqual(self.client.get('/clean').status_code,404)
        self.assertEqual(self.start().status_code,403)
        self.assertNotIn(b'>Clean</span>',self.client.get('/').data)
        with self.client.session_transaction() as session: session['user_id']=43
        self.assertEqual(self.client.post('/api/admin/clean/show',json={'show':True},headers=self.headers).status_code,403)

    def test_hundred_copy_limit_at_api_and_storage(self):
        for _ in range(98): self.store.add_char(42, dict(self.card))
        self.assertEqual(self.start(['one'] * 101).status_code, 400)
        with self.assertRaises(ValueError):
            self.store.prepare_clean_job(42, 'bad', None, ['one'] * 101)
        self.assertIsNone(self.store.get_clean_job(42))
        self.assertEqual(len(self.start(['one'] * 100).json['job']['items']), 100)
        self.assertEqual(len(self.store.get_harem(42)), 101)

    def test_fifo_waiting_browser_finishes_disconnected_head(self):
        for uid in (43, 44):
            self.store.ensure_user(uid, 'Waiting', '')
            self.store.add_char(uid, dict(self.card))
        head = self.store.prepare_clean_job(42, 'head', None, ['one', 'one'])
        second = self.store.prepare_clean_job(43, 'second', None, ['one'])
        third = self.store.prepare_clean_job(44, 'third', None, ['one'])
        self.assertEqual(head['status'], 'processing')
        self.assertEqual(second['status'], 'waiting')
        self.assertEqual(third['position'], 2)
        self.store.prepare_clean_job(43, 'second', None, ['one'])
        self.assertEqual(len(self.store._clean_queue()['entries']), 3)
        self.assertEqual(self.store.step_clean_job(44, 'third', 0)['done'], 0)
        self.assertEqual(self.store.get_clean_job(42)['done'], 1)
        self.store.step_clean_job(44, 'third', 0)
        self.assertEqual(self.store.get_clean_job(42)['done'], 2)
        self.assertEqual(self.store.get_clean_job(43)['status'], 'processing')
        self.assertEqual(self.store.get_balance(43), 0)
        self.store.step_clean_job(44, 'third', 0)
        self.assertEqual(self.store.get_balance(43), 80)
        self.assertEqual(self.store.step_clean_job(44, 'third', 0)['status'], 'complete')
        self.assertEqual(self.store.get_balance(42), 160)
        self.assertEqual(self.store.get_balance(44), 80)
        self.assertEqual(self.store._clean_queue()['entries'], [])

    def test_legacy_batch_and_missing_head_recovery(self):
        self.store.prepare_clean_job(42, 'legacy', None, ['one'])
        self.store._u('clean_queue', {'entries': [{'user_id': 999, 'job_id': 'deleted'}], 'next_at': 0})
        job = self.store.step_clean_job(42, 'legacy', 0)
        self.assertEqual(job['status'], 'processing')
        self.assertEqual(job['done'], 0)
        self.assertEqual(self.store.step_clean_job(42, 'legacy', 0)['done'], 1)

    def test_wheel_once_per_user_with_shared_limit(self):
        self.store.add_redeem_code('shared', 2)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results=list(pool.map(lambda _: self.store.use_redeem_code('SHARED',42),range(8)))
        self.assertEqual(sum(err is None for _,err in results),1)
        self.assertIsNone(self.store.use_redeem_code('shared',43)[1])
        self.assertIsNotNone(self.store.use_redeem_code('shared',44)[1])
        self.store.add_redeem_code('everyone',0)
        for uid in range(100): self.assertIsNone(self.store.use_redeem_code('everyone',uid)[1])
        self.assertIsNotNone(self.store.use_redeem_code('everyone',99)[1])

    def test_wheel_no_prizes_does_not_consume_code(self):
        self.store.set_wheel_show(True); self.store.add_redeem_code('ready',0)
        response=self.client.post('/api/wheel/spin',json={'code':'ready'},headers=self.headers)
        self.assertFalse(response.json['ok'])
        self.assertEqual(self.store.get_redeem_codes()[0]['uses'],0)

    def test_only_five_regular_users_enter_and_later_users_wait(self):
        for index, uid in enumerate(range(100, 107)):
            self.store.ensure_user(uid, 'Player', '')
            with self.client.session_transaction() as session:
                session.clear()
                session.update(user_id=uid, first_name='Player')
            page = self.client.get('/clean')
            state = self.client.get('/capacity-status').json
            self.assertEqual(state['admitted'], index < 5)
            if index < 5:
                self.assertNotIn('Guess App Is Busy', page.get_data(as_text=True))
            else:
                self.assertIn('Guess App Is Busy', page.get_data(as_text=True))
                self.assertEqual(state['position'], index - 4)
                blocked_api = self.client.get('/api/profile')
                self.assertEqual(blocked_api.status_code, 423)
                self.assertEqual(blocked_api.json['error'], 'Guess App Is Busy')

    def test_owner_has_reserved_seat_and_release_promotes_waiter(self):
        first_presence = None
        for uid in range(200, 205):
            self.store.ensure_user(uid, 'Player', '')
            with self.client.session_transaction() as session:
                session.clear()
                session.update(user_id=uid, first_name='Player', csrf_token='test')
            self.assertEqual(self.client.get('/clean').status_code, 200)
            if uid == 200:
                with self.client.session_transaction() as session:
                    first_presence = session['presence_id']

        self.store.ensure_user(205, 'Waiting', '')
        with self.client.session_transaction() as session:
            session.clear()
            session.update(user_id=205, first_name='Waiting')
        waiting = self.client.get('/capacity-status').json
        self.assertFalse(waiting['admitted'])
        self.assertEqual(waiting['position'], 1)

        with self.client.session_transaction() as session:
            session.clear()
            session.update(user_id=42, first_name='Owner')
        self.assertEqual(self.client.get('/clean').status_code, 200)
        self.assertTrue(self.client.get('/capacity-status').json['owner'])

        with self.client.session_transaction() as session:
            session.clear()
            session.update(user_id=200, presence_id=first_presence, csrf_token='test')
        self.assertEqual(self.client.post('/capacity-release', headers=self.headers).status_code, 204)

        with self.client.session_transaction() as session:
            session.clear()
            session.update(user_id=205, first_name='Waiting')
        self.assertTrue(self.client.get('/capacity-status').json['admitted'])

if __name__ == '__main__': unittest.main()
