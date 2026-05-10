import json
import tempfile
import unittest
from pathlib import Path

import email_register


class OutlookAccountPoolTests(unittest.TestCase):
    def test_parse_outlook_account_line_accepts_four_part_format(self):
        line = "user@hotmail.com----password123----client-id----refresh-token"

        account = email_register.parse_outlook_account_line(line)

        self.assertEqual(account["email"], "user@hotmail.com")
        self.assertEqual(account["password"], "password123")
        self.assertEqual(account["client_id"], "client-id")
        self.assertEqual(account["refresh_token"], "refresh-token")

    def test_parse_outlook_account_line_rejects_malformed_lines(self):
        self.assertIsNone(email_register.parse_outlook_account_line(""))
        self.assertIsNone(email_register.parse_outlook_account_line("# comment"))
        self.assertIsNone(email_register.parse_outlook_account_line("user@hotmail.com----password"))

    def test_pick_next_outlook_account_skips_attempted_and_used_accounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            account_path = Path(tmp) / "accounts.txt"
            state_path = Path(tmp) / "accounts_state.json"
            account_path.write_text(
                "\n".join(
                    [
                        "used@hotmail.com----p1----cid----rt1",
                        "attempted@hotmail.com----p2----cid----rt2",
                        "next@hotmail.com----p3----cid----rt3",
                    ]
                ),
                encoding="utf-8",
            )
            state_path.write_text(
                json.dumps(
                    {
                        "used": ["used@hotmail.com"],
                        "attempted": ["attempted@hotmail.com"],
                    }
                ),
                encoding="utf-8",
            )

            account = email_register.pick_next_outlook_account(account_path, state_path)
            state = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertEqual(account["email"], "next@hotmail.com")
        self.assertIn("next@hotmail.com", state["attempted"])
        self.assertIn("next@hotmail.com----p3----cid----rt3", state["attempted_accounts"])

    def test_mark_outlook_account_used_moves_email_from_attempted_to_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            account_path = Path(tmp) / "accounts.txt"
            state_path = Path(tmp) / "accounts_state.json"
            account_path.write_text(
                "\n".join(
                    [
                        "user@hotmail.com----password123----client-id----refresh-token",
                        "next@hotmail.com----password456----client-id----refresh-token-2",
                    ]
                ),
                encoding="utf-8",
            )
            state_path.write_text(
                json.dumps(
                    {
                        "used": [],
                        "attempted": ["user@hotmail.com"],
                        "attempted_accounts": [
                            "user@hotmail.com----password123----client-id----refresh-token"
                        ],
                    }
                ),
                encoding="utf-8",
            )

            email_register.mark_outlook_account_used("user@hotmail.com", state_path, account_path)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            accounts_text = account_path.read_text(encoding="utf-8")

        self.assertEqual(state["used"], ["user@hotmail.com"])
        self.assertEqual(state["attempted"], [])
        self.assertEqual(
            state["used_accounts"],
            ["user@hotmail.com----password123----client-id----refresh-token"],
        )
        self.assertEqual(state["attempted_accounts"], [])
        self.assertNotIn("user@hotmail.com----password123----client-id----refresh-token", accounts_text)
        self.assertIn("next@hotmail.com----password456----client-id----refresh-token-2", accounts_text)

    def test_extract_verification_code_reads_xai_six_character_code(self):
        content = "Your xAI verification code is AB1-CD2."

        self.assertEqual(email_register.extract_verification_code(content), "AB1-CD2")

    def test_build_xoauth2_string_uses_expected_control_char_format(self):
        auth = email_register.build_xoauth2_string("user@hotmail.com", "token123")

        self.assertEqual(auth, b"user=user@hotmail.com\x01auth=Bearer token123\x01\x01")


if __name__ == "__main__":
    unittest.main()
