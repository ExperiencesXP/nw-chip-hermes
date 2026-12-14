"""Offline regression tests for the Hermes quota endpoint."""

import os
import unittest
from datetime import datetime
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from dashboard import plugin_api


class FrozenClock(datetime):
    instant = datetime.fromisoformat("2026-12-31T00:01:00+00:00")

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)


class DailyFreeEnergyTests(unittest.TestCase):
    def setUp(self):
        FrozenClock.instant = datetime.fromisoformat("2026-12-31T00:01:00+00:00")
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {plugin_api.PROMO_ENV: "on"}).start()
        patch.object(plugin_api, "datetime", FrozenClock).start()
        patch.object(plugin_api, "_cache", {"at": 0.0, "payload": None}).start()
        self.body = {
            "subscription": {
                "plan": "standard",
                "kwh_included": 20,
                "kwh_used": 13,
                "kwh_remaining": 7,
            },
            "usage": {"current_month": {"energy_kwh": 9.7278}},
            "daily_free_energy": {
                "kwh_included": 0.15,
                "kwh_used": 0.0421,
                "kwh_remaining": 0.1079,
                "reset_at": "2027-01-01T00:00:00Z",
                "model_labels": ["DeepSeek-V4.1-Flash", "GLM-5.3-Flash"],
            },
        }
        self.fetch = patch.object(plugin_api, "_fetch_body", return_value=(self.body, None)).start()
        self.usage = patch.object(
            plugin_api, "_free_usage", side_effect=AssertionError("unexpected legacy usage lookup")
        ).start()
        app = FastAPI()
        app.include_router(plugin_api.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def quota(self, query=""):
        response = self.client.get(f"/quota{query}")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_api_balance_after_old_cutoff(self):
        payload = self.quota("?bonus_wh=500")
        daily = payload["free_energy"]
        self.assertTrue(daily["active"])
        self.assertFalse(daily["derived"])
        self.assertEqual((daily["allowance_wh"], daily["used_wh"], daily["remaining_wh"]), (150, 42.1, 107.9))
        self.assertEqual(daily["pct_used"], 28.1)
        self.assertEqual(daily["day_end"], "2027-01-01T00:00:00+00:00")
        self.assertEqual(daily["covered_models"], self.body["daily_free_energy"]["model_labels"])
        self.assertEqual((payload["kwh_used"], payload["kwh_remaining"], payload["month_energy_kwh"]), (13, 7, 9.7278))
        self.assertEqual(self.quota()["free_energy"], daily)
        self.fetch.assert_called_once()
        self.usage.assert_not_called()

    def test_explicit_null_does_not_estimate_during_legacy_window(self):
        FrozenClock.instant = datetime.fromisoformat("2026-12-14T12:00:00+00:00")
        self.body["daily_free_energy"] = None
        self.assertEqual(self.quota()["free_energy"], {"active": False, "derived": False})
        self.usage.assert_not_called()

    def test_omitted_field_uses_legacy_estimate(self):
        FrozenClock.instant = datetime.fromisoformat("2026-12-14T12:00:00+00:00")
        self.body.pop("daily_free_energy")
        self.usage.side_effect = None
        self.usage.return_value = ({"wh": 42.1, "requests": 5, "models": []}, None)
        daily = self.quota("?bonus_wh=0")["free_energy"]
        self.assertTrue(daily["derived"])
        self.assertEqual((daily["allowance_wh"], daily["remaining_wh"]), (100, 57.9))
        self.usage.assert_called_once()

    def test_failed_refresh_does_not_show_yesterdays_balance(self):
        self.assertTrue(self.quota()["free_energy"]["active"])
        FrozenClock.instant = datetime.fromisoformat("2027-01-01T00:00:00+00:00")
        self.fetch.return_value = (None, "offline")
        payload = self.quota("?force=true")
        self.assertTrue(payload["stale"])
        self.assertEqual(payload["kwh_remaining"], 7)
        self.assertFalse(payload["free_energy"]["active"])
        self.usage.assert_not_called()

    def test_pay_as_you_go(self):
        self.body["subscription"] = None
        payload = self.quota()
        self.assertTrue(payload["available"])
        self.assertFalse(payload["has_subscription"])
        self.assertTrue(payload["free_energy"]["active"])
        self.usage.assert_not_called()

    def test_exhaustion_uses_reported_remaining_balance(self):
        self.body["daily_free_energy"].update(kwh_used=0.15, kwh_remaining=0)
        self.assertTrue(self.quota()["free_energy"]["exhausted"])

    def test_malformed_block_does_not_guess_at_balance(self):
        self.body["daily_free_energy"]["reset_at"] = "invalid"
        self.assertFalse(self.quota()["free_energy"]["active"])
        self.usage.assert_not_called()

    def test_env_switch_still_hides_reported_balance(self):
        with patch.dict(os.environ, {plugin_api.PROMO_ENV: "off"}):
            self.assertFalse(self.quota()["free_energy"]["active"])
        self.assertTrue(self.quota()["free_energy"]["active"])
        self.usage.assert_not_called()


if __name__ == "__main__":
    unittest.main()
