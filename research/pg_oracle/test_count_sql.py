import unittest

from count_sql import grouped_count, split_components


class DisconnectedCountTest(unittest.TestCase):
    def setUp(self):
        self.inputs = {
            "a": "(SELECT a.k, count(*) AS __cardinal_oracle_multiplicity FROM public.a AS a "
                 "WHERE (a.value = 'and, WHERE '' quote') GROUP BY a.k) AS a",
            "b": "(SELECT b.k, count(*) AS __cardinal_oracle_multiplicity FROM public.b AS b "
                 "GROUP BY b.k) AS b",
            "c": "(SELECT count(*) AS __cardinal_oracle_multiplicity FROM public.c AS c) AS c",
        }

    def test_disconnected_join(self):
        sql = grouped_count(self.inputs, ["((a.k = b.k))"])
        connected = grouped_count({a: self.inputs[a] for a in ("a", "b")}, ["((a.k = b.k))"])
        singleton = grouped_count({"c": self.inputs["c"]}, [])
        self.assertEqual(split_components(sql), f"SELECT ({connected}) * ({singleton})")

    def test_unsupported_predicate(self):
        sql = grouped_count(self.inputs, ["((a.k + 1 = b.k))"])
        self.assertEqual(split_components(sql), sql)
