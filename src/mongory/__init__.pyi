from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any, TypeVar
from . import op as op, operator as operator, q as q

__version__: str
DEFAULT_MAX_DEPTH: int
DEFAULT_MAX_NODES: int

class _MissingType: ...

MISSING: _MissingType

T = TypeVar("T")
OperatorPredicate = Callable[[Any, bool], bool]
OperatorCompiler = Callable[[Any], OperatorPredicate]
FieldGetter = Callable[[Any], Any]
FieldResolver = Callable[[Any, str], Any]

def attr_resolver(*, allow_private: bool = False) -> FieldResolver: ...

class MongoryError(Exception): ...
class InvalidConditionError(MongoryError, ValueError): ...
class InvalidOptionError(MongoryError, ValueError): ...
class LimitExceededError(InvalidConditionError): ...

class Matcher:
    def __init__(
        self,
        condition: Mapping[str, Any] | None = None,
        *,
        converters: Mapping[type, Callable[[Any], Any]] | None = None,
        fields: Mapping[str, FieldGetter] | None = None,
        field_resolvers: Mapping[type, FieldResolver] | None = None,
        operators: Mapping[str, OperatorCompiler] | None = None,
        attr_access: bool = False,
        max_depth: int = ...,
        max_nodes: int = ...,
    ) -> None: ...
    @property
    def condition(self) -> dict[str, Any]: ...
    def __repr__(self) -> str: ...
    def __sizeof__(self) -> int: ...
    def match(self, record: Any) -> bool: ...
    def __call__(self, record: Any) -> bool: ...
    def __contains__(self, record: Any) -> bool: ...
    def __and__(self, other: Matcher | Mapping[str, Any]) -> Matcher: ...
    def __rand__(self, other: Mapping[str, Any]) -> Matcher: ...
    def __or__(self, other: Matcher | Mapping[str, Any]) -> Matcher: ...
    def __ror__(self, other: Mapping[str, Any]) -> Matcher: ...
    def __invert__(self) -> Matcher: ...
    def filter(self, records: Iterable[T], *, limit: int | None = None) -> Iterator[T]: ...
    def filter_list(self, records: Iterable[T], *, limit: int | None = None) -> list[T]: ...
    def find_one(self, records: Iterable[T]) -> T | None: ...
    def any(self, records: Iterable[Any]) -> bool: ...
    def count(self, records: Iterable[Any]) -> int: ...
    def explain_tree(self) -> dict[str, Any]: ...
    def explain(self) -> str: ...
    def trace_tree(self, record: Any) -> tuple[bool, dict[str, Any]]: ...
    def trace(self, record: Any) -> tuple[bool, str]: ...
    @classmethod
    def __get_pydantic_core_schema__(cls, _source_type: Any, _handler: Any) -> Any: ...

class Engine:
    def __init__(
        self,
        *,
        converters: Mapping[type, Callable[[Any], Any]] | None = None,
        fields: Mapping[str, FieldGetter] | None = None,
        field_resolvers: Mapping[type, FieldResolver] | None = None,
        operators: Mapping[str, OperatorCompiler] | None = None,
        attr_access: bool = False,
        max_depth: int = ...,
        max_nodes: int = ...,
    ) -> None: ...
    def __repr__(self) -> str: ...
    def compile(
        self,
        condition: Mapping[str, Any] | None = None,
        *,
        converters: Mapping[type, Callable[[Any], Any]] | None = None,
        fields: Mapping[str, FieldGetter] | None = None,
        field_resolvers: Mapping[type, FieldResolver] | None = None,
        operators: Mapping[str, OperatorCompiler] | None = None,
        attr_access: bool | None = None,
        max_depth: int | None = None,
        max_nodes: int | None = None,
    ) -> Matcher: ...
    def compile_json(
        self,
        raw: str | bytes | bytearray,
        *,
        converters: Mapping[type, Callable[[Any], Any]] | None = None,
        fields: Mapping[str, FieldGetter] | None = None,
        field_resolvers: Mapping[type, FieldResolver] | None = None,
        operators: Mapping[str, OperatorCompiler] | None = None,
        attr_access: bool | None = None,
        max_depth: int | None = None,
        max_nodes: int | None = None,
    ) -> Matcher: ...
    def match(
        self,
        condition: Mapping[str, Any] | None,
        record: Any,
        *,
        converters: Mapping[type, Callable[[Any], Any]] | None = None,
        fields: Mapping[str, FieldGetter] | None = None,
        field_resolvers: Mapping[type, FieldResolver] | None = None,
        operators: Mapping[str, OperatorCompiler] | None = None,
        attr_access: bool | None = None,
        max_depth: int | None = None,
        max_nodes: int | None = None,
    ) -> bool: ...

def compile(
    condition: Mapping[str, Any] | None = None,
    *,
    converters: Mapping[type, Callable[[Any], Any]] | None = None,
    fields: Mapping[str, FieldGetter] | None = None,
    field_resolvers: Mapping[type, FieldResolver] | None = None,
    operators: Mapping[str, OperatorCompiler] | None = None,
    attr_access: bool = False,
    max_depth: int = ...,
    max_nodes: int = ...,
) -> Matcher: ...

def compile_json(
    raw: str | bytes | bytearray,
    *,
    converters: Mapping[type, Callable[[Any], Any]] | None = None,
    fields: Mapping[str, FieldGetter] | None = None,
    field_resolvers: Mapping[type, FieldResolver] | None = None,
    operators: Mapping[str, OperatorCompiler] | None = None,
    attr_access: bool = False,
    max_depth: int = ...,
    max_nodes: int = ...,
) -> Matcher: ...

def match(
    condition: Mapping[str, Any] | None,
    record: Any,
    *,
    converters: Mapping[type, Callable[[Any], Any]] | None = None,
    fields: Mapping[str, FieldGetter] | None = None,
    field_resolvers: Mapping[type, FieldResolver] | None = None,
    operators: Mapping[str, OperatorCompiler] | None = None,
    attr_access: bool = False,
    max_depth: int = ...,
    max_nodes: int = ...,
) -> bool: ...
