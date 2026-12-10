"""ToroForge's replies about a top-up, read as they really come (owner, 2026-12-10).

Our code was written from ToroForge's docs, which never showed a reply. The first real top-up
($5.00 by card, started 2026-12-10 and not paid: ToroForge's checkout was down for maintenance)
showed four things we read wrongly, so no top-up could ever be added:

- starting a payment answers with its id as "txid", not "TX_ID": we saved no id;
- looking the payment up answers "result": false even when it found it;
- the record's TX_Amount and TX_Fee are Stripe's card charge and fee in cents (657.5 and 157.5 for
  $5.00); what goes into the wallet is TX_AmountToken, in dollars (5);
- an unpaid payment shows TX_StatusID 0, TX_Approved 0 and TX_PaidAmount 0.

REAL_START and REAL_RECORD copy those replies, with our own values for the ids and addresses.
"""
import unittest

from runtime_support import configure_test_environment
configure_test_environment()

from app.services.billing import toroforge_records as replies

ADDRESS = "0x" + "ab" * 20
REAL_START = {"result": True, "txid": "3c7aeeaa85e8b00a60816f53ab8fda7b",
              "url": "https://payments.connectw.com/checkout/example", "kyclink": "https://payments.connectw.com/kyc",
              "instruction": "This transaction requires completion of KYC."}
REAL_RECORD = {"TX_ID": "3c7aeeaa85e8b00a60816f53ab8fda7b", "TX_Address": ADDRESS, "TX_Time": "2026-12-10T12:23:09.000Z",
               "TX_Currency": "usd", "TX_Token": "payment", "TX_Gateway": "stripe", "TX_Amount": 657.5, "TX_Fee": 157.5,
               "TX_AmountToken": 5, "TX_PaidAmount": 0, "TX_StatusID": 0, "TX_Approved": 0, "TX_NeedKYC": 1,
               "TX_FeeType": 0, "TX_Commission": 0, "TX_Exchange": 0, "TX_Provider": "stripe",
               "TX_Environment": "production", "ChainTXID": None, "TX_ChainTXID": None}
REAL_LOOKUP = {"result": False, "status": 0, "data": [REAL_RECORD],
               "message": "fiat transactions for '3c7aeeaa85e8b00a60816f53ab8fda7b' has been queried"}


def paid(record=REAL_RECORD, **changes):
    """The same record once paid. What ToroForge changes is not seen yet; any of these will do."""
    return {**record, "TX_StatusID": 1, "TX_Approved": 1, "TX_PaidAmount": record["TX_Amount"], **changes}


class StartReplyTests(unittest.TestCase):
    def test_the_id_comes_as_txid_when_a_payment_starts(self):
        self.assertEqual(replies.start_txid(REAL_START), "3c7aeeaa85e8b00a60816f53ab8fda7b")

    def test_the_docs_spelling_is_still_read(self):
        self.assertEqual(replies.start_txid({"result": True, "TX_ID": " TX1 "}), "TX1")
        self.assertEqual(replies.start_txid({"result": True, "data": [{"TX_ID": "TX2"}]}), "TX2")
        self.assertEqual(replies.start_txid({"result": True, "data": {"txid": "TX3"}}), "TX3")

    def test_no_id_is_none(self):
        for reply in ({"result": True, "url": "https://x"}, {"result": True, "txid": "  "}, {"result": True, "txid": 7},
                      {}, None):
            with self.subTest(reply=reply):
                self.assertIsNone(replies.start_txid(reply))


