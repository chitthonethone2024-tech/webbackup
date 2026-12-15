"""Synthetic-only regressions for web controls, remaining games and media playback."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
import json
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import app as web
import config_store
import db
from video_media import transcode_480p
from imageio_ffmpeg import get_ffmpeg_exe, read_frames
from scripts.test_admin_branding import BrandingTests


class ControlsTests(unittest.TestCase):
    def setUp(self):
        # Do not let deployment settings select a real remote store or override
        # a locally persisted Lucky Buy setting in this synthetic fixture.
        env = patch.dict('os.environ', {'VERCEL': '0', 'MONGO_URI': '', 'LUCKY_BUY_ENABLED': ''})
        env.start()
        self.addCleanup(env.stop)
        self.fixture = BrandingTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.client, self.headers = self.fixture.client, self.fixture.headers
        self.store = db.get_db()
        for uid in (42, 43, 44):
            self.store.ensure_user(uid, 'Player', '')
            self.store.add_coins(uid, 100000)

    def post(self, path, data):
        return self.client.post(path, json=data, headers=self.fixture.headers)

    def test_shared_calendar_quota_concurrency_and_refund(self):
        with patch('web_controls.month_key', return_value='2026-10'):
            with ThreadPoolExecutor(max_workers=20) as pool:
                results = list(pool.map(lambda _: self.store.reserve_auction_slot(43), range(35)))
            self.assertEqual(sum(bool(x) for x in results), 15)
            self.assertEqual(self.store.get_auction_quota(43)['sandbox'], ['43'])
            for _ in range(15): self.store.reserve_auction_slot(44)
            self.store.refund_auction_slot(43, '2026-10')
            self.assertEqual(self.store.get_auction_quota(43)['used'], 14)
            self.assertEqual(self.store.get_auction_quota()['sandbox'], ['44'])
        with patch('web_controls.month_key', return_value='2026-11'):
            self.assertEqual(self.store.get_auction_quota()['sandbox'], [])
            for uid in (43,44): self.assertEqual(self.store.get_auction_quota(uid)['used'], 0)
            self.assertTrue(self.store.reserve_auction_slot(43))
        self.assertEqual(self.store.get_balance(43), 100000)

    def test_removed_pages_and_user_market_transfer_routes_preserve_data(self):
        # Include formerly allowed and blocked rarities, a full auction quota,
        # existing listings, and multiple owners in the removal regression.
        rarities = ('⚪ Common', '🔵 Rare', '🟤 Medium', '🟡 Legend', 'Unknown',
                    '💮 Mythical', '⚜️ Divine', '⚡️ CrossVerse', '✨ Cataphract',
                    '🪞 Supreme', '🌸 Special Edition', '⛩️ Universal')
        for uid in (42, 43):
            for index, rarity in enumerate(rarities):
                self.store.add_char(uid, {'id': str(uid * 100 + index),
                                          'name': 'Synthetic card', 'rarity': rarity})
        for _ in range(15):
            self.assertTrue(self.store.reserve_auction_slot(42))
        fixed = self.store.add_listing(44, 'Seller', {'id': 'fixed', 'rarity': '⚪ Common'}, 100)
        auction = self.store.add_listing(44, 'Seller', {'id': 'auction', 'rarity': '⚜️ Divine'},
                                         15000, 'auction', time.time() + 3600)
        self.assertTrue(self.store.place_bid(auction, 43, 'Bidder', 16000)['ok'])
        names = ('users', 'market', 'transactions', 'web_controls')
        before = {name: deepcopy(self.store._load(name)) for name in names}

        for uid in (42, 43):
            self.fixture.identify(uid)
            for path in ('/market', '/auction', '/harem', '/wallet'):
                with self.subTest(user=uid, path=path):
                    response = self.client.get(path, follow_redirects=False)
                    self.assertEqual(response.status_code, 404)
                    self.assertNotIn('Location', response.headers)
            # Every rarity and listing type must be unavailable, including
            # implicit fixed listings and the former minimum-price boundary.
            for index, rarity in enumerate(rarities):
                for listing_type in ('auction', 'fixed', '', None, 'unknown'):
                    payload = {'char_id': str(uid * 100 + index),
                               'price': web.AUCTION_MIN_PRICE.get(rarity, 100)}
                    if listing_type is not None:
                        payload['listing_type'] = listing_type
                    with self.subTest(user=uid, rarity=rarity, listing_type=listing_type):
                        self.assertEqual(self.post('/api/sell', payload).status_code, 404)
            requests = (
                ('POST', '/api/auction/bid/' + auction, {'amount': 20000}),
                ('POST', '/api/auction/close/' + auction, {}),
                ('POST', '/api/buy/' + fixed, {}),
                ('POST', '/api/lucky-buy/' + fixed, {'stake': 5}),
                ('POST', '/api/delist/' + auction, {}),
                ('POST', '/api/transfer', {'to_id': 44, 'amount': 10}),
                ('GET', '/api/user-lookup?q=Seller', None),
                ('GET', '/api/balance', None),
            )
            for method, path, payload in requests:
                with self.subTest(user=uid, method=method, path=path):
                    response = (self.post(path, payload) if method == 'POST'
                                else self.client.get(path, headers=self.fixture.headers))
                    self.assertEqual(response.status_code, 404)
                    self.assertNotIn('Location', response.headers)

        self.assertEqual(before, {name: deepcopy(self.store._load(name)) for name in names})
        reloaded = db.LocalWebDB()
        self.assertEqual(before, {name: deepcopy(reloaded._load(name)) for name in names})
        self.assertEqual(self.store.get_auction_quota(42)['used'], 15)
        self.assertEqual(self.store.get_auction_quota(43)['used'], 0)

    def test_admin_legacy_auction_delist_refunds_bid_and_keeps_quota(self):
        card = {'id': '9', 'name': 'Legacy card', 'rarity': '⚜️ Divine'}
        listing = self.store.add_listing(44, 'Seller', card, 15000, 'auction', time.time() + 3600)
        self.assertTrue(self.store.reserve_auction_slot(44))
        self.assertTrue(self.store.place_bid(listing, 43, 'Bidder', 20000)['ok'])
        self.assertEqual(self.store.get_balance(43), 80000)
        self.fixture.identify(43)
        self.assertEqual(self.client.get('/api/admin/listings').status_code, 401)
        self.assertEqual(self.post('/api/admin/delist/' + listing, {}).status_code, 401)
        self.assertIsNotNone(self.store.get_listing(listing))
        self.assertEqual(self.store.get_balance(43), 80000)
        self.fixture.identify(42)
        listings = self.client.get('/api/admin/listings')
        self.assertEqual(listings.status_code, 200)
        self.assertEqual(listings.json['count'], 1)
        self.assertEqual(self.client.post('/api/admin/delist/' + listing, json={}).status_code, 403)
        token = self.store.begin_action(42, 'api_admin_delist')
        self.assertTrue(token)
        self.assertEqual(self.post('/api/admin/delist/' + listing, {}).status_code, 429)
        self.assertIsNotNone(self.store.get_listing(listing))
        self.assertEqual(self.store.get_balance(43), 80000)
        self.store.finish_action(42, 'api_admin_delist', token)
        self.assertTrue(self.post('/api/admin/delist/' + listing, {}).json['ok'])
        self.assertIsNone(self.store.get_listing(listing))
        self.assertEqual(self.store.get_balance(43), 100000)
        self.assertEqual(self.store.get_harem(44), [card])
        self.assertEqual(self.store.get_auction_quota(44)['used'], 1)
        with patch('web_controls.time.time', return_value=time.time() + 2):
            self.assertFalse(self.post('/api/admin/delist/' + listing, {}).json['ok'])
        self.assertEqual(self.store.get_balance(43), 100000)
        self.assertEqual(self.store.get_harem(44), [card])

    def test_profile_retains_stored_avatar_without_exposing_balance(self):
        users = self.store._load('users')
        users['42']['avatar'] = 'https://example.com/avatar.png'
        self.store._u('users', users)
        response = self.client.get('/api/profile')
        self.assertEqual(response.status_code, 200)
        profile = response.json
        self.assertTrue(profile['ok'])
        self.assertTrue(profile['photo_url'].startswith('/media/'))
        self.assertEqual(profile['first_name'], 'Player')
        self.assertNotIn('balance', profile)
        self.assertNotIn('coins', profile)
        self.assertEqual(self.store.get_balance(42), 100000)

    def test_lucky_buy_admin_toggle_and_permissions_remain(self):
        listing = self.store.add_listing(44, 'Seller', {'id': 8, 'name': 'Card', 'rarity': 'Common'}, 100)
        before = self.store.get_balance(42)
        self.assertEqual(self.client.post('/api/admin/lucky-buy', json={'enabled': False}).status_code, 403)
        self.assertEqual(self.post('/api/admin/lucky-buy', {'enabled': 'false'}).status_code, 400)
        response = self.post('/api/admin/lucky-buy', {'enabled': False})
        self.assertTrue(response.json['ok'])
        self.assertFalse(response.json['enabled'])
        self.assertEqual(config_store.get('LUCKY_BUY_ENABLED'), '0')
        self.assertEqual(self.post('/api/lucky-buy/' + listing, {'stake': 5}).status_code, 404)
        self.assertEqual(self.post('/api/buy/' + listing, {}).status_code, 404)
        self.assertEqual(self.store.get_balance(42), before)
        self.assertIsNotNone(self.store.get_listing(listing))
        self.assertTrue(self.post('/api/admin/lucky-buy', {'enabled': True}).json['enabled'])
        self.assertEqual(config_store.get('LUCKY_BUY_ENABLED'), '1')
        self.assertEqual(self.post('/api/lucky-buy/' + listing, {'stake': 5}).status_code, 404)
        self.fixture.identify(43)
        self.assertEqual(self.post('/api/admin/lucky-buy', {'enabled': False}).status_code, 403)
        self.assertEqual(config_store.get('LUCKY_BUY_ENABLED'), '1')

    def test_ban_all_private_routes_and_unban_without_data_loss(self):
        card = {'id': 'ban-card', 'name': 'Retained', 'rarity': '⚪ Common'}
        self.store.add_char(43, card)
        self.assertTrue(self.post('/api/admin/web-ban', {'user_id': 43, 'banned': True}).json['ok'])
        # Set a verified session without visiting Home (which blocks this user).
        with self.client.session_transaction() as session: session['user_id'] = 43
        for path in ('/', '/admin', '/rocket', '/card-update', '/clean'):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 403, path)
            self.assertIn(b'User Is Banned', response.data)
            self.assertNotIn(b'<button', response.data)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
        response = self.client.get('/api/profile')
        self.assertEqual(response.status_code, 403)
        self.assertTrue(response.json['banned'])
        response = self.post('/api/rocket/bet', {'amount': 1})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(response.json['banned'])
        self.fixture.identify(42)
        self.assertEqual(self.post('/api/admin/web-ban', {'user_id': 42, 'banned': True}).status_code, 400)
        self.assertTrue(self.post('/api/admin/web-ban', {'user_id': 43, 'banned': False}).json['ok'])
        self.fixture.identify(43)
        self.assertEqual(self.client.get('/').status_code, 200)
        profile = self.client.get('/api/profile')
        self.assertEqual(profile.status_code, 200)
        self.assertEqual(profile.json['first_name'], 'Player')
        self.assertNotIn('balance', profile.json)
        self.assertEqual(self.store.get_balance(43), 100000)
        self.assertEqual(self.store.get_harem(43), [card])
        self.assertEqual(self.store.get_balance(44), 100000)
        self.assertEqual(self.post('/api/admin/web-ban', {'user_id': 44, 'banned': True}).status_code, 403)

    def test_banned_verified_telegram_login_is_blocked_before_user_mutation(self):
        from scripts.test_auth_security import mini_data, BOT_TOKEN
        self.store.set_web_ban(43, True)
        with self.client.session_transaction() as session: session.clear()
        with patch('app._bot_token', return_value=BOT_TOKEN), patch.object(self.store, 'ensure_user', wraps=self.store.ensure_user) as ensure:
            response = self.client.post('/auth/webapp', json={'initData': mini_data({'id': 43, 'first_name': 'Banned'})})
            self.assertEqual(response.status_code, 403)
            self.assertTrue(response.json['banned'])
            ensure.assert_not_called()
        self.assertEqual(self.client.get('/').status_code, 403)

    def test_valid_and_invalid_login_and_logout_csrf(self):
        from scripts.test_auth_security import mini_data, BOT_TOKEN
        with self.client.session_transaction() as session:
            session.clear()
            session.update(stale=True, csrf_token='old-synthetic-token')
        with patch('app._bot_token', return_value=BOT_TOKEN):
            bad = self.client.post('/auth/webapp', json={'initData': mini_data() + 'x'})
            self.assertEqual(bad.status_code, 403)
            with self.client.session_transaction() as session:
                self.assertNotIn('user_id', session)
            good = self.client.post('/auth/webapp', json={'initData': mini_data({'id': 43, 'first_name': 'Signed in'}), 'next': '/wallet'})
        self.assertEqual(good.status_code, 200)
        self.assertTrue(good.json['ok'])
        self.assertEqual(good.json['redirect'], '/')
        with self.client.session_transaction() as session:
            self.assertEqual(session['user_id'], 43)
            self.assertNotIn('stale', session)
        self.assertEqual(self.client.get('/').status_code, 200)
        with self.client.session_transaction() as session:
            csrf = session['csrf_token']
        self.assertNotEqual(csrf, 'old-synthetic-token')
        self.assertEqual(self.client.post('/logout').status_code, 403)
        self.assertEqual(self.client.post('/logout', headers={'X-CSRF-Token': csrf, 'Origin': 'https://evil.example'}).status_code, 403)
        self.assertEqual(self.client.post('/logout', headers={'X-CSRF-Token': csrf}).status_code, 302)
        self.assertEqual(self.client.get('/api/profile').status_code, 401)

    def test_maintenance_owner_bypass_and_user_restoration(self):
        # An empty environment override allows the persisted setting to take effect.
        with patch.dict('os.environ', {'MAINTENANCE_MODE': ''}):
            self.assertTrue(self.post('/api/admin/rocket/show', {'show': True}).json['ok'])
            self.fixture.identify(43)
            self.assertEqual(self.post('/api/admin/maintenance', {'enabled': True}).status_code, 401)
            self.assertEqual(self.client.get('/rocket').status_code, 200)
            self.fixture.identify(42)
            self.assertEqual(self.client.post('/api/admin/maintenance', json={'enabled': True}).status_code, 403)
            self.assertTrue(self.post('/api/admin/maintenance', {'enabled': True}).json['enabled'])
            self.assertEqual(self.client.get('/admin').status_code, 200)
            self.assertEqual(self.client.get('/api/rocket/state').status_code, 200)
            self.fixture.identify(43)
            self.assertEqual(self.client.get('/').status_code, 200)  # Home is intentionally exempt.
            page = self.client.get('/rocket')
            self.assertEqual(page.status_code, 503)
            self.assertIn(b'maintenance', page.data.lower())
            api = self.client.get('/api/rocket/state')
            self.assertEqual(api.status_code, 503)
            self.assertIn('maintenance', api.json['error'].lower())
            self.fixture.identify(42)
            self.assertFalse(self.post('/api/admin/maintenance', {'enabled': False}).json['enabled'])
            self.fixture.identify(43)
            self.assertEqual(self.client.get('/rocket').status_code, 200)
            self.assertEqual(self.client.get('/api/rocket/state').status_code, 200)

    def test_pool_reset_scope_csrf_and_permissions(self):
        self.store.add_lucky_pool(5000); self.store.add_rocket_pool(6000)
        self.assertEqual(self.client.post('/api/admin/pool/reset', json={'pool': 'lucky'}).status_code, 403)
        token = self.store.begin_action(42, 'admin_reset_pool')
        self.assertTrue(token)
        self.assertEqual(self.post('/api/admin/pool/reset', {'pool': 'lucky'}).status_code, 429)
        self.assertEqual(self.store.get_lucky_pool(), 5000)
        self.assertEqual(self.store.get_rocket_pool(), 6000)
        self.store.finish_action(42, 'admin_reset_pool', token)
        self.assertTrue(self.post('/api/admin/pool/reset', {'pool': 'lucky'}).json['ok'])
        self.assertEqual(self.store.get_lucky_pool(), 0)
        self.assertEqual(self.store.get_rocket_pool(), 6000)
        with patch('web_controls.time.time', return_value=time.time()+2):
            self.assertTrue(self.post('/api/admin/pool/reset', {'pool': 'rocket'}).json['ok'])
        self.assertEqual(self.store.get_rocket_pool(), 0)
        self.assertEqual(self.store.get_balance(42), 100000)
        self.fixture.identify(43)
        self.assertEqual(self.post('/api/admin/pool/reset', {'pool': 'lucky'}).status_code, 403)

    def test_concurrent_request_guard_and_token_ownership(self):
        action = 'api_wheel_spin'
        with ThreadPoolExecutor(max_workers=10) as pool:
            tokens = list(pool.map(lambda _: self.store.begin_action(43, action), range(10)))
        winner = next(t for t in tokens if t)
        self.assertEqual(sum(bool(t) for t in tokens), 1)
        self.store.finish_action(43, action, 'wrong-token')
        self.assertIsNone(self.store.begin_action(43, action))
        self.store.finish_action(43, action, winner)
        self.assertTrue(self.store.begin_action(43, action))
        self.assertTrue(self.store.begin_action(44, action))
        self.store.set_wheel_show(True)
        self.store.save_wheel_prizes([{'type': 'coins', 'value': 5, 'label': 'Synthetic prize', 'percent': 100}])
        self.store.add_redeem_code('SYNTHETIC', 1)
        token = self.store.begin_action(42, action)
        self.assertTrue(token)
        self.assertEqual(self.post('/api/wheel/spin', {'code': 'SYNTHETIC'}).status_code, 429)
        self.assertEqual(self.store.get_redeem_codes()[0]['uses'], 0)
        self.assertEqual(self.store.get_balance(42), 100000)
        self.store.finish_action(42, action, token)
        success = self.post('/api/wheel/spin', {'code': 'SYNTHETIC'})
        self.assertTrue(success.json['ok'], success.json)
        self.assertEqual(self.store.get_redeem_codes()[0]['uses'], 1)
        self.assertEqual(self.store.get_balance(42), 100500)
        self.assertEqual(self.post('/api/wheel/spin', {'code': 'SYNTHETIC'}).status_code, 409)
        self.assertEqual(self.store.get_balance(42), 100500)

    def test_rocket_duplicate_bet_guard_and_idempotent_cashout(self):
        self.assertTrue(self.post('/api/admin/rocket/show', {'show': True}).json['ok'])
        now = time.time()
        self.store.set_rocket_state({'round_id': 'synthetic-round', 'phase': 'BETTING_OPEN',
                                     'ends_at': now + 60, 'bets': {}, 'history': []})
        self.store.add_rocket_pool(10000)
        token = self.store.begin_action(42, 'api_rocket_bet')
        self.assertTrue(token)
        self.assertEqual(self.post('/api/rocket/bet', {'amount': 1, 'round_id': 'synthetic-round'}).status_code, 429)
        self.assertEqual(self.store.get_balance(42), 100000)
        self.assertEqual(self.store.get_rocket_pool(), 10000)
        self.store.finish_action(42, 'api_rocket_bet', token)
        bet = self.post('/api/rocket/bet', {'amount': 1, 'round_id': 'synthetic-round'})
        self.assertTrue(bet.json['ok'], bet.json)
        self.assertEqual(self.store.get_balance(42), 99900)
        self.assertEqual(self.store.get_rocket_pool(), 10100)
        with patch('web_controls.time.time', return_value=now + 2):
            self.assertEqual(self.post('/api/rocket/bet', {'amount': 1, 'round_id': 'synthetic-round'}).status_code, 409)
        self.assertEqual(self.store.get_balance(42), 99900)
        state = self.store.get_rocket_state()
        state.update(phase='RUNNING', started_at=now, crash_at=now + 60, crash_multiplier=10)
        self.store.set_rocket_state(state)
        token = self.store.begin_action(42, 'api_rocket_cashout')
        self.assertTrue(token)
        self.assertEqual(self.post('/api/rocket/cashout', {'round_id': 'synthetic-round'}).status_code, 429)
        self.assertEqual(self.store.get_balance(42), 99900)
        self.store.finish_action(42, 'api_rocket_cashout', token)
        with patch('web_controls.time.time', return_value=now + 5):
            paid = self.post('/api/rocket/cashout', {'round_id': 'synthetic-round'})
        self.assertTrue(paid.json['ok'], paid.json)
        payout = paid.json['payout']
        self.assertGreater(payout, 0)
        self.assertEqual(self.store.get_balance(42), 99900 + payout)
        self.assertEqual(self.store.get_rocket_pool(), 10100 - payout)
        with patch('web_controls.time.time', return_value=now + 7):
            replay = self.post('/api/rocket/cashout', {'round_id': 'synthetic-round'})
        self.assertTrue(replay.json['ok'])
        self.assertEqual(replay.json['payout'], payout)
        self.assertEqual(self.store.get_balance(42), 99900 + payout)
        self.assertEqual(self.store.get_rocket_pool(), 10100 - payout)

    def test_card_update_failed_mutation_refunds_usage_then_succeeds(self):
        source = {'id': '101', 'name': 'Source', 'rarity': '🟡 Legend'}
        target = {'id': '909', 'name': 'Target', 'rarity': '🪞 Supreme'}
        (self.fixture.root / 'characters.json').write_text(json.dumps({'909': target}))
        self.store.add_char(43, source)
        self.assertTrue(self.post('/api/admin/card-update/show', {'show': True}).json['ok'])
        self.fixture.identify(43)
        self.assertEqual(self.client.get('/card-update').status_code, 200)
        payload = {'source_id': '101', 'target_id': '909'}
        preview = self.post('/api/card-update/preview', payload)
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json['chance'], 0.02)
        token = self.store.begin_action(43, 'api_card_update_spin')
        self.assertTrue(token)
        self.assertEqual(self.post('/api/card-update/spin', payload).status_code, 429)
        self.assertEqual(self.store.get_harem(43), [source])
        self.assertEqual(self.store.get_card_update_usage(43)['daily_used'], 0)
        self.store.finish_action(43, 'api_card_update_spin', token)
        with patch('app.random.random', return_value=0), patch.object(self.store, 'replace_char', return_value=None):
            failed = self.post('/api/card-update/spin', payload)
        self.assertEqual(failed.status_code, 409)
        self.assertEqual(self.store.get_harem(43), [source])
        self.assertEqual(self.store.get_card_update_usage(43)['daily_used'], 0)
        with patch('app.random.random', return_value=0):
            success = self.post('/api/card-update/spin', payload)
        self.assertTrue(success.json['ok'], success.json)
        self.assertTrue(success.json['won'])
        self.assertEqual(self.store.get_harem(43), [target])
        self.assertEqual(self.store.get_card_update_usage(43)['daily_used'], 1)

    def test_mongo_operations_are_narrow_and_quota_update_atomic(self):
        mongo = object.__new__(db.MongoWebDB)
        mongo._web_controls = Mock(); mongo._settings = Mock(); mongo._rocket = Mock()
        mongo._web_controls.update_one.return_value.modified_count = 1
        self.assertTrue(mongo.reserve_auction_slot(43))
        query, update = mongo._web_controls.update_one.call_args.args
        self.assertIn('$expr', query)
        self.assertEqual(update[0]['$set']['counts.43']['$add'][1], 1)
        mongo.reset_web_pool('lucky')
        mongo._settings.update_one.assert_called_once_with({'_id': 'lucky_pool'}, {'$set': {'coins': 0}}, upsert=True)
        mongo._rocket.update_one.assert_not_called()
        mongo.set_web_ban(43, False)
        mongo._web_controls.delete_one.assert_called_once_with({'_id': 'ban:43'})


class VideoTests(unittest.TestCase):
    def test_bundled_transcode_dimensions_format_cache_ranges_and_invalid_input(self):
        with tempfile.TemporaryDirectory() as directory:
            source=Path(directory)/'source.webm'; output=Path(directory)/'converted.mp4'
            subprocess.run([get_ffmpeg_exe(),'-v','error','-f','lavfi','-i','testsrc2=size=1280x720:rate=15',
                            '-t','1','-c:v','libvpx','-threads','2',str(source)],check=True)
            transcode_480p(str(source),str(output))
            frames=read_frames(str(output))
            metadata=next(frames)
            self.assertEqual(metadata['codec'],'h264')
            self.assertLessEqual(metadata['size'][1],480)
            self.assertLessEqual(metadata['size'][0],854)
            self.assertIn('yuv420p',metadata['pix_fmt'])
            self.assertTrue(next(frames))  # Decode a real output frame with the bundled binary.
            frames.close()
            self.assertLessEqual(output.stat().st_size,4*1024*1024)
            webm=Path(directory)/'converted.webm'
            transcode_480p(str(source),str(webm),'webm')
            frames=read_frames(str(webm)); metadata=next(frames)
            self.assertEqual(metadata['codec'],'vp9'); self.assertTrue(next(frames)); frames.close()
            raw=output.read_bytes(); self.assertLess(raw.index(b'moov'),raw.index(b'mdat'))
            response=Mock(status_code=200,headers={'Content-Type':'video/webm'})
            response.iter_content.return_value=[source.read_bytes()]
            client=web.app.test_client()
            url='/media/'+web._media_token('https://example.com/synthetic.webm')+'?q=480'
            with patch('app._MEDIA_CACHE_DIR',directory), patch('app._req.get',return_value=response) as get:
                first=client.get(url); self.assertEqual(first.status_code,200)
                self.assertEqual(first.mimetype,'video/mp4')
                second=client.get(url,headers={'Range':'bytes=0-99'})
                self.assertEqual(second.status_code,206); self.assertEqual(len(second.data),100)
                self.assertEqual(get.call_count,1)
                conditional=client.get(url,headers={'If-None-Match':first.headers['ETag']})
                self.assertEqual(conditional.status_code,304)
                conditional.close(); second.close(); first.close()
            bad=Path(directory)/'bad'; bad.write_text('invalid video')
            with self.assertRaises(ValueError): transcode_480p(str(bad),str(output))


if __name__=='__main__': unittest.main()
