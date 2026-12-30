"""Table-driven parser tests: source in, expected symbols out."""

from pathlib import Path
from textwrap import dedent

import pytest

from scout.parser import parse_file


def parse(name, source):
    return parse_file(Path(name), dedent(source))


# id: (source, functions, classes, exports)
PYTHON_CASES = {
    # Worked before signatures were joined across lines
    "one line": (
        """
        def add(a: int, b: int = 2) -> int:
            return a + b
        """,
        ["add(a: int, b: int = 2) -> int"], [], ["add"],
    ),
    "no parameters": (
        """
        def _private():
            pass
        """,
        ["_private()"], [], ["_private"],
    ),
    "methods and inner functions are listed but not exported": (
        """
        class Client(Base):
            class Meta:
                pass

            def get(self, url):
                def retry(n):
                    pass
        """,
        ["get(self, url)", "retry(n)"], ["Client(Base)", "Meta"], ["Client"],
    ),
    "tab indented method": (
        """
        class Client:
        \tdef get(self, url):
        \t\tpass
        """,
        ["get(self, url)"], ["Client"], ["Client"],
    ),
    "body on the def line": (
        """
        def wrap(x): return {"x": (x, 1)}
        """,
        ["wrap(x)"], [], ["wrap"],
    ),
    "missing colon": (
        """
        def half(a, b)
            limit = {1: 2}
        """,
        ["half(a, b)"], [], ["half"],
    ),
    "decorated": (
        """
        @lru_cache(maxsize=None)
        def load(path):
            pass
        """,
        ["load(path)"], [], ["load"],
    ),
    "__all__ replaces exports": (
        """
        def public(): pass
        def helper(): pass
        __all__ = ["public"]
        """,
        ["public()", "helper()"], [], ["public"],
    ),
    # async
    "async def": (
        """
        async def fetch(url: str) -> bytes:
            pass
        """,
        ["fetch(url: str) -> bytes"], [], ["fetch"],
    ),
    "async method": (
        """
        class Client:
            async def get(self, url):
                pass
        """,
        ["get(self, url)"], ["Client"], ["Client"],
    ),
    "decorated async def over several lines": (
        """
        @app.get(
            "/items",
            response_model=Item,
        )
        async def read_items(
            q: str = Query(default=None, max_length=50),
        ) -> Item:
            pass
        """,
        ["read_items(q: str = Query(default=None, max_length=50)) -> Item"], [], ["read_items"],
    ),
    # Signatures over several lines
    "one parameter per line": (
        """
        def generate(
            repo_path: str,
            max_lines: int = 300,
        ) -> str:
            pass
        """,
        ["generate(repo_path: str, max_lines: int = 300) -> str"], [], ["generate"],
    ),
    "aligned continuation": (
        """
        class Builder:
            def build(self, repo: str,
                      inline: bool = False) -> str:
                pass
        """,
        ["build(self, repo: str, inline: bool = False) -> str"], ["Builder"], ["Builder"],
    ),
    "parens in defaults": (
        """
        def resize(size=(1, 2), best=max(3, 4), *, keep=True) -> int:
            pass
        """,
        ["resize(size=(1, 2), best=max(3, 4), *, keep=True) -> int"], [], ["resize"],
    ),
    "nested brackets over several lines": (
        """
        def resize(
            size=(
                1,
            ),
            key=lambda x: (x, 1),
        ):
            pass
        """,
        ["resize(size=(1,), key=lambda x: (x, 1))"], [], ["resize"],
    ),
    "tuple parameter": (
        """
        def move((x, y), speed):
            pass
        """,
        ["move((x, y), speed)"], [], ["move"],
    ),
    "commas in annotations": (
        """
        def run(
            on_done: Callable[[int, str], bool],
            env: dict[str, int] = {},
        ) -> tuple[int, str]:
            pass
        """,
        ["run(on_done: Callable[[int, str], bool], env: dict[str, int] = {}) -> tuple[int, str]"],
        [], ["run"],
    ),
    "comments in the signature": (
        """
        def run(  # noqa: E501 (long
            a,  # it's the first )
            # b went away: (

            c=1,
        ):
            pass
        """,
        ["run(a, c=1)"], [], ["run"],
    ),
    "brackets and hashes in strings": (
        '''
        def run(
            end=")",
            mark='# (',
            quote="it's \\") (",
            text="""two
            lines (""",
        ):
            pass
        ''',
        ['run(end=")", mark=\'# (\', quote="it\'s \\") (", text="""two lines (""")'], [], ["run"],
    ),
    "def inside a string default": (
        '''
        def run(
            text="""
        def example(a):
        """,
            b=1,
        ) -> int:
            pass
        ''',
        ['run(text=""" def example(a): """, b=1) -> int', "example(a)"], [], ["run", "example"],
    ),
    "return annotation over several lines": (
        """
        def index(
            a,
        ) -> dict[
            str, int
        ]:
            pass
        """,
        ["index(a) -> dict[str, int]"], [], ["index"],
    ),
    "colon in the return annotation": (
        """
        def mode() -> Literal["a:b"]:
            pass
        """,
        ['mode() -> Literal["a:b"]'], [], ["mode"],
    ),
    "backslash before the return annotation": (
        """
        def index(a) \\
                -> int:
            pass
        """,
        ["index(a) -> int"], [], ["index"],
    ),
    # Broken files keep the name and never hide what follows
    "never closed": (
        """
        def broken(a, b:
            pass

        class After:
            def ok(self):
                pass
        """,
        ["broken(...)", "ok(self)"], ["After"], ["broken", "After"],
    ),
    "never closed at the end of the file": (
        """
        def ok(a): pass
        def broken(
            a,
        """,
        ["ok(a)", "broken(...)"], [], ["ok", "broken"],
    ),
    "closed by a later def": (
        """
        def broken(a, b:
            pass

        async def after(c)):
            pass
        """,
        ["broken(...)", "after(c)"], [], ["broken", "after"],
    ),
    "string never closed": (
        """
        def broken(a="x, b):
            pass

        def after(c):
            pass
        """,
        ["broken(...)", "after(c)"], [], ["broken", "after"],
    ),
}


