"""
Parser DSL-a: tokenizer + parser Pratta. Tylko składnia - nazwy, typy i limity sprawdza validate.

Gramatyka (priorytety rosnąco): porównania (> < >= <=)  <  + -  <  * /  <  unarny minus  <  wywołanie,
liczba, zmienna, nawiasy. Błędy mają pozycję w tekście (FormulaError.pos) - wracają do LLM-a.
"""

import re
from typing import List, NamedTuple, Optional

from .nodes import Call, Const, Node, Var
from .operators import INFIX_BINARY
from .spec import MAX_FORMULA_LENGTH, FormulaError

_TOKEN = re.compile(r"""
    (?P<ws>\s+)
  | (?P<number>(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)
  | (?P<ident>[a-z_][a-z0-9_]*)
  | (?P<op>>=|<=|[-+*/<>(),])
""", re.VERBOSE)

_BINDING = {">": 10, "<": 10, ">=": 10, "<=": 10, "+": 20, "-": 20, "*": 30, "/": 30}
_UNARY = 40


class Token(NamedTuple):
    kind: str          # number | ident | op | end
    text: str
    pos: int


def tokenize(text: str) -> List[Token]:
    if len(text) > MAX_FORMULA_LENGTH:
        raise FormulaError(f"formula longer than {MAX_FORMULA_LENGTH} characters")
    tokens, pos = [], 0
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m:
            raise FormulaError(f"unexpected character {text[pos]!r}", pos)
        if m.lastgroup != "ws":
            tokens.append(Token(m.lastgroup, m.group(), pos))
        pos = m.end()
    tokens.append(Token("end", "", len(text)))
    return tokens


class _Parser:
    def __init__(self, tokens: List[Token]):
        self.tokens = tokens
        self.i = 0

    @property
    def tok(self) -> Token:
        return self.tokens[self.i]

    def advance(self) -> Token:
        t = self.tokens[self.i]
        self.i += 1
        return t

    def expect(self, text: str) -> Token:
        if self.tok.text != text or self.tok.kind != "op":
            raise FormulaError(f"expected {text!r}, got {self.tok.text or 'end of formula'!r}", self.tok.pos)
        return self.advance()

    def expression(self, min_bp: int = 0) -> Node:
        left = self.prefix()
        while self.tok.kind == "op" and self.tok.text in _BINDING and _BINDING[self.tok.text] > min_bp:
            op = self.advance()
            right = self.expression(_BINDING[op.text])
            left = Call(INFIX_BINARY[op.text], (left, right))
        return left

    def prefix(self) -> Node:
        t = self.advance()
        if t.kind == "number":
            return Const(float(t.text))
        if t.kind == "op" and t.text == "-":
            operand = self.expression(_UNARY)
            return Const(-operand.value) if isinstance(operand, Const) else Call("neg", (operand,))
        if t.kind == "op" and t.text == "(":
            inner = self.expression()
            self.expect(")")
            return inner
        if t.kind == "ident":
            if self.tok.kind == "op" and self.tok.text == "(":
                self.advance()
                args = []
                if not (self.tok.kind == "op" and self.tok.text == ")"):
                    args.append(self.expression())
                    while self.tok.kind == "op" and self.tok.text == ",":
                        self.advance()
                        args.append(self.expression())
                self.expect(")")
                return Call(t.text, tuple(args))
            return Var(t.text)
        raise FormulaError(f"unexpected {t.text or 'end of formula'!r}", t.pos)


def parse(text: str) -> Node:
    tokens = tokenize(text)
    if tokens[0].kind == "end":
        raise FormulaError("empty formula", 0)
    p = _Parser(tokens)
    node = p.expression()
    if p.tok.kind != "end":
        raise FormulaError(f"unexpected {p.tok.text!r} after the end of the expression", p.tok.pos)
    return node


def parse_or_none(text: str) -> Optional[Node]:
    try:
        return parse(text)
    except FormulaError:
        return None
