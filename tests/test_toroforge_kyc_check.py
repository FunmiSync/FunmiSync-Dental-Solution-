"""ToroForge's KYC check: the documented check_address_kyc call, and how its answers read.

Docs: KYC Verification, "Check KYC status". ConnectW's older /api/verified/check-kyc
answers 403 Forbidden to every call since 2026-12-09.
"""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.infrastructure.providers.toroforge.exceptions import ToroForgeValidationError
from app.infrastructure.providers.toroforge.kyc_client import ToroForgeKYCClient, verification_from

ADDRESS = "0x6b03eea493cfeab887f40969e40b069bb334f632"
# The docs' "Success" answer: KYC done in naira, with FCMB.
DOCS_SUCCESS = {"result": True, "address": ADDRESS, "usd": "", "eur": "", "gbp": "", "ngn": "fcmb",
                "ksh": "", "zar": "", "egp": ""}


class CheckKycCallTest(unittest.IsolatedAsyncioTestCase):
    def client(self, answer):
        config = SimpleNamespace(admin="0xadmin", adminpwd="admin-secret", payment_url="https://gateway.invalid")
        toroforge = SimpleNamespace(config=config, call_read=AsyncMock(return_value=answer))
        return ToroForgeKYCClient(toroforge), toroforge

    async def test_it_sends_the_documented_call(self):
        kyc, toroforge = self.client(DOCS_SUCCESS)
        await kyc.check_address_verified(address=f"  {ADDRESS} ", currency="usd")
        toroforge.call_read.assert_awaited_once_with(
            method="POST", path="/api/payment/toro/", op="check_address_kyc",
            params=[{"name": "address", "value": ADDRESS}, {"name": "currency", "value": "USD"}],
            headers={"admin": "0xadmin", "adminpwd": "admin-secret"}, base_url="https://gateway.invalid")

    async def test_a_currency_toroforge_does_not_check_is_refused_before_calling(self):
        kyc, toroforge = self.client(DOCS_SUCCESS)
        with self.assertRaises(ToroForgeValidationError):
            await kyc.check_address_verified(address=ADDRESS, currency="CAD")
        toroforge.call_read.assert_not_awaited()

    async def test_an_empty_address_is_refused_before_calling(self):
        kyc, toroforge = self.client(DOCS_SUCCESS)
        with self.assertRaises(ToroForgeValidationError):
            await kyc.check_address_verified(address="  ", currency="USD")
        toroforge.call_read.assert_not_awaited()


class CheckKycAnswerTest(unittest.TestCase):
    def test_a_provider_for_the_wallets_currency_is_verified(self):
        self.assertEqual(verification_from({**DOCS_SUCCESS, "usd": "toronet"}, currency="USD"),
                         {"verified": True, "provider": "toronet"})

    def test_kyc_in_another_currency_does_not_open_this_wallet(self):
        # The docs' own example: verified in naira only. A dollar wallet stays unverified.
        self.assertEqual(verification_from(DOCS_SUCCESS, currency="USD"), {"verified": False, "provider": None})
        self.assertEqual(verification_from(DOCS_SUCCESS, currency="NGN"), {"verified": True, "provider": "fcmb"})

    def test_the_documented_unverified_answer(self):
        self.assertEqual(verification_from({"verified": False}, currency="USD"), {"verified": False, "provider": None})

    def test_invalid_address_means_no_kyc_yet(self):
        # What ToroForge answered on 2026-12-09 for wallets that have not finished KYC.
        self.assertEqual(verification_from({"result": False, "error": "Invalid address."}, currency="USD"),
                         {"verified": False, "provider": None})

    def test_any_other_failure_is_an_error_not_a_yes_or_no(self):
        with self.assertRaises(ToroForgeValidationError):
            verification_from({"result": False, "error": "Invalid admin credentials"}, currency="USD")
        with self.assertRaises(ToroForgeValidationError):
            verification_from({}, currency="USD")

    def test_a_provider_that_is_not_text_is_an_error(self):
        with self.assertRaises(ToroForgeValidationError):
            verification_from({**DOCS_SUCCESS, "usd": True}, currency="USD")


if __name__ == "__main__":
    unittest.main()
