"""A wallet's address on FumiSync (owner, 2026-12-10): FSW-XXXX-XXXX-XXXX, unique to the wallet.

It must never look like a blockchain address (0x...): someone could send real tokens to it on chain,
and nobody holds it, so that money would be lost. Its last character checks the rest, so a
mistyped character is caught before any money moves.
"""
import re
import unittest

from runtime_support import configure_test_environment
configure_test_environment()

from app.domain import wallet_address as addresses

SHAPE = re.compile(r"^FSW-[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}$")


class NewAddressTests(unittest.TestCase):
    def test_an_address_reads_fsw_and_three_groups_of_four(self):
        for _ in range(200):
            address = addresses.new_address()
            with self.subTest(address=address):
                self.assertRegex(address, SHAPE)
                # No I, L, O or U: nothing that reads as another character.
                self.assertFalse(set(address[4:]) & set("ILOU"))
                self.assertEqual(addresses.normalize_address(address), address)

    def test_addresses_are_random(self):
        self.assertEqual(len({addresses.new_address() for _ in range(1000)}), 1000)


class ReadingAnAddressTests(unittest.TestCase):
    def setUp(self):
        self.address = addresses.new_address()

    def test_any_way_it_is_typed_reads_as_the_same_address(self):
        plain = self.address.replace("-", "")
        for typed in (plain, plain.lower(), f"  {self.address.lower()}  ", self.address.replace("-", " ")):
            with self.subTest(typed=typed):
                self.assertEqual(addresses.normalize_address(typed), self.address)

    def test_letters_that_look_like_digits_are_read_as_the_digits(self):
        """Crockford's rule: O is 0, and I and L are 1, so reading one aloud cannot go wrong."""
        address = "FSW-" + "0001-0001-000"
        address += addresses.check_character(address.replace("FSW-", "").replace("-", ""))
        self.assertEqual(addresses.normalize_address(address.replace("0", "O").replace("1", "l")), address)

    def test_any_one_mistyped_character_is_caught(self):
        body = self.address.replace("FSW-", "").replace("-", "")
        for position in range(len(body)):
            for wrong in addresses.ALPHABET:
                if wrong == body[position]:
                    continue
                typo = body[:position] + wrong + body[position + 1:]
                with self.subTest(position=position, wrong=wrong):
                    self.assertIsNone(addresses.normalize_address("FSW" + typo))

    def test_what_is_not_a_fumisync_address(self):
        for text in ("", "   ", "FSW", "FSW-1234", "0x" + "ab" * 20, self.address + "X", "ABC" + self.address[3:],
                     self.address[:-1] + "U", None, 42):
            with self.subTest(text=text):
                self.assertIsNone(addresses.normalize_address(text))


if __name__ == "__main__":
    unittest.main()
