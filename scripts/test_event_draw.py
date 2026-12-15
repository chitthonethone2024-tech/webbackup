"""Synthetic regressions for weighted Event draws and cash wallet rewards."""
from copy import deepcopy
from pathlib import Path
import os
import json
import subprocess
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch
from imageio_ffmpeg import get_ffmpeg_exe
from pymongo.errors import NetworkTimeout
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as web
import db

ORIGINAL_EVENT_CONFIG = web._event_config


class EventDrawTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        patches = [
            patch("db.LocalWebDB._DIR", root),
            patch("db._db", None),
            patch("app.is_configured", lambda: True),
            patch("app._owner_id", lambda: "7"),
            patch("app._cfg", lambda *_args: ""),
            patch.dict(os.environ, {"VERCEL": "0", "MONGO_URI": "", "MAINTENANCE_MODE": "0"}),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.config = {
            **deepcopy(web.EVENT_DEFAULT),
            "enabled": True,
            "cost_1": 100,
            "cost_10": 900,
            "rarity_weights": [],
            "event_cards": [],
        }
        self.config_patch = patch("app._event_config", side_effect=lambda: deepcopy(self.config))
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)
        self.client = web.app.test_client()
        self.store = db.get_db()
        self.store.ensure_user(7, "Tester", "")
        self.store.add_coins(7, 2500)
        with self.client.session_transaction() as session:
            session.update(user_id=7, first_name="Tester", csrf_token="test-csrf")
        self.headers = {"X-CSRF-Token": "test-csrf"}

    def draw(self, count, request_id=None):
        payload = {"count": count}
        if request_id:
            payload["request_id"] = request_id
        return self.client.post("/api/event/draw", json=payload, headers=self.headers)

    def test_ten_draws_credit_each_dollar_reward_and_do_not_charge_coins(self):
        self.config["money_rewards"] = [{"kind": "money", "amount": 50, "weight": 100}]
        response = self.draw(10)
        self.assertEqual(response.status_code, 200)
        result = response.json
        self.assertEqual(len(result["rewards"]), 10)
        self.assertTrue(all(reward["label"] == "$0.50" for reward in result["rewards"]))
        self.assertEqual(result["balance"], 2100)  # $25 - $9 draw + $5 in rewards
        self.assertEqual(result["balance_display"], "$21.00")
        self.assertEqual(self.store.get_balance(7), 2100)
        self.assertEqual(result["event_keys"], 1)
        self.assertTrue(result["event_key_awarded"])

    def test_custom_cash_amount_is_awarded_in_cents(self):
        self.config["money_rewards"] = [{"kind": "money", "amount": 125, "weight": 100}]
        response = self.draw(1)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["rewards"][0]["amount"], 125)
        self.assertEqual(response.json["rewards"][0]["label"], "$1.25")
        self.assertEqual(response.json["balance"], 2525)

    def test_repeating_the_same_ten_draw_request_does_not_charge_or_reward_twice(self):
        self.config["money_rewards"] = [{"kind": "money", "amount": 50, "weight": 100}]
        request_id = str(uuid.uuid4())
        first = self.draw(10, request_id)
        retry = self.draw(10, request_id)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(first.json["rewards"], retry.json["rewards"])
        self.assertEqual(retry.json["balance"], first.json["balance"])
        self.assertEqual(retry.json["event_keys"], first.json["event_keys"])
        self.assertTrue(retry.json["replayed"])
        self.assertEqual(self.store.get_balance(7), 2100)
        self.assertEqual(len(self.store.get_user(7)["event_draw_requests"]), 1)

    def test_ambiguous_network_timeout_can_be_retried_without_duplicate_rewards(self):
        self.config["money_rewards"] = [{"kind": "money", "amount": 50, "weight": 100}]
        request_id = str(uuid.uuid4())
        settle = self.store.settle_event_draw
        calls = {"count": 0}

        def commit_then_timeout(*args, **kwargs):
            result = settle(*args, **kwargs)
            calls["count"] += 1
            if calls["count"] == 1:
                raise NetworkTimeout("simulated response timeout")
            return result

        with patch.object(self.store, "settle_event_draw", side_effect=commit_then_timeout):
            failed_response = self.draw(10, request_id)
            retried_response = self.draw(10, request_id)
        self.assertEqual(failed_response.status_code, 503)
        self.assertTrue(failed_response.json["retryable"])
        self.assertEqual(retried_response.status_code, 200)
        self.assertTrue(retried_response.json["replayed"])
        self.assertEqual(self.store.get_balance(7), 2100)
        self.assertEqual(self.store.get_event_state(7, web._event_key_id(self.config))["keys"], 1)

    def test_concurrent_unique_draws_never_overspend_the_wallet(self):
        event_id = web._event_key_id(self.config)
        requests = [str(uuid.uuid4()) for _ in range(20)]
        with ThreadPoolExecutor(max_workers=12) as executor:
            results = list(executor.map(
                lambda request_id: self.store.settle_event_draw(7, 900, 0, event_id, 1, [], [], request_id),
                requests,
            ))
        successful = [result for result in results if result["ok"]]
        self.assertEqual(len(successful), 2)
        self.assertEqual(self.store.get_balance(7), 700)
        self.assertEqual(self.store.get_event_state(7, event_id)["keys"], 2)

    def test_concurrent_duplicate_request_id_is_applied_once(self):
        request_id = str(uuid.uuid4())
        event_id = web._event_key_id(self.config)
        with ThreadPoolExecutor(max_workers=10) as executor:
            results = list(executor.map(
                lambda _: self.store.settle_event_draw(
                    7, 900, 500, event_id, 1, [{"kind": "money", "amount": 500}], [], request_id,
                ),
                range(10),
            ))
        self.assertTrue(all(result["ok"] for result in results))
        self.assertEqual(sum(not result["replayed"] for result in results), 1)
        self.assertEqual(self.store.get_balance(7), 2100)
        self.assertEqual(self.store.get_event_state(7, event_id)["keys"], 1)

    def test_single_draw_does_not_award_an_event_key(self):
        self.config["money_rewards"] = [{"kind": "thanks", "amount": 0, "weight": 100}]
        response = self.draw(1)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["event_keys"], 0)
        self.assertFalse(response.json["event_key_awarded"])

    def test_six_key_card_claim_deducts_six_keys(self):
        card = {"id": 40, "name": "Six Key Waifu", "rarity": "🔵 Rare"}
        self.store._u("characters", {"40": card})
        self.config["event_cards"] = [{"id": "40", "weight": 1, "keys_required": 6}]
        event_id = web._event_key_id(self.config)
        self.store.add_event_key(7, event_id, 6)

        claimed = self.client.post("/api/event/claim", json={"card_id": "40"}, headers=self.headers)
        self.assertEqual(claimed.status_code, 200)
        self.assertEqual(claimed.json["event_keys"], 0)
        self.assertTrue(self.store.get_harem(7)[0]["event_key_claimed"])

    def test_eight_key_card_claim_rejects_short_balance_then_redeems_once(self):
        card = {"id": 41, "name": "Limited Waifu", "rarity": "🟡 Legend", "image_url": "https://example.test/card.jpg"}
        self.store._u("characters", {"41": card})
        self.config["event_cards"] = [{"id": "41", "weight": 1, "keys_required": 8}]
        event_id = web._event_key_id(self.config)
        self.store.add_event_key(7, event_id, 7)

        insufficient = self.client.post("/api/event/claim", json={"card_id": "41"}, headers=self.headers)
        self.assertEqual(insufficient.status_code, 402)
        self.assertEqual(insufficient.json["event_keys"], 7)
        self.assertEqual(self.store.get_harem(7), [])

        self.store.add_event_key(7, event_id, 1)
        claimed = self.client.post("/api/event/claim", json={"card_id": "41"}, headers=self.headers)
        self.assertEqual(claimed.status_code, 200)
        self.assertEqual(claimed.json["event_keys"], 0)
        self.assertTrue(self.store.get_harem(7)[0]["event_key_claimed"])

        repeated = self.client.post("/api/event/claim", json={"card_id": "41"}, headers=self.headers)
        self.assertIn(repeated.status_code, (409, 429))
        self.assertEqual(len(self.store.get_harem(7)), 1)

    def test_owner_custom_key_cost_can_be_redeemed(self):
        card = {"id": 43, "name": "Custom Cost Waifu", "rarity": "💮 Mythical"}
        self.store._u("characters", {"43": card})
        self.config["event_cards"] = [{"id": "43", "weight": 1, "keys_required": 13}]
        event_id = web._event_key_id(self.config)
        self.store.add_event_key(7, event_id, 12)

        insufficient = self.client.post("/api/event/claim", json={"card_id": "43"}, headers=self.headers)
        self.assertEqual(insufficient.status_code, 402)
        self.store.add_event_key(7, event_id, 1)
        claimed = self.client.post("/api/event/claim", json={"card_id": "43"}, headers=self.headers)
        self.assertEqual(claimed.status_code, 200)
        self.assertEqual(claimed.json["event_keys"], 0)

    def test_local_database_claim_is_atomic_under_concurrent_retries(self):
        event_id = web._event_key_id(self.config)
        self.store.add_event_key(7, event_id, 8)
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(
                lambda _: self.store.claim_event_card(7, event_id, "99", 8, {"id": "99", "name": "Once Only"}),
                range(8),
            ))
        self.assertEqual(sum(result["ok"] for result in results), 1)
        self.assertEqual(self.store.get_event_state(7, event_id)["keys"], 0)
        self.assertEqual(len(self.store.get_harem(7)), 1)

    def test_claim_endpoint_only_accepts_cards_in_active_event(self):
        response = self.client.post("/api/event/claim", json={"card_id": "missing"}, headers=self.headers)
        self.assertEqual(response.status_code, 404)

    def test_event_page_renders_live_key_total_and_redeem_cost(self):
        self.store._u("characters", {"41": {"id": 41, "name": "Limited Waifu", "rarity": "🟡 Legend"}})
        self.config["event_cards"] = [{"id": "41", "weight": 0, "keys_required": 13}]
        self.store.add_event_key(7, web._event_key_id(self.config), 3)
        response = self.client.get("/event")
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="eventKeyCount">3</strong>', html)
        self.assertIn('"keys_required": 13', html)
        self.assertIn('"name": "Limited Waifu"', html)

    def test_event_cards_include_image_and_video_previews(self):
        self.store._u("characters", {
            "45": {"id": 45, "name": "Image Card", "poto": "https://example.test/card.jpg"},
            "46": {"id": 46, "name": "Video Card", "video_url": "https://example.test/clip.mp4"},
        })
        self.config["event_cards"] = [{"id": "45"}, {"id": "46"}]
        with web.app.test_request_context():
            cards = web._event_redeem_cards(self.config, self.store, 7)["cards"]
        by_id = {card["id"]: card for card in cards}
        self.assertIn("w=640", by_id["45"]["image_url"])
        self.assertIn("w=1600", by_id["45"]["full_image_url"])
        self.assertTrue(by_id["46"]["image_url"].endswith("p=1"))
        self.assertTrue(by_id["46"]["video_url"].endswith("q=480"))
        html = self.client.get("/event").get_data(as_text=True)
        js = (Path(__file__).resolve().parents[1] / "static/js/event.js").read_text()
        self.assertIn('id="eventMediaViewer"', html)
        self.assertIn("showEventMedia(mediaButton)", js)
        self.assertIn("hideEventMedia();", js)

    def test_video_poster_proxy_returns_an_image_preview(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "sample.mp4"
            ffmpeg = get_ffmpeg_exe()
            subprocess.run([
                ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                "color=c=purple:s=64x48:d=0.5", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-y", str(source),
            ], check=True, timeout=20)
            media_response = Mock(status_code=200, headers={"Content-Type": "video/mp4"})
            media_response.iter_content.side_effect = lambda chunk_size: iter([source.read_bytes()])
            token = web._media_token("https://example.test/sample.mp4")
            with patch("app._MEDIA_CACHE_DIR", folder), patch("app._req.get", return_value=media_response):
                response = self.client.get(f"/media/{token}?p=1")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.mimetype, "image/jpeg")
                self.assertTrue(response.data.startswith(b"\xff\xd8"))
                response.close()
            media_response.close.assert_called_once()

    def test_legacy_redeem_costs_migrate_from_four_five_to_six_eight(self):
        legacy = {"event_cards": [
            {"id": "41", "weight": 1, "keys_required": 4},
            {"id": "42", "weight": 1, "keys_required": 5},
        ]}
        with patch("app._cfg", side_effect=lambda key, default="": json.dumps(legacy) if key == "EVENT_CONFIG" else default):
            config = ORIGINAL_EVENT_CONFIG()
        self.assertEqual([card["keys_required"] for card in config["event_cards"]], [6, 8])
        self.assertEqual(config["event_key_cost_version"], 2)

        custom = {"event_key_cost_version": 2, "event_cards": [
            {"id": "41", "weight": 1, "keys_required": 4},
            {"id": "42", "weight": 1, "keys_required": 5},
        ]}
        with patch("app._cfg", side_effect=lambda key, default="": json.dumps(custom) if key == "EVENT_CONFIG" else default):
            config = ORIGINAL_EVENT_CONFIG()
        self.assertEqual([card["keys_required"] for card in config["event_cards"]], [4, 5])

    def test_non_object_event_config_falls_back_safely(self):
        with patch("app._cfg", side_effect=lambda key, default="": "[]" if key == "EVENT_CONFIG" else default):
            config = ORIGINAL_EVENT_CONFIG()
        self.assertEqual(config["event_cards"], [])
        self.assertEqual(config["event_key_cost_version"], 2)

    def test_event_music_volume_and_mute_controls_render_when_music_is_configured(self):
        self.config["music_url"] = "https://example.test/event-theme.mp3"
        response = self.client.get("/event")
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="eventMusicVolume"', html)
        self.assertIn('id="eventMusicMute"', html)
        self.assertIn('id="eventMusicToggle"', html)
        self.assertIn('id="eventMusic"', html)
        menu_start = html.index('id="mobileMenu"')
        menu_end = html.index('<!-- Flash/toast container -->', menu_start)
        menu_html = html[menu_start:menu_end]
        self.assertIn('id="appSizeLabel"', menu_html)
        self.assertIn('class="event-audio-control"', menu_html)

    def test_thank_you_is_a_valid_non_cash_reward(self):
        self.config["money_rewards"] = [{"kind": "thanks", "amount": 0, "weight": 100}]
        response = self.draw(1)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["rewards"][0]["label"], "Thank You")
        self.assertEqual(response.json["balance"], 2400)  # Only the $1 draw cost is deducted.

    def test_default_money_reward_weight_exceeds_the_default_card_weight(self):
        money_weight = sum(item["weight"] for item in web.EVENT_DEFAULT["money_rewards"])
        card_weight = sum(item["weight"] for item in web.EVENT_DEFAULT["rarity_weights"])
        self.assertGreater(money_weight, card_weight)

    def test_money_pool_is_weighted_above_configured_cards(self):
        self.store._u("characters", {"1": {"id": "1", "name": "Test card", "rarity": "⚪ Common"}})
        self.config["rarity_weights"] = [{"rarity": "⚪ Common", "weight": 100}]
        self.config["money_rewards"] = [{"kind": "money", "amount": 50, "weight": 1}]
        captured = []

        def choose(prizes):
            captured.extend(prizes)
            index = next(i for i, prize in enumerate(prizes) if prize["kind"] == "money")
            return prizes[index], index

        with patch("app._pick_prize", side_effect=choose):
            response = self.draw(1)
        self.assertEqual(response.status_code, 200)
        card_weight = sum(prize["percent"] for prize in captured if prize["kind"] in {"event", "rarity"})
        money_weight = sum(prize["percent"] for prize in captured if prize["kind"] in {"money", "thanks"})
        self.assertGreaterEqual(money_weight, card_weight * 1.5)

    def test_admin_can_save_dollar_costs_and_prize_weights(self):
        saved = {}
        payload = {
            "enabled": True,
            "title": "Test event",
            "description": "Test",
            "cost_1": 125,
            "cost_10": 1000,
            "rarity_weights": [],
            "event_cards": [],
            "money_rewards": [
                {"kind": "thanks", "amount": 0, "weight": 75},
                {"kind": "money", "amount": 50, "weight": 50},
                {"kind": "money", "amount": 125, "weight": 40},
                {"kind": "money", "amount": 200, "weight": 30},
                {"kind": "money", "amount": 50000, "weight": 20},
            ],
        }
        with patch("app._cfg_save", side_effect=saved.update), patch("app._cfg_reload"):
            response = self.client.post("/api/admin/event", json=payload, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        persisted = json.loads(saved["EVENT_CONFIG"])
        self.assertEqual(persisted["cost_1"], 125)
        self.assertEqual(persisted["cost_10"], 1000)
        self.assertEqual(persisted["money_rewards"], payload["money_rewards"])

    def test_admin_accepts_custom_cash_reward_and_rejects_invalid_amounts(self):
        saved = {}
        payload = {
            "enabled": True, "title": "Cash test", "description": "Test",
            "cost_1": 100, "cost_10": 900,
            "rarity_weights": [], "event_cards": [],
            "money_rewards": [{"kind": "thanks", "amount": 0, "weight": 100},
                              {"kind": "money", "amount": 125, "weight": 50}],
        }
        with patch("app._cfg_save", side_effect=saved.update), patch("app._cfg_reload"):
            accepted = self.client.post("/api/admin/event", json=payload, headers=self.headers)
            self.assertEqual(accepted.status_code, 200)
            self.assertEqual(json.loads(saved["EVENT_CONFIG"])["money_rewards"][1]["amount"], 125)
            for invalid_amount in (0, -1, 100001, 12.5, True):
                payload["money_rewards"][1]["amount"] = invalid_amount
                rejected = self.client.post("/api/admin/event", json=payload, headers=self.headers)
                self.assertEqual(rejected.status_code, 400, f"amount {invalid_amount!r} should be rejected")
        admin_template = Path(web.app.template_folder, "admin.html").read_text()
        self.assertIn('class="form-input event-money-amount" type="number" min="0.01" max="1000" step="0.01"', admin_template)
        self.assertIn("event-money-amount')?.value", admin_template)

    def test_admin_saves_custom_key_costs_and_rejects_invalid_values(self):
        admin_template = Path(web.app.template_folder, "admin.html").read_text()
        self.assertIn('type="number" min="1" max="1000000" step="1"', admin_template)
        self.store._u("characters", {
            "41": {"id": 41, "name": "Limited Waifu", "rarity": "🟡 Legend"},
            "42": {"id": 42, "name": "Second Waifu", "rarity": "🔵 Rare"},
        })
        saved = {}
        payload = {
            "enabled": True, "title": "Test event", "description": "Test",
            "cost_1": 100, "cost_10": 900,
            "rarity_weights": [], "money_rewards": [],
            "event_cards": [
                {"id": "41", "weight": 2, "keys_required": 13},
                {"id": "42", "weight": 1, "keys_required": 27},
            ],
        }
        with patch("app._cfg_save", side_effect=saved.update), patch("app._cfg_reload"):
            response = self.client.post("/api/admin/event", json=payload, headers=self.headers)
            self.assertEqual(response.status_code, 200)
            saved_config = json.loads(saved["EVENT_CONFIG"])
            self.assertEqual([card["keys_required"] for card in saved_config["event_cards"]], [13, 27])
            self.assertEqual(saved_config["event_key_cost_version"], 2)
            payload["event_cards"][0]["keys_required"] = 1.5
            invalid = self.client.post("/api/admin/event", json=payload, headers=self.headers)
        self.assertEqual(invalid.status_code, 400)

    def test_event_page_shows_dollars_and_a_dismissible_five_column_results_grid(self):
        response = self.client.get("/event")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("$1.00", html)
        self.assertIn("$9.00", html)
        self.assertIn("$25.00", html)
        self.assertIn('id="retryEventDraw"', html)
        self.assertIn('id="eventBalance"', html)
        self.assertIn('id="openEventBox"', html)
        self.assertIn('id="eventCardsModal"', html)
        self.assertIn('id="eventKeyCount"', html)
        self.assertIn('id="eventOpening"', html)
        self.assertIn('data-cost-cents="100"', html)
        self.assertNotIn(" coins", html)
        self.assertIn("id=\"closeEventResults\"", html)
        css = Path(web.app.static_folder, "css", "event.css").read_text()
        self.assertRegex(css, r"grid-template-columns:\s*repeat\(5,\s*minmax\(0,\s*1fr\)\)")
        self.assertIn(".event-toolbar", css)
        self.assertIn(".event-balance", css)
        js = Path(web.app.static_folder, "js", "event.js").read_text()
        self.assertIn("closeResults?.addEventListener", js)
        self.assertIn("rewards.forEach", js)
        self.assertIn("updateBalance(startingBalance - drawRequest.cost)", js)
        self.assertIn("updateBalance(data.balance)", js)
        self.assertIn("pendingClaims", js)
        self.assertIn("/api/event/claim", js)
        self.assertIn("MUSIC_VOLUME_KEY", js)
        self.assertIn("localStorage.setItem", js)
        self.assertIn("music.volume = value / 100", js)
        self.assertIn("reward.event_card === true && count === 10", js)
        self.assertIn("event-card--golden", js)
        self.assertIn("@keyframes gold-star-twinkle", css)


if __name__ == "__main__":
    unittest.main()
