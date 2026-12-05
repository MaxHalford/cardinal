import unittest

from replay import InnerJoinQuery
from run import read_tree


class FragmentTest(unittest.TestCase):
    def test_fragment_retains_inferred_join(self):
        sql = ("SELECT count(*) FROM comments AS c, posts AS p, users AS u "
               "WHERE c.user_id = u.id AND p.owner_id = u.id;")
        invocation = {
            "relations": [
                {"id": index, "kind": "table", "schema": "main", "table": name,
                 "filters": [], "table_filters": []}
                for index, name in enumerate(("comments", "posts", "users"))
            ],
            "filters": [
                {"set": [0, 2], "join_type": "INNER", "sql": "(r0.user_id = r2.id)"},
                {"set": [1, 2], "join_type": "INNER", "sql": "(r1.owner_id = r2.id)"},
                {"set": [0, 1], "join_type": "INNER", "sql": "(r0.user_id = r1.owner_id)"},
            ],
        }
        query = InnerJoinQuery(sql, {0: 0, 1: 1, 2: 2}, read_tree("0,1,+,2,+"), invocation)

        fragment = query.fragment(read_tree("0,1,+"))

        self.assertIn("ON ((r0.user_id = r1.owner_id))", fragment)
        self.assertIn("COUNT(r0.user_id)", fragment)
        self.assertIn("COUNT(r1.owner_id)", fragment)


if __name__ == "__main__":
    unittest.main()
