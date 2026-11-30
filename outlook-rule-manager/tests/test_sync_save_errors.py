"""Outlook saves all rules at once: unresolved senders are left out, and a refused save names the broken rule."""
import unittest

from core.models import MANAGED_PREFIX
from core.outlook_client import WindowsOutlookClient
from tests.fakes import FakeFolder, FakeNamespace, FakeRecipients, FakeRule, FakeStore

STORE = r"D:\outlook\Archive_2027.pst"


class TestSaveNativeRulesErrors(unittest.TestCase):
    def setUp(self):
        self.mailbox = FakeStore("me@company.com", "", is_data_file=False)
        self.archive = FakeStore("Archive 2027", STORE)
        self.ns = FakeNamespace(stores=[self.mailbox, self.archive], default_store=self.mailbox)
        self.outlook = WindowsOutlookClient(namespace=self.ns)
        self.rules = self.mailbox.GetRules()

    def _managed(self, name, unresolved=(), resolve_success=True):
        rule = FakeRule(f"{MANAGED_PREFIX}{name}")
        rule.Conditions.From.Recipients = FakeRecipients(resolve_success=resolve_success,
                                                         unresolved_addresses=set(unresolved))
        self.rules._rules.append(rule)
        return rule

    def _sync(self, *rules):
        data = [{"name": f"{MANAGED_PREFIX}{n}", "enabled": True, "emails": e, "domains": d,
                 "subject_keywords": [], "target_folder": "Vendors"} for n, e, d in rules]
        return self.outlook.save_native_rules(data, STORE)

    def _by_name(self):
        return {r.Name: r for r in self.rules}

    def test_unresolved_sender_is_left_out_and_rule_still_saved(self):
        self._managed("Vendors", unresolved={"Nguyen Van A"})
        ok, msg = self._sync(("Vendors", ["ok@vendor.com", "Nguyen Van A"], []))
        self.assertTrue(ok, msg)
        rule = self._by_name()[f"{MANAGED_PREFIX}Vendors"]
        self.assertEqual([r.Address for r in rule.Conditions.From.Recipients], ["ok@vendor.com"])
        self.assertIn("Nguyen Van A", msg)
        self.assertEqual(self.rules.saved_count, 1)

    def test_rule_with_no_resolvable_sender_is_not_created_as_a_catch_all(self):
        self._managed("Ghost", unresolved={"ghost"})
        ok, msg = self._sync(("Ghost", ["ghost"], []))
        self.assertTrue(ok, msg)
        self.assertNotIn(f"{MANAGED_PREFIX}Ghost", self._by_name())
        self.assertIn("not created", msg)

    def test_domains_keep_the_rule_when_its_senders_are_unresolved(self):
        self._managed("Omron", unresolved={"ghost"})
        ok, msg = self._sync(("Omron", ["ghost"], ["@omron.com"]))
        self.assertTrue(ok, msg)
        rule = self._by_name()[f"{MANAGED_PREFIX}Omron"]
        self.assertFalse(rule.Conditions.From.Enabled)
        self.assertTrue(rule.Conditions.SenderAddress.Enabled)

    def test_refused_save_names_the_broken_rule(self):
        broken = FakeRule("Old archive rule")
        broken.Conditions.From.Enabled = True
        broken.Conditions.From.Recipients.Add("boss@company.com")
        broken.Actions.MoveToFolder.Enabled = True
        broken.Actions.MoveToFolder.Folder = None          # its PST was closed
        fine = FakeRule("Newsletter")
        fine.Conditions.Subject.Enabled = True
        fine.Conditions.Subject.Text = ["News"]
        fine.Actions.MoveToFolder.Enabled = True
        fine.Actions.MoveToFolder.Folder = FakeFolder("News")
        self.rules._rules.extend([broken, fine])

        def refuse(ShowProgress=False):
            raise Exception("One or more rules cannot be saved because of invalid actions or conditions.")

        self.rules.Save = refuse
        ok, msg = self._sync(("Vendors", ["ok@vendor.com"], []))
        self.assertFalse(ok)
        self.assertIn("Old archive rule", msg)
        self.assertIn("no longer exists", msg)
        self.assertNotIn("Newsletter", msg)
        self.assertIn("Nothing was changed", msg)
        self.assertIn("Manage Rules & Alerts", msg)

    def test_rule_problem_checks(self):
        empty_from = FakeRule("A")
        empty_from.Conditions.From.Enabled = True
        self.assertIn("no senders", WindowsOutlookClient.rule_problem(empty_from))
        empty_subject = FakeRule("B")
        empty_subject.Conditions.Subject.Enabled = True
        self.assertIn("empty", WindowsOutlookClient.rule_problem(empty_subject))
        ok_rule = FakeRule("C")
        ok_rule.Conditions.SenderAddress.Enabled = True
        ok_rule.Conditions.SenderAddress.Address = ["@x.com"]
        self.assertEqual(WindowsOutlookClient.rule_problem(ok_rule), "")


if __name__ == "__main__":
    unittest.main()