class RecordTests(unittest.TestCase):
    def test_the_records_are_read_whatever_result_says(self):
        self.assertEqual(replies.records(REAL_LOOKUP), [REAL_RECORD])
        self.assertEqual(replies.records({"result": True, "data": []}), [])
        self.assertEqual(replies.records({"result": False, "message": "No transaction found"}), [])
        self.assertEqual(replies.records({"data": ["junk", REAL_RECORD]}), [REAL_RECORD])
        self.assertEqual(replies.records(None), [])

    def test_only_a_reply_with_a_records_list_is_an_answer(self):
        """A lookup that found nothing still sends its (empty) list; an error sends none."""
        self.assertTrue(replies.answered(REAL_LOOKUP))
        self.assertTrue(replies.answered({"result": True, "data": []}))
        for failed in ({"result": False, "message": "No transaction found"}, {"data": None}, {"data": {}}, {}, None):
            with self.subTest(failed=failed):
                self.assertFalse(replies.answered(failed))

    def test_the_wallets_amount_is_tx_amount_token_in_dollars(self):
        self.assertEqual(replies.wallet_amount_minor(REAL_RECORD, "USD"), 500)
        self.assertEqual(replies.wallet_amount_minor({"TX_AmountToken": "12.50"}, "USD"), 1250)
        # Never the card charge, which holds the processing fee in cents.
        self.assertIsNone(replies.wallet_amount_minor({"TX_Amount": 657.5}, "USD"))
        for bad in (None, "", "abc", "5.001", -5):
            with self.subTest(bad=bad):
                self.assertIsNone(replies.wallet_amount_minor({"TX_AmountToken": bad}, "USD"))

    def test_the_processing_fee_is_in_cents_rounded_as_a_card_is_charged(self):
        self.assertEqual(replies.processing_fee_minor(REAL_RECORD), 158)  # 157.5 cents
        self.assertEqual(replies.processing_fee_minor({"TX_Fee": "1393"}), 1393)
        self.assertEqual(replies.processing_fee_minor({"TX_Fee": 0}), 0)
        self.assertEqual(replies.processing_fee_minor({"TX_Fee": "0.4"}), 0)
        for bad in (None, "", "  ", "abc", "NaN", -1, "1,000"):
            with self.subTest(bad=bad):
                self.assertIsNone(replies.processing_fee_minor({"TX_Fee": bad}))
        self.assertIsNone(replies.processing_fee_minor({}))
        self.assertIsNone(replies.processing_fee_minor(None))

    def test_an_unpaid_record_says_so_in_every_field(self):
        self.assertTrue(replies.unpaid(REAL_RECORD))
        self.assertFalse(replies.unpaid(paid()))
        # Any one sign of payment is enough to count it as paid (the money is still checked on Toronet).
        for change in ({"TX_StatusID": 2}, {"TX_Approved": 1}, {"TX_PaidAmount": 657.5}, {"ChainTXID": "0xhash"},
                       {"TX_ChainTXID": "0xhash"}):
            with self.subTest(change=change):
                self.assertFalse(replies.unpaid({**REAL_RECORD, **change}))
        # A record without these fields cannot be called unpaid: it is never expired on a guess.
        self.assertFalse(replies.unpaid({"TX_ID": "TX1"}))

    def test_a_paid_record_shows_every_sign_of_payment_and_its_chain_transaction(self):
        minted = paid(ChainTXID="0xminted")
        self.assertTrue(replies.paid(minted))
        self.assertTrue(replies.paid({**paid(), "TX_ChainTXID": "0xminted"}))
        # Paid at the checkout but not minted into the project wallet yet: it waits.
        self.assertFalse(replies.paid(paid()))
        for field in replies.PAID_FIELDS:
            with self.subTest(at_zero=field):
                self.assertFalse(replies.paid({**minted, field: 0}))
            with self.subTest(left_out=field):
                # A field ToroForge left out is no sign of payment: money is added on proof, never on a gap.
                self.assertFalse(replies.paid({key: value for key, value in minted.items() if key != field}))
        # A chain transaction alone, with nothing else, proves nothing about who paid.
        self.assertFalse(replies.paid({"TX_ID": "TX1", "ChainTXID": "0xminted"}))
        for bad in ("abc", "NaN", None):
            with self.subTest(bad=bad):
                self.assertFalse(replies.paid({**minted, "TX_PaidAmount": bad}))
        self.assertFalse(replies.paid(None))


if __name__ == "__main__":
    unittest.main()
