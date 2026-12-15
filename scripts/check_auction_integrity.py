"""Opt-in real MongoDB transaction checks. Only a fresh synthetic database is mutated.
TEST_MONGO_URI=mongodb://127.0.0.1:27018/?replicaSet=clean-test PYTHONPATH=. python scripts/check_auction_integrity.py
"""
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import os
import time
import uuid
import db
import app as web

store=db.MongoWebDB(os.environ['TEST_MONGO_URI'],'auction_test_'+uuid.uuid4().hex)
try:
    for uid in range(1,15):
        store.ensure_user(uid,'Synthetic','');store.add_coins(uid,100000)
    card={'id':'prize','name':'Test','rarity':'💮 Mythical'}
    lid=store.add_listing(1,'Seller',card,7500,'auction',time.time()+3600)
    with ThreadPoolExecutor(max_workers=12) as pool:
        bids=list(pool.map(lambda uid:store.place_bid(lid,uid,'Bidder',10000+uid*100),range(2,14)))
    accepted=[r['bid'] for r in bids if r['ok']]
    winner=max(accepted,key=lambda b:b['amount'])
    assert store.get_listing(lid)['highest_bid']['amount']==winner['amount']
    for uid in range(2,14):
        assert store.get_balance(uid)==100000-(winner['amount'] if uid==winner['bidder_id'] else 0)
    assert not store.close_auction(lid,14)['ok']
    # A failure after updating balances must roll back the listing, card and money.
    with patch.object(store,'log_transaction',side_effect=RuntimeError('synthetic transaction failure')):
        try:store.close_auction(lid,1)
        except RuntimeError:pass
        else:raise AssertionError('Expected injected failure')
    assert store.get_listing(lid) is not None and store.get_balance(1)==100000
    assert store.get_harem(winner['bidder_id'])==[]
    with ThreadPoolExecutor(max_workers=12) as pool:
        closed=list(pool.map(lambda _:store.close_auction(lid,1),range(12)))
    assert sum(r['ok'] for r in closed)==1
    assert store.get_balance(1)==100000+winner['amount']
    assert len(store.get_harem(winner['bidder_id']))==1
    assert sum(store.get_balance(uid) for uid in range(1,15))==1400000
    # A new bid and a close may race; whichever commits first defines the outcome.
    racing=store.add_listing(1,'Seller',{**card,'id':'race'},5000,'auction',time.time()+3600)
    assert store.place_bid(racing,2,'First',6000)['ok']
    seller_before=store.get_balance(1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        late=pool.submit(store.place_bid,racing,3,'Late',15000)
        close=pool.submit(store.close_auction,racing,1)
        late_result,close_result=late.result(),close.result()
    assert close_result['ok']
    assert close_result['price']==(15000 if late_result['ok'] else 6000)
    assert store.get_balance(1)==seller_before+close_result['price']
    assert sum(store.get_balance(uid) for uid in range(1,15))==1400000
    # Expiry invokes the same production settlement path without the missing helper.
    expired=store.add_listing(1,'Seller',{**card,'id':'expired'},5000,'auction',time.time()+3600)
    assert store.place_bid(expired,4,'Winner',9000)['ok']
    from bson import ObjectId
    store._market.update_one({'_id':ObjectId(expired)},{'$set':{'ends_at':time.time()-1}})
    seller_before=store.get_balance(1)
    web._settle_expired_auctions(store)
    assert store.get_listing(expired) is None and store.get_balance(1)==seller_before+9000
    assert any(c['id']=='expired' for c in store.get_harem(4))
    # No-bid expiry returns exactly one card; cancellation refunds the reserved bid.
    empty=store.add_listing(1,'Seller',{**card,'id':'empty'},5000,'auction',time.time()-1)
    web._settle_expired_auctions(store)
    assert sum(c['id']=='empty' for c in store.get_harem(1))==1
    cancel=store.add_listing(1,'Seller',{**card,'id':'cancel'},5000,'auction',time.time()+3600)
    before=store.get_balance(5);assert store.place_bid(cancel,5,'Cancel bidder',6000)['ok']
    assert store.delist_listing(cancel)
    assert store.get_balance(5)==before and store.get_listing(cancel) is None
    assert not store.delist_listing(cancel)
    print('Mongo auctions: full highest-bid payout, uncapped bids, concurrent bid/close, rollback, expiry and cancellation passed')
finally:
    store._client.drop_database(store._users.database.name)
    store._client.close()
