"""Enough of GitHub Actions' expression language to evaluate a workflow's `if:` in a test.

Covers `'strings'`, `null`, numbers in `a[0]`, property paths (`a.b`, `a[0]`, `a.*.b`), `!`,
`==`, `!=`, `&&`, `||`, parentheses, `contains` on an array, and `cancelled()`, read from the
context's `cancelled`. A name must be a key of the context, so `true`, `false` and a context the
test didn't give are refused. As in Actions, a missing property is null, string comparison
ignores case, and `&&` and `||` return one of their operands. Anything else raises SyntaxError,
and so does a comparison Actions would coerce, so no test can lean on behaviour this doesn't
share with GitHub.
"""

import re

TOKEN = re.compile(
    r"\s*(?:(?P<str>'[^']*')|(?P<num>\d+)|(?P<op>==|!=|&&|\|\||[!().,\[\]*])"
    r"|(?P<name>[A-Za-z_][A-Za-z0-9_-]*))"
)


def tokens(text: str) -> list[tuple[str, str]]:
    found, at = [], 0
    text = text.strip()
    while at < len(text):
        match = TOKEN.match(text, at)
        if not match:
            raise SyntaxError(f"can't read {text[at:]!r}")
        found.append((match.lastgroup, match.group(match.lastgroup)))
        at = match.end()
    return found


def evaluate(expression: str, context: dict):
    parser = Parser(tokens(expression), context)
    value = parser.either()
    if parser.peek() is not None:
        raise SyntaxError(f"unexpected {parser.peek()!r}")
    return value


def truthy(value) -> bool:
    return value not in (None, False, 0, "")


def equal(left, right) -> bool:
    if None in (left, right):
        if truthy(left) or truthy(right) or left == right:
            return left == right
        raise SyntaxError(f"Actions coerces {left!r} == {right!r}; not modelled here")
    if not (isinstance(left, str) and isinstance(right, str)):
        raise SyntaxError(f"only strings and null are compared here, not {left!r} and {right!r}")
    return left.lower() == right.lower()


class Parser:
    def __init__(self, tokens: list[tuple[str, str]], context: dict):
        self.tokens, self.context, self.at = tokens, context, 0

    def peek(self) -> str | None:
        return self.tokens[self.at][1] if self.at < len(self.tokens) else None

    def take(self, expected: str | None = None) -> tuple[str, str]:
        if self.peek() is None or expected not in (None, self.peek()):
            raise SyntaxError(f"expected {expected or 'more'!r}, found {self.peek()!r}")
        self.at += 1
        return self.tokens[self.at - 1]

    def either(self):
        value = self.both()
        while self.peek() == "||":
            self.take()
            right = self.both()
            value = value if truthy(value) else right
        return value

    def both(self):
        value = self.comparison()
        while self.peek() == "&&":
            self.take()
            right = self.comparison()
            value = right if truthy(value) else value
        return value

    def comparison(self):
        value = self.unary()
        while self.peek() in ("==", "!="):
            op = self.take()[1]
            same = equal(value, self.unary())
            value = same if op == "==" else not same
        return value

    def unary(self):
        if self.peek() == "!":
            self.take()
            return not truthy(self.unary())
        return self.primary()

    def primary(self):
        kind, text = self.take()
        if text == "(":
            value = self.either()
            self.take(")")
            return value
        if kind == "str":
            return text[1:-1]
        if text == "null":
            return None
        if kind != "name":
            raise SyntaxError(f"unexpected {text!r}")
        if self.peek() == "(":
            return self.cancelled() if text == "cancelled" else self.contains(text)
        if text not in self.context:  # `true` and `false` too: Actions' literals aren't modelled
            raise SyntaxError(f"{text!r} isn't in the context")
        return self.path(self.context[text])

    def cancelled(self) -> bool:
        self.take("(")
        self.take(")")
        if "cancelled" not in self.context:
            raise SyntaxError("cancelled(): the test must say whether the run was cancelled")
        return self.context["cancelled"]

    def contains(self, name: str):
        if name != "contains":
            raise SyntaxError(f"no function {name!r} here")
        self.take("(")
        haystack = self.either()
        self.take(",")
        needle = self.either()
        self.take(")")
        if not isinstance(haystack, list):
            raise SyntaxError(f"contains on {haystack!r}: only arrays are modelled here")
        return any(equal(item, needle) for item in haystack)

    def path(self, value):
        while self.peek() in (".", "["):
            if self.take()[1] == "[":
                index = int(self.take()[1])
                self.take("]")
                value = value[index] if isinstance(value, list) and index < len(value) else None
            elif self.peek() == "*":
                self.take()
                self.take(".")
                key = self.take()[1]
                value = [item.get(key) for item in value or [] if isinstance(item, dict)]
            else:
                key = self.take()[1]
                value = value.get(key) if isinstance(value, dict) else None
        return value
