"""AST wzoru: niemutowalne węzły (Composite). Węzły to czyste dane - przebiegi po drzewie (walidacja,
kanonizacja, ewaluacja, render) są osobnymi funkcjami, nie metodami węzłów."""

from dataclasses import dataclass
from typing import Tuple, Union


@dataclass(frozen=True)
class Var:
    name: str


@dataclass(frozen=True)
class Const:
    value: float


@dataclass(frozen=True)
class Call:
    op: str
    args: Tuple["Node", ...]


Node = Union[Var, Const, Call]


def children(node: Node) -> Tuple[Node, ...]:
    return node.args if isinstance(node, Call) else ()
