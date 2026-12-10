"""ToroForge's KYC check for a wallet: the call, and how its answers read (owner, 2026-12-10).

    GET {connectw_url}/api/verified/project/{address}/check-kyc    headers: admin, adminpwd

Verified when ToroForge says so, whichever provider checked the person. The answers below are the
ones seen live on 2026-12-10, each with HTTP 200: a treasury verified by Yativo, another address
by Toronet, and wallets, an unused address and a malformed one that are not.
"""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from runtime_support import configure_test_environment
configure_test_environment()

from app.infrastructure.circuit_breaker import CircuitBreaker
from app.infrastructure.providers.toroforge.client import ToroForgeClient
from app.infrastructure.providers.toroforge.config import ToroforgeConfig
from app.infrastructure.providers.toroforge.exceptions import ToroForgeAuthError, ToroForgeValidationError
from app.infrastructure.providers.toroforge.kyc_client import ToroForgeKYCClient, verification_from

ADDRESS = "0x1111111111111111111111111111111111111111"
CONFIG = ToroforgeConfig(network="testnet", base_url="https://base.invalid", connectw_url="https://connectw.invalid/",
                         payment_url="https://gateway.invalid", deployer_url="https://deploy.invalid",
                         admin="0xadmin", adminpwd="admin-secret", timeout_seconds=5)
VERIFIED = {"result": True, "verified": True, "provider": "yativo"}
NOT_VERIFIED = {"result": False, "verified": False, "reason": "user not verfied on any provider"}


class CheckKycCallTest(unittest.IsolatedAsyncioTestCase):
    def client(self, answer):
        toroforge = SimpleNamespace(config=CONFIG, request_json=AsyncMock(return_value=answer))
        return ToroForgeKYCClient(toroforge), toroforge

    async def test_it_asks_the_project_check_with_the_admin_login(self):
        kyc, toroforge = self.client(VERIFIED)
        self.assertEqual(await kyc.check_address_verified(address=f"  {ADDRESS} "),
                         {"verified": True, "provider": "yativo"})
        toroforge.request_json.assert_awaited_once_with(
            method="GET", path=f"/api/verified/project/{ADDRESS}/check-kyc", json_body=None,
            headers={"admin": "0xadmin", "adminpwd": "admin-secret"}, base_url="https://connectw.invalid/")

    async def test_an_empty_address_is_refused_before_calling(self):
        kyc, toroforge = self.client(VERIFIED)
        with self.assertRaises(ToroForgeValidationError):
            await kyc.check_address_verified(address="  ")
        toroforge.request_json.assert_not_awaited()

    async def test_an_address_stays_in_its_place_in_the_path(self):
        kyc, toroforge = self.client(NOT_VERIFIED)
        await kyc.check_address_verified(address="0xabc/../../admin?x=1")
        self.assertEqual(toroforge.request_json.call_args.kwargs["path"],
                         "/api/verified/project/0xabc%2F..%2F..%2Fadmin%3Fx%3D1/check-kyc")


class OverHttpTest(unittest.IsolatedAsyncioTestCase):
    """Through the real client: a GET with no body, to ConnectW, with the admin login."""

    async def ask(self, answer):
        seen = []

        def reply(request):
            seen.append(request)
            return httpx.Response(200, json=answer)

        toroforge = ToroForgeClient(CONFIG, breaker=CircuitBreaker(max_failures=5, reset_timeout=30,
                                                                    half_open_max_calls=1, name="kyc-test"))
        await toroforge.client.aclose()
        toroforge.client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        self.addAsyncCleanup(toroforge.aclose)
        try:
            return await ToroForgeKYCClient(toroforge).check_address_verified(address=ADDRESS), seen
        except Exception as exc:
            return exc, seen

    async def test_the_request(self):
        result, [request] = await self.ask(VERIFIED)
        self.assertEqual(result, {"verified": True, "provider": "yativo"})
        self.assertEqual((request.method, str(request.url)),
                         ("GET", f"https://connectw.invalid/api/verified/project/{ADDRESS}/check-kyc"))
        self.assertEqual((request.headers["admin"], request.headers["adminpwd"]), ("0xadmin", "admin-secret"))
        self.assertEqual(request.content, b"")  # no body, as the check was tried live

    async def test_a_refused_admin_login_is_an_error_though_it_comes_with_200(self):
        result, _ = await self.ask({"result": False, "error": "Invalid admin credentials."})
        self.assertIsInstance(result, ToroForgeAuthError)  # the wallet page says the check failed, not "unverified"
        self.assertNotIn("admin-secret", str(result))


class CheckKycAnswerTest(unittest.TestCase):
    def test_verified_by_any_provider(self):
        # Owner, 2026-12-10: "any provider, as long as it says verified".
        for provider in ("yativo", "toronet", " fcmb "):
            with self.subTest(provider=provider):
                self.assertEqual(verification_from({**VERIFIED, "provider": provider}),
                                 {"verified": True, "provider": provider.strip()})
        self.assertEqual(verification_from({"result": True, "verified": True}), {"verified": True, "provider": None})

    def test_not_verified_on_any_provider(self):
        self.assertEqual(verification_from(NOT_VERIFIED), {"verified": False, "provider": None})

    def test_a_refused_admin_login_is_an_auth_error_not_a_no(self):
        with self.assertRaises(ToroForgeAuthError):
            verification_from({"result": False, "error": "Invalid admin credentials."})

    def test_an_invalid_address_is_an_error(self):
        # Seen only for an address that is not one: never for a wallet FumiSync made.
        with self.assertRaises(ToroForgeValidationError):
            verification_from({"result": False, "error": "Invalid address."})

    def test_a_contradictory_or_unknown_answer_is_an_error_never_a_yes(self):
        for answer in ({"result": False, "verified": True, "provider": "yativo"}, {"verified": "true", "result": True},
                       {"result": True}, {}, {"result": False, "message": "Something else"}):
            with self.subTest(answer=json.dumps(answer)), self.assertRaises(ToroForgeValidationError):
                verification_from(answer)

    def test_a_provider_that_is_not_text_is_an_error(self):
        with self.assertRaises(ToroForgeValidationError):
            verification_from({**VERIFIED, "provider": True})


if __name__ == "__main__":
    unittest.main()
