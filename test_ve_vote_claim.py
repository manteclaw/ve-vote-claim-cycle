#!/usr/bin/env python3
"""Offline tests for ve_vote_claim.py's pure helpers.

Covers the ABI encoders (including the nested address[][] encoder
used by claimBribes/claimFees, where a wrong offset silently
encodes garbage) and the harvest cost gate. No network, no chain
reads, no key file.

Run:  python3 -m unittest test_ve_vote_claim -v

Note: importing ve_vote_claim reads configuration from the
environment; the tests only touch pure functions, so the
placeholder defaults are fine.
"""
import unittest

from ve_vote_claim import (enc_addr, enc_addr_arr, enc_addr_arr2,
                           enc_u256, enc_u256_arr, harvest_gate, sel)

A = "0x1111111111111111111111111111111111111111"
B = "0x2222222222222222222222222222222222222222"


def words(hexstr):
    h = hexstr[2:] if hexstr.startswith("0x") else hexstr
    return [h[i:i + 64] for i in range(0, len(h), 64)]


class TestSelectors(unittest.TestCase):
    def test_known_selectors(self):
        self.assertEqual(sel("balanceOf(address)"), "0x70a08231")
        self.assertEqual(sel("transfer(address,uint256)"), "0xa9059cbb")
        self.assertEqual(sel("approve(address,uint256)"), "0x095ea7b3")


class TestEncoders(unittest.TestCase):
    def test_enc_addr(self):
        self.assertEqual(enc_addr(A), "0" * 24 + "1" * 40)

    def test_enc_u256(self):
        self.assertEqual(enc_u256(1), "0" * 63 + "1")
        self.assertEqual(enc_u256(0), "0" * 64)

    def test_enc_addr_arr(self):
        out = words(enc_addr_arr([A, B]))
        self.assertEqual(int(out[0], 16), 2)
        self.assertEqual("0x" + out[1][-40:], A)
        self.assertEqual("0x" + out[2][-40:], B)

    def test_enc_u256_arr(self):
        out = words(enc_u256_arr([1, 2, 3]))
        self.assertEqual([int(w, 16) for w in out], [3, 1, 2, 3])

    def test_enc_addr_arr2_offsets(self):
        # [[A], [A, B]]: length word, two head offsets, then tails.
        out = words(enc_addr_arr2([[A], [A, B]]))
        self.assertEqual(int(out[0], 16), 2)          # rows
        self.assertEqual(int(out[1], 16), 64)         # offset of row 0 tail
        self.assertEqual(int(out[2], 16), 64 + 64)    # offset of row 1 tail
        self.assertEqual(int(out[3], 16), 1)          # row 0 length
        self.assertEqual("0x" + out[4][-40:], A)
        self.assertEqual(int(out[5], 16), 2)          # row 1 length
        self.assertEqual("0x" + out[6][-40:], A)
        self.assertEqual("0x" + out[7][-40:], B)


class TestGate(unittest.TestCase):
    def test_multiple_dominates(self):
        # gas $0.30 total -> gate is 5x = $1.50, above the $1 floor
        self.assertAlmostEqual(harvest_gate(0.20, 0.10), 1.50)

    def test_floor_dominates(self):
        # tiny gas -> the $1 floor is the gate
        self.assertAlmostEqual(harvest_gate(0.01, 0.01), 1.00)


if __name__ == "__main__":
    unittest.main()
