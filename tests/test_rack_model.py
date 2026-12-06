"""Unit tests for rackflow pure domain rules."""

from __future__ import annotations

import unittest

from rackflow.errors import RackError
from rackflow.model import (
    canonical_json, fingerprint, issue_credential, verify_credential,
)


class CredentialTests(unittest.TestCase):
    SECRET = "unit-secret"

    def _token(self, **over):
        claims = dict(agreement_no="AGR-A-1", credential_id="CRD-A-1",
                      loan_no="LOAN-A-1", rack="R-01", lender="A",
                      receiver="B", borrower="student")
        claims.update(over)
        token, payload = issue_credential(self.SECRET, **claims)
        return token, payload

    def test_roundtrip_verifies(self):
        token, payload = self._token()
        claims = verify_credential(self.SECRET, token,
                                   expected_receiver="B", expected_rack="R-01")
        self.assertEqual(claims["agr"], "AGR-A-1")
        self.assertEqual(claims["cid"], "CRD-A-1")
        self.assertEqual(claims["lender"], "A")

    def test_tampered_token_rejected(self):
        token, _ = self._token()
        body, sig = token.split(".", 1)
        # flip a character in the payload body
        flipped = body[:-2] + ("AA" if body[-2:] != "AA" else "BB")
        tampered = f"{flipped}.{sig}"
        with self.assertRaises(RackError) as ctx:
            verify_credential(self.SECRET, tampered)
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, "credential_invalid")

    def test_wrong_secret_rejected(self):
        token, _ = self._token()
        with self.assertRaises(RackError) as ctx:
            verify_credential("another-secret", token)
        self.assertEqual(ctx.exception.code, "credential_invalid")

    def test_malformed_token_rejected(self):
        for bad in ("", "no-dot", "a.b.c", "@@@.sig"):
            with self.assertRaises(RackError):
                verify_credential(self.SECRET, bad)

    def test_wrong_receiver_and_rack_are_business_conflicts(self):
        token, _ = self._token()
        with self.assertRaises(RackError) as ctx:
            verify_credential(self.SECRET, token, expected_receiver="A")
        self.assertEqual(ctx.exception.code, "credential_wrong_cabinet")
        with self.assertRaises(RackError) as ctx:
            verify_credential(self.SECRET, token, expected_rack="R-99")
        self.assertEqual(ctx.exception.code, "credential_rack_mismatch")


class FingerprintTests(unittest.TestCase):
    def test_canonical_is_order_independent(self):
        a = canonical_json({"b": 1, "a": [1, 2]})
        b = canonical_json({"a": [1, 2], "b": 1})
        self.assertEqual(a, b)

    def test_fingerprint_changes_with_content(self):
        self.assertNotEqual(fingerprint({"request_id": "x", "n": 1}),
                            fingerprint({"request_id": "x", "n": 2}))
        self.assertEqual(fingerprint({"request_id": "x", "n": 1}),
                         fingerprint({"n": 1, "request_id": "x"}))


if __name__ == "__main__":
    unittest.main()
