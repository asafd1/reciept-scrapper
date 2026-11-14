import unittest

from config.config_schema import AppConfig
from src.gmail.query_builder import build_gmail_query


class GmailQueryTests(unittest.TestCase):
    def config(self, email):
        return AppConfig.model_validate({"drive": {"base_folder_id": "root"}, "email": email})

    def test_sender_exclusions_apply_to_general_and_labeled_messages(self):
        cfg = self.config({"labels": ["general"], "senders": ["@example.com"],
                           "subject_keywords": ["receipt", "invoice"],
                           "exclude_senders": ["reddit.com", "quora.com"],
                           "include_labels": ["receipts", "receipts/donations"],
                           "time_range": {"enabled": False}})
        self.assertEqual(build_gmail_query(cfg),
            '(((label:general) (from:@example.com) (subject:"receipt" OR subject:"invoice")) OR '
            '(label:"receipts" OR label:"receipts/donations")) '
            '-from:"reddit.com" -from:"quora.com" -label:receipts/processed')

    def test_no_filters_means_labels_do_not_restrict_mail(self):
        cfg = self.config({"include_labels": ["receipts"], "time_range": {"enabled": False}})
        self.assertEqual(build_gmail_query(cfg), "-label:receipts/processed")

    def test_exclusion_is_a_filter_even_without_subjects(self):
        cfg = self.config({"include_labels": ["receipts"], "exclude_senders": ["quora.com"],
                           "time_range": {"enabled": False}})
        self.assertEqual(build_gmail_query(cfg),
                         '-from:"quora.com" -label:receipts/processed')


if __name__ == "__main__":
    unittest.main()
