"""Factor the Cartesian product of disconnected grouped count inputs."""

import re


ALIAS = r"[A-Za-z_][A-Za-z_0-9]*"
COLUMN = rf"({ALIAS})\.{ALIAS}"
EQUALITY = re.compile(rf"\(\({COLUMN} = {COLUMN}\)\)")
MULTIPLICITY = "__cardinal_oracle_multiplicity"
PREFIX = "SELECT coalesce(sum("
TOKENS = re.compile(r"""'(?:[^']|'')*'|"(?:[^"]|"")*"|[()]|, | WHERE | AND | FROM """)


def split_top(sql, separator):
    parts = []
    depth = start = 0
    for token in TOKENS.finditer(sql):
        text = token[0]
        if text == "(":
            depth += 1
        elif text == ")":
            depth -= 1
        elif text == separator and depth == 0:
            parts.append(sql[start:token.start()])
            start = token.end()
    return [*parts, sql[start:]]


def components(inputs, predicates):
    groups = [{alias} for alias in inputs]
    for predicate in predicates:
        match = EQUALITY.fullmatch(predicate)
        if not match or not set(match.groups()) <= inputs.keys():
            return []
        left, right = match.groups()
        one = next(group for group in groups if left in group)
        other = next(group for group in groups if right in group)
        if one is not other:
            one.update(other)
            groups.remove(other)
    return groups


def grouped_count(inputs, predicates):
    product = " * ".join(f"{alias}.{MULTIPLICITY}::numeric" for alias in inputs)
    where = f" WHERE {' AND '.join(predicates)}" if predicates else ""
    return f"{PREFIX}{product}), 0) FROM {', '.join(inputs.values())}{where}"


def split_components(sql):
    if not sql.startswith(PREFIX) or "\\" in sql:
        return sql
    select = split_top(sql, " FROM ")
    if len(select) != 2:
        return sql
    body = split_top(select[1], " WHERE ")
    inputs = {}
    for item in split_top(body[0], ", "):
        alias = re.search(rf"\) AS ({ALIAS})$", item)
        if not item.startswith("(SELECT ") or not alias or alias[1] in inputs:
            return sql
        inputs[alias[1]] = item
    predicates = split_top(body[1], " AND ") if len(body) == 2 else []
    groups = components(inputs, predicates)
    if len(groups) < 2 or grouped_count(inputs, predicates) != sql:
        return sql
    counts = [
        grouped_count({a: text for a, text in inputs.items() if a in group},
                      [p for p in predicates if EQUALITY.fullmatch(p)[1] in group])
        for group in groups
    ]
    return "SELECT " + " * ".join(f"({count})" for count in counts)
