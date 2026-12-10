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

The first real PAID top-up ($3.00 by card, 22:21 UTC the same day, ToroForge's exchange 72) looked
different again, and FumiSync refused it though the money had arrived (toroforge_shapes): no
TX_StatusID, TX_Approved or TX_PaidAmount at all, TX_AmountToken 0, the amounts in dollars, and
the chain transaction in TX_ChainTXID. So a record is paid when it names its chain transaction,
and the money is proven by Toronet's line for that transaction into the project wallet. REAL_PAID
and REAL_LINE copy those.
"""
import unittest

from runtime_support import configure_test_environment
configure_test_environment()

from app.services.billing import toroforge_records as replies
import toroforge_shapes as shapes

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
REAL_PAID = shapes.paid_record(address=ADDRESS)
REAL_LINE = shapes.toronet_line(address=ADDRESS)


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

    def test_a_paid_record_is_one_that_names_its_chain_transaction(self):
        """As the real paid record came: none of the three signs above, only the chain transaction."""
        self.assertTrue(replies.paid(REAL_PAID))
        self.assertEqual(replies.chain_hash(REAL_PAID), shapes.CHAIN)
        # Either field may carry it; ours is compared in lower case.
        self.assertEqual(replies.chain_hash({**REAL_PAID, "TX_ChainTXID": "", "ChainTXID": " 0xABC "}), "0xabc")
        for unpaid_yet in ({**REAL_PAID, "TX_ChainTXID": ""}, {**REAL_PAID, "TX_ChainTXID": None},
                           {**REAL_PAID, "TX_ChainTXID": 7}, REAL_RECORD, {}, None):
            with self.subTest(record=unpaid_yet):
                self.assertFalse(replies.paid(unpaid_yet))
                self.assertIsNone(replies.chain_hash(unpaid_yet))


class ToronetLineTests(unittest.TestCase):
    """ToroForge's record says a payment was made; Toronet shows whether its money arrived. Every
    top-up lands in the one project wallet, so only the line for the record's own chain
    transaction can say this payment's money is there."""

    def arrived(self, rows, *, at_least_minor=301, address=ADDRESS, chain=shapes.CHAIN):
        return replies.arrival(rows, chain_hash=chain, address=address, currency="USD", at_least_minor=at_least_minor)

    def test_the_line_for_that_transaction_into_the_project_wallet_proves_the_money(self):
        """The real line: $3.0132 for $3.01 asked (the card charge was rounded up a cent)."""
        others = [shapes.toronet_line(address=ADDRESS, chain="0x" + "11" * 32), "junk", None]
        self.assertEqual(self.arrived([*others, REAL_LINE]), REAL_LINE)
        upper = {**REAL_LINE, "EV_Hash": shapes.CHAIN.upper(), "EV_To": ADDRESS.upper()}
        self.assertEqual(self.arrived([upper]), upper)  # Toronet's spelling of hex never matters
        self.assertEqual(self.arrived([{**REAL_LINE, "EV_Value": "3.0132"}], at_least_minor=301)["EV_Value"], "3.0132")

    def test_anything_less_is_no_proof(self):
        for line in ({**REAL_LINE, "EV_Hash": "0x" + "11" * 32},  # another payment's money
                     {**REAL_LINE, "EV_To": "0x" + "99" * 20},  # money going somewhere else
                     {**REAL_LINE, "EV_Value": 3.0099},  # less than asked: $3.00, not $3.01
                     {**REAL_LINE, "EV_Value": None}, {**REAL_LINE, "EV_Value": "abc"},
                     {**REAL_LINE, "EV_Value": "NaN"}, {**REAL_LINE, "EV_Value": -3.0132},
                     {key: value for key, value in REAL_LINE.items() if key != "EV_Hash"}):
            with self.subTest(line=line):
                self.assertIsNone(self.arrived([line]))
        self.assertIsNone(self.arrived([]))
        self.assertIsNone(self.arrived(None))
        self.assertIsNone(self.arrived([REAL_LINE], chain=""))  # a record naming no transaction
        self.assertIsNone(self.arrived([REAL_LINE], address=""))

    def test_toroforges_fee_is_read_in_the_units_its_record_adds_up_in(self):
        """The paid record (exchange 72) was in dollars, the unpaid one (exchange 0) in cents: the
        record's charge less its fee must come to what Toronet shows arrived, in one or the other."""
        self.assertEqual(replies.processing_fee_minor(REAL_PAID, REAL_LINE), 155)  # $1.5468
        self.assertEqual(replies.processing_fee_minor(REAL_RECORD, {"EV_Value": 5}), 158)  # 157.5 cents, $5 minted
        # Adding up to neither: unknown, and the receipt says so; never a guess.
        self.assertIsNone(replies.processing_fee_minor(REAL_PAID, {**REAL_LINE, "EV_Value": 2.5}))
        for bad in (None, "", "abc", "NaN", -1):
            with self.subTest(bad=bad):
                self.assertIsNone(replies.processing_fee_minor({**REAL_PAID, "TX_Fee": bad}, REAL_LINE))
                self.assertIsNone(replies.processing_fee_minor({**REAL_PAID, "TX_Amount": bad}, REAL_LINE))
        self.assertIsNone(replies.processing_fee_minor(REAL_PAID, None))
        self.assertIsNone(replies.processing_fee_minor(None, REAL_LINE))

if __name__ == "__main__":
    unittest.main()