@pytest.mark.parametrize(
    "source, functions, classes, exports", PYTHON_CASES.values(), ids=PYTHON_CASES.keys(),
)
def test_python(source, functions, classes, exports):
    r = parse("mod.py", source)
    assert r.functions == functions
    assert r.classes == classes
    assert r.exports == exports


def test_python_imports_constants_and_types():
    r = parse("mod.py", """
        import os  # stdlib
        from pathlib import Path

        LIMIT = 10
        UserId: TypeAlias = int

        def run(
            DEBUG=False,
        ):
            LOCAL = 1
        """)
    assert r.imports == ["import os", "from pathlib import Path"]
    assert r.constants == ["LIMIT"]
    assert r.types == ["UserId: TypeAlias"]


def test_unclosed_python_signature_does_not_swallow_the_file():
    source = "def broken(\n" + "    x = 1\n" * 5000 + "def after(a):\n    pass\n"
    assert parse("mod.py", source).functions == ["broken(...)", "after(a)"]


# id: (file name, source, functions)
OTHER_LANGUAGES = {
    "ts arrow function": (
        "a.ts", "const add = (a: number, b: number) => a + b;", ["add(a: number, b: number)"],
    ),
    "ts arrow function without parameters": ("a.ts", "const none = async () => 1;", ["none()"]),
    "ts function": ("a.ts", "export function go(a: string) {}", ["go(a: string)"]),
    "java method": ("A.java", "public int add(int a, int b) {", ["add(int a, int b): int"]),
    "java method without parameters": ("A.java", "private void none() {", ["none(): void"]),
}


@pytest.mark.parametrize(
    "name, source, functions", OTHER_LANGUAGES.values(), ids=OTHER_LANGUAGES.keys(),
)
def test_other_languages(name, source, functions):
    assert parse(name, source).functions == functions


# Parameter lists over 80 characters. id: (file name, source, signature)
LONG_SIGNATURES = {
    "python cuts after a whole parameter": (
        "a.py",
        "def f(alpha: dict[str, int], beta: dict[str, int], gamma: dict[str, int], delta: bytes) -> int:",
        "f(alpha: dict[str, int], beta: dict[str, int], gamma: dict[str, int], ...) -> int",
    ),
    "python cuts before the string that does not fit": (
        "a.py",
        'def f(sep: str = ", (", message: str = "one, two, three, (four), five, six, seven, eight"):',
        'f(sep: str = ", (", ...)',
    ),
    "python cuts inside a long first parameter": (
        "a.py",
        "def f(handler: Callable[[dict[str, int], list[tuple[int, str]]], Awaitable[dict[str, int]]], b):",
        "f(handler: Callable[[dict[str, int], list[tuple[int, str]]], Awaitable[dict[...]]])",
    ),
    "python cuts before a long first string": (
        "a.py",
        'def f(message="one, two, three, (four), five, six, seven, eight, nine, ten, eleven", b=1):',
        "f(message=...)",
    ),
    "ts arrow function": (
        "a.ts",
        "const f = (alpha: boolean, beta: Record<string, number>, gamma: Map<string, Array<number>>) => 1;",
        "f(alpha: boolean, beta: Record<string, number>, ...)",
    ),
    "java generics": (
        "A.java",
        "public void f(Map<String, List<Integer>> alpha, int beta, Map<String, Map<String, Integer>> gamma) {",
        "f(Map<String, List<Integer>> alpha, int beta, ...): void",
    ),
    "rust lifetimes are not strings": (
        "a.rs",
        "pub fn f(alpha: &'a mut Vec<String>, beta: &'a str, gamma: &'a [String], delta: usize, limit: u8) {",
        "f(alpha: &'a mut Vec<String>, beta: &'a str, gamma: &'a [String], ...)",
    ),
    "go channels are not generics": (
        "a.go",
        "func F(ctx context.Context, in <-chan int, out chan<- string, limit int, retries int, name string) {",
        "F(ctx context.Context, in <-chan int, out chan<- string, limit int, ...)",
    ),
}


@pytest.mark.parametrize(
    "name, source, signature", LONG_SIGNATURES.values(), ids=LONG_SIGNATURES.keys(),
)
def test_long_signatures_stay_balanced(name, source, signature):
    assert parse(name, source).functions == [signature]
