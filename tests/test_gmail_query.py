import unittest

from config.config_schema import AppConfig
from src.gmail.query_builder import build_gmail_query
from src.gmail.processor import sender_matches


class GmailQueryTests(unittest.TestCase):
    def config(self, email):
        return AppConfig.model_validate({"drive": {"base_folder_id": "root"}, "email": email})

    def test_approved_sender_applies_to_label_branch_and_overrides_exclusion(self):
        cfg = self.config({"subject_keywords": ["receipt"], "include_labels": ["receipts"],
                           "include_senders": ["b.a.com"], "exclude_senders": ["a.com"],
                           "time_range": {"enabled": False}})
        query = build_gmail_query(cfg)
        self.assertIn('OR (label:"receipts")', query)
        self.assertIn('(from:"b.a.com")', query)
        self.assertNotIn('-from:', query)
        self.assertTrue(sender_matches('Name <user@b.a.com>', cfg.email.include_senders))
        self.assertFalse(sender_matches('user@notb.a.com', cfg.email.include_senders))

    def test_review_excludes_both_lists(self):
        cfg = self.config({"include_senders": ["@allowed.com"], "exclude_senders": ["blocked.com"],
                           "time_range": {"enabled": False}})
        query = build_gmail_query(cfg, review=True)
        self.assertIn('-from:"allowed.com"', query)
        self.assertIn('-from:"blocked.com"', query)

    def test_empty_whitelist_cannot_search_all_mail(self):
        cfg = self.config({"time_range": {"enabled": False}})
        self.assertIn('__no_approved_sender__', build_gmail_query(cfg))


if __name__ == "__main__":
    unittest.main()
