"""Legacy auction price metadata, removed routes and settlement integrity.

Seller-side range validation disappeared with /api/sell. Storage accepts
historical prices directly; these tests do not claim it enforces those ranges.
"""
from copy import deepcopy
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as web
import db
from scripts import test_admin_branding as branding


RANGES = {'⛩️ Universal': (1500000, 2000000), '🌸 Special Edition': (600000, 1000000),
          '🪞 Supreme': (200000, 330000), '✨ Cataphract': (105000, 170000),
          '⚡️ CrossVerse': (60000, 90000), '⚜️ Divine': (15000, 23000), '💮 Mythical': (5000, 7500)}


class AuctionPricingTests(unittest.TestCase):
    def setUp(self):
        self.fixture = branding.BrandingTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = db.get_db()
        self.client = self.fixture.client

    def identify(self, uid):
        self.store.ensure_user(uid, 'Test', '')
        self.store.add_coins(uid, 100000)
        self.fixture.identify(uid)

    def sell(self, char_id, price):
        return self.client.post('/api/sell', json={
            'char_id': char_id, 'price': price, 'listing_type': 'auction',
        }, headers=self.fixture.headers)

    def account_snapshot(self):
        return {name: deepcopy(self.store._load(name))
                for name in ('users', 'market', 'transactions', 'web_controls')}

    def test_legacy_rarity_ranges_and_boundary_prices_are_preserved_in_storage(self):
        for offset, (rarity, (low, high)) in enumerate(RANGES.items()):
            self.assertEqual(web.AUCTION_MIN_PRICE[rarity], low)
            self.assertEqual(web.AUCTION_MAX_PRICE[rarity], high)
            self.assertTrue(web.is_auctionable(rarity))
            for side, boundary in enumerate((low, high)):
                uid = 100 + offset * 2 + side
                self.identify(uid)
                char = {'id': str(uid), 'name': 'Card', 'rarity': rarity}
                self.store.add_char(uid, char)
                before = self.account_snapshot()
                quota = self.store.get_auction_quota(uid)
                for price in (low - 1, low, high, high + 1):
                    with self.subTest(rarity=rarity, boundary=boundary, price=price):
                        # Neither valid nor invalid prices can create a web listing.
                        self.assertEqual(self.sell(char['id'], price).status_code, 404)
                        self.assertEqual(self.account_snapshot(), before)
                        self.assertEqual(self.store.get_balance(uid), 100000)
                        self.assertEqual(self.store.get_harem(uid), [char])
                        self.assertEqual(self.store.get_auction_quota(uid), quota)
                self.assertEqual(self.client.get('/harem').status_code, 404)
                # Construct a synthetic pre-existing listing, not a web sale.
                stored_char = self.store.remove_char(uid, char['id'])
                lid = self.store.add_listing(uid, 'Test', stored_char, boundary,
                                             'auction', time.time() + 3600)
                self.assertEqual(self.store.get_listing(lid)['price'], boundary)
                self.assertEqual(db.LocalWebDB().get_listing(lid)['price'], boundary)

        for rarity in ('⚪ Common', '🔵 Rare', '🟤 Medium', '🟡 Legend'):
            self.assertFalse(web.is_auctionable(rarity))

    def test_removed_sell_route_is_unavailable_to_owner_and_preserves_data(self):
        self.identify(42)
        char = {'id': 'owned', 'rarity': '💮 Mythical'}
        self.store.add_char(42, char)
        before = self.account_snapshot()
        for price in (5000, 7500, 7501):
            with self.subTest(price=price):
                self.assertEqual(self.sell('owned', price).status_code, 404)
                self.assertEqual(self.account_snapshot(), before)
                self.assertEqual(self.store.get_harem(42), [char])
                self.assertEqual(self.store.get_balance(42), 100000)
                self.assertEqual(self.store.get_auction_quota(42)['used'], 0)
        self.assertEqual(before, {name: db.LocalWebDB()._load(name) for name in before})

    def test_bid_can_exceed_listing_ceiling_and_seller_gets_full_winning_bid(self):
        self.identify(43)
        self.identify(44)
        self.identify(42)
        char = {'id': 'prize', 'rarity': '💮 Mythical', 'name': 'Prize'}
        self.store.add_char(42, char)
        stored_char = self.store.remove_char(42, 'prize')
        lid = self.store.add_listing(42, 'Seller', stored_char, 7500, 'auction', time.time() + 3600)
        seller_before = self.store.get_balance(42)
        self.assertFalse(self.store.place_bid(lid, 43, 'Bidder', 7499)['ok'])
        self.assertEqual(self.store.get_balance(43), 100000)

        for uid, cents, dollars in ((43, 10000, 100), (44, 12500, 125)):
            self.fixture.identify(uid)
            before = self.account_snapshot()
            response = self.client.post('/api/auction/bid/' + lid, json={'amount': dollars},
                                        headers=self.fixture.headers)
            self.assertEqual(response.status_code, 404)
            self.assertEqual(self.account_snapshot(), before)
            self.assertTrue(self.store.place_bid(lid, uid, 'Bidder', cents)['ok'])

        self.assertGreater(12500, web.AUCTION_MAX_PRICE['💮 Mythical'])
        self.assertEqual(self.store.get_balance(43), 100000)  # outbid funds refunded
        self.assertEqual(self.store.get_balance(44), 87500)   # winning bid reserved
        self.assertFalse(self.store.place_bid(lid, 43, 'Bidder', 12500)['ok'])
        market = self.store._load('market')
        market[lid]['ends_at'] = time.time() - 1
        self.store._u('market', market)
        before = self.account_snapshot()
        self.assertEqual(self.client.get('/auction').status_code, 404)
        self.assertEqual(self.client.get('/').status_code, 200)
        self.assertEqual(self.account_snapshot(), before)  # no implicit settlement
        self.assertEqual(before, {name: db.LocalWebDB()._load(name) for name in before})
        self.assertEqual(self.client.post('/api/auction/close/' + lid, json={},
                                          headers=self.fixture.headers).status_code, 404)
        self.assertEqual(self.account_snapshot(), before)

        with patch('app.time.time', return_value=market[lid]['ends_at'] + 1):
            web._settle_expired_auctions(self.store)
        self.assertEqual(self.store.get_balance(42), seller_before + 12500)
        self.assertEqual(self.store.get_harem(44), [char])
        self.assertIsNone(self.store.get_listing(lid))
        self.assertFalse(self.store.close_auction(lid, 42)['ok'])
        self.assertEqual(self.store.get_balance(42), seller_before + 12500)
        wins = self.store.get_auction_wins(44)
        self.assertEqual(len(wins), 1)
        self.assertEqual(wins[0]['amount'], 12500)
        self.assertEqual(wins[0]['details']['char'], char)
        self.assertEqual(db.LocalWebDB().get_auction_wins(44)[0]['amount'], 12500)


if __name__ == '__main__':
    unittest.main()
