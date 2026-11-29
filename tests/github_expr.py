"""Enough of GitHub Actions' expression language to evaluate a workflow's `if:` in a test.

Covers literals, property paths (`a.b`, `a[0]`, `a.*.b`), `!`, `==`, `!=`, `&&`, `||`, parentheses
and `contains`. As in Actions, a missing property is null, string comparison ignores case, and
`&&` and `||` return one of their operands.
"""

import re

TOKEN = re.compile(
    r"\s*(?:(?P<str>'(?:[^']|'')*')|(?P<num>\d+)|(?P<op>==|!=|&&|\|\||[!().,\[\]*])"
    r"|(?P<name>[A-Za-z_][A-Za-z0-9_-]*))"
)


def tokens(text: str) -> list[tuple[str, str]]:
    found, at = [], 0
    text = text.strip()
    while at < len(text):
        match = TOKEN.match(text, at)
        if not match:
            raise SyntaxError(f"can't read {text[at:]!r}")
        kind = match.lastgroup
        found.append((kind, match.group(kind)))
        at = match.end()
    return found


def evaluate(expression: str, context: dict):
    text = expression.strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2]
    parser = Parser(tokens(text), context)
    value = parser.either()
    if parser.at < len(parser.tokens):
        raise SyntaxError(f"unexpected {parser.tokens[parser.at][1]!r}")
    return value


def truthy(value) -> bool:
    return value not in (None, False, 0, "")


def equal(left, right) -> bool:
    if isinstance(left, str) and isinstance(right, str):
        return left.lower() == right.lower()
    return left == right


class Parser:
    def __init__(self, tokens: list[tuple[str, str]], context: dict):
        self.tokens, self.context, self.at = tokens, context, 0

    def peek(self) -> str | None:
        return self.tokens[self.at][1] if self.at < len(self.tokens) else None

    def take(self, expected: str | None = None) -> tuple[str, str]:
        token = self.tokens[self.at]
        if expected is not None and token[1] != expected:
            raise SyntaxError(f"expected {expected!r}, found {token[1]!r}")
        self.at += 1
        return token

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
            return text[1:-1].replace("''", "'")
        if kind == "num":
            return int(text)
        if text in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[text]
        if self.peek() == "(":
            return self.call(text)
        return self.path(self.context.get(text))

    def call(self, name: str):
        self.take("(")
        args = [self.either()]
        while self.peek() == ",":
            self.take()
            args.append(self.either())
        self.take(")")
        if name != "contains":
            raise SyntaxError(f"no function {name!r} here")
        haystack, needle = args
        if isinstance(haystack, list):
            return any(equal(item, needle) for item in haystack)
        return isinstance(haystack, str) and str(needle).lower() in haystack.lower()

    def path(self, value):
        while self.peek() in (".", "["):
            if self.take()[1] == "[":
                index = self.either()
                self.take("]")
                value = step(value, index)
            elif self.peek() == "*":
                self.take()
                self.take(".")
                key = self.take()[1]
                value = [step(item, key) for item in (value or [])]
            else:
                key = self.take()[1]
                value = (
                    [step(item, key) for item in value]
                    if isinstance(value, list)
                    else step(value, key)
                )
        return value


def step(value, key):
    if isinstance(value, dict):
        return value.get(key)
    if isinstance(value, list) and isinstance(key, int):
        return value[key] if key < len(value) else None
    return None
