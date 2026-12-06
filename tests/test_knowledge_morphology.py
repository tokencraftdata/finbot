import copy
import unittest

from finbot.demo import run_demo
from finbot.knowledge import Index, lexical_form
from finbot.tools import DEMO_DOCS


class KnowledgeMorphology(unittest.TestCase):
    def setUp(self):
        self.index = Index()
        for page in DEMO_DOCS:
            self.index.upsert_page(copy.deepcopy(page))

    def test_available_cap_and_disclosure_policy_retrieves_for_singular_card(self):
        question = "What is the credit card surcharge cap and disclosure rule?"
        hits = self.index.search(question, groups=["support"])
        self.assertEqual(hits[0]["source_url"], "https://wiki.example.com/surcharge")
        result = run_demo(question)
        self.assertIn("capped at 3 percent", result["final"]["answer"])
        self.assertIn("disclosed before payment", result["final"]["answer"])

    def test_related_forms_do_not_expand_to_irrelevant_queries(self):
        for question in ("credit cards surcharge rules", "credit card surcharges rules"):
            self.assertTrue(self.index.search(question))
        for question in ("mortgage early repayment penalties", "credit mortgage foreclosure timetable"):
            self.assertEqual(self.index.search(question), [])

    def test_codes_singular_endings_and_access_filters_are_preserved(self):
        for token in ("05", "51", "status", "business", "analysis"):
            self.assertEqual(lexical_form(token), token)
        private = copy.deepcopy(DEMO_DOCS[1])
        private["access"] = ["private"]
        index = Index()
        index.upsert_page(private)
        self.assertEqual(index.search("credit card surcharge", groups=["support"]), [])
        self.assertTrue(index.search("credit card surcharge", groups=["private"]))

    def test_a_page_is_read_only_by_its_owner_and_nothing_is_public_unless_it_says_so(self):
        mine = {**copy.deepcopy(DEMO_DOCS[1]), "tenant_id": "m_100"}
        theirs = {**copy.deepcopy(DEMO_DOCS[1]), "tenant_id": "m_200", "html": "<p>Credit card surcharge is 9.</p>"}
        index = Index()
        index.upsert_page(mine)
        index.upsert_page(theirs)                              # same page id, another owner: both kept
        self.assertEqual(len({c.tenant_id for c in index.chunks}), 2)
        self.assertNotIn("9", " ".join(h["text"] for h in index.search("credit card surcharge", tenant="m_100")))
        self.assertEqual(index.search("credit card surcharge"), [])
        for missing in ({"tenant_id": ""}, {"access": []}):    # no owner, or no access list: nobody
            index = Index()
            index.upsert_page({**copy.deepcopy(DEMO_DOCS[1]), **missing})
            self.assertEqual(index.search("credit card surcharge", groups=["support"], tenant="m_100"), [])

    def test_reingestion_updates_normalized_index(self):
        page = copy.deepcopy(DEMO_DOCS[1])
        page["html"] = "<p>Mortgage prepayment penalties.</p>"
        self.index.upsert_page(page)
        self.assertEqual(self.index.search("credit card surcharge cap and disclosure rule"), [])
        self.assertTrue(self.index.search("mortgage prepayment penalty"))


if __name__ == "__main__":
    unittest.main()
